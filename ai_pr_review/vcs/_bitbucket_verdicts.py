"""Bitbucket parity Phase 4 (#874): poll the PR's own top-level comments for
verdict commands at review time.

Bitbucket-only, not a shared helper -- named _bitbucket_verdicts.py rather
than _verdicts.py for the same reason ai_pr_review.vcs._code_insights is
named the way it is (see that module's own docstring), so a contributor
doesn't mistake this for something github.py/gitlab.py also call into.

Bitbucket Pipelines has no comment-triggered event, so this module IS the
trigger: whatever `/ai-pr-review dismiss|false-positive|wont-fix|fixed F<n>`
and `/ai-pr-review feedback [F<n>] <text>` (#933) commands are sitting in the PR's comment log get applied the next time the
review pipeline runs, not immediately. There is no inline-comment-reply
path the way GitHub has (`dismiss_inline_reply` alongside
`dismiss_by_finding_id`) -- Bitbucket findings anchor to the diff via Code
Insights annotations, which aren't repliable, so a verdict command is
always a fresh top-level comment referencing an `F<n>` token, never a
reply to one. This maps onto GitHub's existing *body-level* dismiss shape
(`ai_pr_review.slash.github_ops.dismiss_by_finding_id`'s BODY branch), not
its inline-thread-reply sibling.

Authorization is fail-closed by design (issue #874's motivating case was a
secret-scanner match that needed dismissing, and a false accept here would
let any commenter silence a security finding): a permission-lookup failure
rejects the verdict, it never falls back to accepting it. This is the one
place in the Bitbucket-parity plan where fail-soft is the wrong default.

The owners file comes first (`_bitbucket_owners.py`, `.bitbucket/CODEOWNERS`):
`check_authority`'s endpoint is admin-only, so a bot account with write access
gets HTTP 403 from it for every commenter and could never authorize anyone. A
403 is its own outcome, "forbidden", because only a config change fixes it. It
stays retryable like "degraded", so the command applies on the first run after
the commenter is listed.

Idempotency has two independent halves. Suppression is idempotent for
free: writing the same fingerprint -> "dismissed" entry twice through
`marker.upsert_verdicts_marker` produces the same result either time.
Acknowledgement replies are not automatically idempotent the same way --
without the acks marker (`marker.build_acks_marker`/`extract_acks`), the
next run would re-parse the same command comment and post a second reply.
Rejected alternative for tracking acks: checking whether a command comment
already has a bot child reply, which costs an extra GET per command and
silently breaks if the reply POST succeeds but this run's body write
(carrying the updated acks marker) fails -- the ack set already rides
along in a body `post_findings` rewrites every run anyway, so recording it
there is free.

Issue #941: a comment can stay un-acked *on purpose* across many runs (a
retryable failure -- a degraded permission lookup, or a feedback-store
write that failed, see `comment_had_retryable_failure` below) and every
one of those runs re-derives the same reply. Without a second layer of
idempotency, that reply gets re-POSTed every run forever -- unbounded if
the failure is permanent (e.g. a Bitbucket token missing
`Repository:Write`, which fails identically on every future attempt).
Reply dedup closes this: every reply carries a semantic key (built from
fixed fields, e.g. `verdict:<finding_id>:<command>:<persisted>` -- never
from the rendered text, so a future wording change to a reply template
doesn't invalidate every key already posted) hashed into a second hidden
marker line. `_existing_reply_keys` scans the same `comments` this poll
already fetched (no extra API call) for prior bot replies carrying that
marker, and a reply whose `(parent id, key hash)` already appears there is
dropped before posting. This reuses the reply-vs-acks split already in
this module: the *ack* stays pending (so the next run's `check_authority`/
`feedback_store.append` gets a fresh chance -- self-heals once the token
scope is fixed), only the *duplicate reply* is suppressed. When the
underlying outcome actually changes (`persisted=False` becomes `True`
after the fix), the key changes too, so a fresh reply posts.

Accepted residual risks: (1) a comment carrying a forged marker/key-hash
pair could suppress one bot reply it doesn't own -- ownership on Bitbucket
is marker-only by design (see `_OWN_MARKERS` below), and the impact here
is a nuisance (one missed reply), not a security issue. (2) a reply posted
before this change carries no key line and can't be recognized as a
duplicate of anything -- each still-pending comment gets one more reply
after upgrading, then dedup applies normally from there. (3) two
concurrent pipeline runs can still race and both post before either sees
the other's reply in a fetched comment list -- the same race every
GET-then-POST pattern in this module already has.
"""

from __future__ import annotations

import datetime
import hashlib
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal

from ai_pr_review.feedback.models import FeedbackEntry
from ai_pr_review.slash.parser import (
    _FID_RE,
    ParseError,
    SlashCommand,
    parse_commands,
)
from ai_pr_review.slash.parser import (
    _sanitize_reason as _sanitize_free_text,
)
from ai_pr_review.vcs._bitbucket_owners import OWNERS_PATH, OwnersLoad
from ai_pr_review.vcs._body import format_http_error_body
from ai_pr_review.vcs._finding_ids import fingerprint_for_finding_id, split_fingerprint
from ai_pr_review.vcs.http import RecordingClient

if TYPE_CHECKING:
    # Deferred: see bitbucket.py's own TYPE_CHECKING import of the same name
    # for why this can't be a top-level import.
    from ai_pr_review.feedback.store import FeedbackStore
from ai_pr_review.vcs.marker import (
    ACKS_MARKER_HIDDEN_PREFIX,
    SKIP_MARKER,
    SKIP_MARKER_HIDDEN,
    SUMMARY_MARKER_HIDDEN_PREFIX,
    SUMMARY_MARKER_PREFIX,
    extract_acks,
)

_log = logging.getLogger(__name__)

# Cap how far back a single run scans, matching the acks marker's own
# bounded-growth cap (marker.py's _MAX_ACKED_IDS) -- a truly ancient verdict
# comment beyond this window is not silently honored forever, it just needs
# a rescan (add the ai-review-rescan label, or re-post the command) to be
# picked up, the same tradeoff every bounded-history mechanism in this repo
# makes.
_MAX_COMMENTS_SCANNED: Final[int] = 200

# Marker-only ownership gating (bitbucket.py's module docstring: "No author
# info exposed uniformly on comments -> marker-only ownership gating").
# A comment carrying any marker we write ourselves is never a candidate
# command comment to parse, regardless of what literal text it also
# contains.
# Stamped onto every ack reply this module posts (see apply_pending_verdicts'
# return-value construction below), and included in _OWN_MARKERS so a reply
# is never itself mistaken for a candidate command comment on a later run.
# Without this, a reply carries no ownership signal at all (the POST body is
# just {"content": {"raw": reply_text}}) -- the only thing stopping it from
# being re-parsed is that parse_commands requires "/ai-pr-review" at the
# start of a line, and the unsanitized commenter display_name interpolated
# into "@{actor} ..." (see _comment_actor's sanitization below) could in
# principle carry a newline that puts attacker-controlled text at
# line-start. If that text then read as a verdict command, _comment_account_id
# on the bot's OWN reply would resolve to the bot's own (write/admin) account
# -- laundering full verdict authority from an unprivileged comment into an
# apparently bot-authorized one. The marker closes this off unconditionally,
# independent of whether the newline theory is exploitable in practice.
_REPLY_MARKER_HIDDEN: Final[str] = "[//]: # (ai-pr-review-verdict-reply)"

# Issue #941: a second hidden marker line, carrying a hash of the reply's
# semantic key (never the rendered text -- see this module's own docstring
# for why), so a later run can recognize "I already posted a reply for
# this exact outcome under this exact comment" without re-deriving or
# storing the outcome anywhere else. Hashed rather than embedding the key
# directly so no user-controlled text (e.g. an unrecognized command token
# in a parse-error key) ever lands in a marker line this module itself
# scans for ownership. Its own line, distinct from _REPLY_MARKER_HIDDEN,
# so _OWN_MARKERS' substring-based ownership check (`_is_own_comment`)
# does not need to change at all.
_REPLY_KEY_MARKER_PREFIX: Final[str] = "[//]: # (ai-pr-review-verdict-reply-key:"

_OWN_MARKERS: Final[tuple[str, ...]] = (
    SUMMARY_MARKER_PREFIX,
    SUMMARY_MARKER_HIDDEN_PREFIX,
    SKIP_MARKER,
    SKIP_MARKER_HIDDEN,
    ACKS_MARKER_HIDDEN_PREFIX,
    _REPLY_MARKER_HIDDEN,
)

Verdict = Literal["dismissed", "fixed"]
_VERDICT_BY_CANONICAL_COMMAND: Final[dict[str, Verdict]] = {
    "false-positive": "dismissed",
    "wont-fix": "dismissed",
    "fixed": "fixed",
}

AuthorityCheck = Literal["authorized", "unauthorized", "degraded", "forbidden"]
_ROLE_RANK: Final[dict[str, int]] = {"read": 0, "write": 1, "admin": 2}

# Bitbucket account_ids observed live are either a bare UUID-ish hex string
# or "<numeric>:<uuid>" (e.g. "557058:9aa59bdf-2b71-431a-af18-286802c44d56",
# confirmed 2026-09-22 against a real workspace). check_authority() below
# interpolates account_id directly into Bitbucket's `q=` filter mini-language
# (`user.account_id="<value>"`), which is a different escaping domain than
# HTTP query-string encoding (httpx already handles that transparently) --
# a value containing a literal `"` could break out of the quoted filter
# expression and inject additional filter syntax. account_id itself always
# comes from Bitbucket's own comment payload (never typed by a commenter),
# so this is defense in depth rather than a demonstrated live exploit, but
# validating before interpolation is cheap and removes the question
# entirely rather than trusting the field's provenance to stay safe.
_ACCOUNT_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-zA-Z:-]+$")


@dataclass(frozen=True)
class VerdictPollResult:
    """Outcome of one polling pass over the PR's comments.

    ``verdicts`` is the full fingerprint -> verdict map after applying any
    newly-found commands (callers should merge this over, not alongside,
    whatever `extract_verdicts` already returned from the same body).
    ``newly_acked_ids`` are comment ids to add to the acks marker.
    ``replies`` are (comment_id, reply_text) pairs the caller should post,
    one per processed command comment -- rejections included, so a
    legitimately-authorized user hitting a transient permissions-API
    failure can tell "you're not allowed" from "could not verify, retry."
    Already-posted duplicates (issue #941 -- see this module's docstring)
    are filtered out before this is returned, so every pair here is safe
    for the caller to post unconditionally.
    """

    verdicts: dict[str, str] = field(default_factory=dict)
    newly_acked_ids: tuple[int, ...] = ()
    replies: tuple[tuple[int, str], ...] = ()
    errors: tuple[str, ...] = ()


def _comment_actor(item: dict[str, Any]) -> str:
    """The commenter's display name/nickname, sanitized before it's
    interpolated into a reply the BOT authors.

    `display_name`/`nickname` are fully user-controlled. Reusing
    `parser._sanitize_reason` (control chars stripped, newlines collapsed
    to spaces, length-capped, HTML-escaped) closes off both the direct
    risk (arbitrary markdown/mention text published under the bot's
    identity) and the newline-into-line-start risk `_REPLY_MARKER_HIDDEN`
    is the primary defense against -- this is defense in depth, not a
    substitute for that marker.
    """
    user = item.get("user") or {}
    raw = str(user.get("display_name") or user.get("nickname") or "there")
    sanitized = _sanitize_free_text(raw)
    return sanitized or "there"


def _comment_account_id(item: dict[str, Any]) -> str | None:
    user = item.get("user") or {}
    account_id = user.get("account_id")
    return str(account_id) if account_id else None


def _is_own_comment(body: str) -> bool:
    return any(marker in body for marker in _OWN_MARKERS)


def _reply_key_hash(key: str) -> str:
    """16 hex chars of sha256(key) -- enough to make an accidental
    collision between two distinct keys practically impossible for this
    module's purposes, short enough to keep the marker line unobtrusive."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _existing_reply_keys(
    comments: Sequence[dict[str, Any]],
) -> frozenset[tuple[int, str]]:
    """Return the ``(parent_id, key_hash)`` pairs of every bot reply already
    present in `comments` (issue #941).

    Scans the *entire* sequence, not the `_MAX_COMMENTS_SCANNED` window the
    main poll loop uses -- a bot reply can be newer than the command
    comment it replies to and would otherwise sort ahead of it in this
    `-updated_on`-sorted list, but a reply is never itself a command
    comment to apply, so scanning the full list here costs nothing the
    main loop's own cap is protecting against.
    """
    found: set[tuple[int, str]] = set()
    for item in comments:
        body = ((item.get("content") or {}).get("raw")) or ""
        if _REPLY_MARKER_HIDDEN not in body:
            continue
        parent = item.get("parent") or {}
        parent_id = parent.get("id")
        if not isinstance(parent_id, int):
            continue
        for line in body.splitlines():
            line = line.strip()
            if line.startswith(_REPLY_KEY_MARKER_PREFIX) and line.endswith(")"):
                key_hash = line[len(_REPLY_KEY_MARKER_PREFIX):-1]
                found.add((parent_id, key_hash))
    return frozenset(found)


def check_authority(
    client: RecordingClient,
    *,
    workspace: str,
    repo_slug: str,
    account_id: str,
    min_role: str,
) -> AuthorityCheck:
    """Check whether `account_id` holds at least `min_role` on this repo.

    Fail-closed: any lookup failure (non-2xx, malformed JSON, no matching
    permission row) returns something other than "authorized". Only a
    clean 2xx response whose permission rank meets or exceeds `min_role`
    returns "authorized". "degraded" (vs. "unauthorized") distinguishes a
    lookup that could not be completed from one that completed and found
    the commenter genuinely lacks access -- callers use this to word the
    rejection reply differently (issue #874's explicit requirement: a
    silent rejection is indistinguishable from the bot ignoring the
    command).

    The `q=user.account_id="..."` filter is a server-side hint, not a
    trust boundary: this repo's own `bitbucket.py` documents that
    Bitbucket "sometimes ignores q on rich-text fields", and
    `user.account_id` is not among the fields Bitbucket's own docs list as
    filterable on this endpoint. If the filter is silently ignored, an
    unverified `values[0]` could belong to an arbitrary member of the
    repository's permission roster -- plausibly an admin -- which would
    grant "authorized" to any commenter regardless of their actual role.
    Every row is therefore re-verified client-side against `account_id`
    (and `repository.full_name`, when present) before its `permission`
    is trusted; a response whose rows carry no `user` field at all to
    verify against is treated as "degraded", not "authorized" -- the same
    fail-closed posture as an outright HTTP or JSON failure, since "cannot
    verify" and "verified and failed" must never collapse into the same
    outcome as "verified and passed".
    """
    if not _ACCOUNT_ID_RE.match(account_id):
        _log.warning(
            "ai-pr-review: account_id %r does not match the expected "
            "Bitbucket account_id shape; refusing to interpolate it into "
            "the permissions q= filter",
            account_id,
        )
        return "degraded"

    url = f"/workspaces/{workspace}/permissions/repositories/{repo_slug}"
    params = {"q": f'user.account_id="{account_id}"'}
    resp = client.request("GET", url, params=params)
    if resp.status_code == 403:
        # Bitbucket allows this endpoint only for repository admins, so the
        # bot account is not an admin. A retry cannot fix this, only a change
        # of the bot's role or an owners file can.
        _log.warning(
            "ai-pr-review: permission lookup for account %s was refused (HTTP "
            "403): the bot account is not an admin of %s/%s, or its token lacks "
            "the permission. A commenter listed on a '*' line of %s does not need "
            "this lookup. Response: %s",
            account_id, workspace, repo_slug, OWNERS_PATH,
            format_http_error_body(resp.text),
        )
        return "forbidden"
    if resp.status_code >= 400:
        _log.warning(
            "ai-pr-review: permission lookup failed for account %s: HTTP %d",
            account_id, resp.status_code,
        )
        return "degraded"
    try:
        data = resp.json() or {}
    except ValueError as exc:
        _log.warning(
            "ai-pr-review: permission lookup for account %s returned "
            "unparseable JSON: %s", account_id, exc,
        )
        return "degraded"
    values = data.get("values")
    if not isinstance(values, list) or not values:
        return "unauthorized"

    saw_any_user_field = False
    matched_role: str | None = None
    for row in values:
        if not isinstance(row, dict):
            continue
        row_user = row.get("user")
        if not isinstance(row_user, dict) or "account_id" not in row_user:
            continue
        saw_any_user_field = True
        if row_user.get("account_id") != account_id:
            continue
        # Live-verified (2026-09-22 against a real Bitbucket Cloud
        # workspace): the `repository` object on this endpoint carries
        # `name`/`full_name`, never `slug` -- the field this code
        # originally checked for. That made the repo cross-check
        # permanently inert (the `"slug" in row_repo` guard was always
        # False), not a live vulnerability, since the endpoint URL itself
        # already scopes every row to `repo_slug`'s repository -- but dead
        # code checking a nonexistent field is worth fixing to actually do
        # what it claims. `full_name` (`workspace/repo_slug`) is the
        # unambiguous identifier; `name` alone could collide with a
        # same-named repo in a different workspace.
        row_repo = row.get("repository")
        if (
            isinstance(row_repo, dict)
            and "full_name" in row_repo
            and row_repo.get("full_name") != f"{workspace}/{repo_slug}"
        ):
            continue
        matched_role = str(row.get("permission") or "").lower()
        break

    if matched_role is None:
        if not saw_any_user_field:
            # The response has no `user` field on any row -- either the q
            # filter really did return a filtered-to-one-row response
            # (Bitbucket's REST 2.0 often omits echoing filter fields back)
            # or something unexpected about the response shape. Either
            # way, this can't be verified as belonging to `account_id`, so
            # it must not be trusted as if it did.
            _log.warning(
                "ai-pr-review: permission lookup for account %s returned "
                "rows with no verifiable user.account_id; cannot confirm "
                "the q filter was honored",
                account_id,
            )
            return "degraded"
        return "unauthorized"

    min_rank = _ROLE_RANK.get(min_role, _ROLE_RANK["write"])
    role_rank = _ROLE_RANK.get(matched_role, -1)
    return "authorized" if role_rank >= min_rank else "unauthorized"


def _utcnow_iso() -> str:
    """Same timestamp format `slash/handlers.py`'s `build_entry` uses, so
    entries from both providers are byte-identical in shape."""
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _reply_for_parse_error(actor: str, err: ParseError) -> str:
    token = err.unknown_token or "?"
    return (
        f"@{actor} `{token}` is not a recognized `/ai-pr-review` command. "
        "Verdict commands on Bitbucket must reference a finding, e.g. "
        "`/ai-pr-review dismiss F3 <reason>`."
    )


def _reply_for_missing_finding_id(actor: str, command: SlashCommand) -> str:
    return (
        f"@{actor} `/ai-pr-review {command.name}` needs a finding ID on "
        "Bitbucket, e.g. `/ai-pr-review dismiss F3 <reason>` -- there is no "
        "inline comment to reply to that would otherwise identify which "
        "finding this targets."
    )


def _split_feedback_text(reason: str) -> tuple[int | None, str]:
    """Split ``reason`` of a ``feedback`` command into ``(finding_id, text)``.

    ``reason`` is already sanitized by the parser. A first word shaped like
    ``F3`` or ``[F3]`` is the optional finding id. The rest is the text.
    """
    words = reason.split(None, 1)
    if words:
        match = _FID_RE.match(words[0])
        if match:
            return int(match.group(1)), words[1] if len(words) > 1 else ""
    return None, reason


def _reply_for_feedback_usage(actor: str) -> str:
    return (
        f"@{actor} `/ai-pr-review feedback` needs text, e.g. "
        "`/ai-pr-review feedback F3 <what the review got wrong>`. The `F<n>` is "
        "optional. Text that looks like a secret, such as a token, is removed "
        "before the check, so write the note without it. Nothing was saved."
    )


def _reply_for_feedback(
    actor: str, finding_id: int | None, *, persisted: bool | None
) -> str:
    """*persisted* has the same three states as in `_reply_for_verdict`."""
    target = f" on **F{finding_id}**" if finding_id is not None else ""
    if persisted is None:
        reply = (
            f"@{actor} read your feedback{target}, but the learning loop is "
            "disabled on this repo, so nothing was saved. See "
            "docs/learning-loop.md to enable it."
        )
    elif persisted is False:
        reply = (
            f"@{actor} your feedback{target} was **not** saved to the "
            "learning-loop store. Check that the Bitbucket API token has "
            "Repository:Write (see docs/bitbucket-setup.md)."
        )
    else:
        reply = (
            f"@{actor} saved your feedback{target}. Later reviews on this "
            "repo will use it."
        )
    return reply


def _reply_for_unknown_finding_id(actor: str, finding_id: int) -> str:
    return (
        f"@{actor} F{finding_id} was not found in the current review. It "
        "may be from an older run, or already resolved."
    )


ForbiddenContext = Literal["not-listed", "no-file", "admin-only"]


def _forbidden_context(owners: OwnersLoad | None, min_role: str) -> ForbiddenContext:
    """Why the owners file could not authorize a commenter, for the reply."""
    if min_role == "admin":
        return "admin-only"
    if owners is None or owners.owners is None:
        return "no-file"
    return "not-listed"


def _reply_for_author_refused(actor: str) -> str:
    return (
        f"@{actor} the pull request author cannot clear a finding on their own "
        "pull request, so this command was not applied. Ask someone else with "
        "write access to run it."
    )


def _reply_for_author_unreadable(actor: str) -> str:
    return (
        f"@{actor} could not read the pull request author right now, so this "
        "command was not applied. The next review run tries again."
    )


def _reply_for_authority(
    actor: str, check: AuthorityCheck, forbidden: ForbiddenContext = "not-listed"
) -> str:
    if check == "unauthorized":
        return (
            f"@{actor} you need write access to this repository to use "
            "`/ai-pr-review` commands, so this one was not applied."
        )
    if check == "forbidden":
        cannot_check = (
            "the review bot cannot check repository roles (Bitbucket answered "
            "HTTP 403: the bot account is not an admin, or its token lacks the "
            "permission)"
        )
        if forbidden == "admin-only":
            return (
                f"@{actor} `AI_BITBUCKET_VERDICT_MIN_ROLE` is `admin`, so only a "
                f"role check can authorize this command, and {cannot_check}. "
                "This command was not applied. A retry does not help. Make the "
                "bot account an admin of this repository. The next review run "
                "then applies this command."
            )
        if forbidden == "no-file":
            return (
                f"@{actor} `{OWNERS_PATH}` was not found, could not be read, or is larger than 64 KiB, "
                f"and {cannot_check}. This command was not applied. A retry does "
                f"not help. Add the file with a `*` line that lists your account, "
                "or make the bot account an admin. The next review run then "
                "applies this command."
            )
        return (
            f"@{actor} you are not listed on a `*` line of `{OWNERS_PATH}`, and "
            f"{cannot_check}. This command was not applied. A retry does not "
            f"help. Add your account to that line, or ask a repository admin to "
            "do it. The next review run then applies this command."
        )
    return (
        f"@{actor} could not verify your repository permissions right now, "
        "so this command was not applied. Try again, or ask someone with "
        "write access to re-run the review."
    )


def _reply_for_verdict(
    actor: str,
    command: SlashCommand,
    verdict: Verdict,
    *,
    persisted: bool | None,
) -> str:
    """*persisted* (issue #906):
    - ``None`` -- the learning loop is off (``AI_FEEDBACK_LOOP`` unset), or
      this verdict (``fixed``) never persists on either provider.
    - ``True`` -- the entry was written to the learning-loop store.
    - ``False`` -- writing was attempted and failed (e.g. the token lacks
      Repository:Write, or a network/API error) -- fail-soft: the
      suppression on this PR still took effect, only the cross-PR learning
      is missing, and the reply says so plainly rather than the ambiguous
      "applied, not persisted."
    """
    if verdict == "fixed":
        sha_note = f" (commit `{command.commit_sha}`)" if command.commit_sha else ""
        return (
            f"@{actor} marked **F{command.finding_id}** as `fixed`{sha_note}. "
            "It will be re-evaluated on the next review run."
        )
    reply = (
        f"@{actor} marked **F{command.finding_id}** as `{command.name}`. "
        "This finding is suppressed on this PR."
    )
    if persisted is None:
        reply += (
            " The learning loop is disabled on this repo, so future reviews "
            "won't learn from this -- see docs/learning-loop.md to enable it."
        )
    elif persisted is False:
        reply += (
            " It was **not** saved to the learning-loop store, so future "
            "reviews will not learn from this -- check that the Bitbucket "
            "API token has Repository:Write (see docs/bitbucket-setup.md)."
        )
    return reply


def _authorize(
    client: RecordingClient,
    *,
    workspace: str,
    repo_slug: str,
    account_id: str,
    min_role: str,
    item: dict[str, Any],
    owners: OwnersLoad | None,
) -> AuthorityCheck:
    """Decide whether the commenter may apply a verdict.

    The owners file comes first, because it
    needs no API call and works for a bot account that has only write access.
    A listed commenter is authorized. Anyone else falls through to the
    permission lookup, which only an admin bot account can pass. A missing or
    unreadable owners file also falls through, so the check never authorizes on
    a guess.

    ``verdict_min_role=admin`` turns the owners file off: an operator who
    asked for admins only did not ask for a list of names to widen that.

    The owners file comes from the destination branch only (see
    ``load_verdict_owners``), so a pull request cannot add its own author.
    """
    if owners is not None and owners.owners is not None and min_role != "admin":
        user = item.get("user") or {}
        uuid = user.get("uuid")
        who = {
            "account_id": account_id,
            "uuid": str(uuid) if uuid else None,
        }
        kind = owners.owners.matches(**who)
        if kind is not None:
            _log.info(
                "ai-pr-review: verdict authorized for account %s through %s "
                "(%s match, destination branch)",
                account_id, OWNERS_PATH, kind,
            )
            return "authorized"
    return check_authority(
        client, workspace=workspace, repo_slug=repo_slug,
        account_id=account_id, min_role=min_role,
    )


def apply_pending_verdicts(
    client: RecordingClient,
    *,
    workspace: str,
    repo_slug: str,
    comments: Sequence[dict[str, Any]],
    existing_body: str,
    min_role: str,
    feedback_store: FeedbackStore | None = None,
    owners: OwnersLoad | None = None,
    pr_author_account_id: str | None = None,
    pr_author_unreadable: bool = False,
) -> VerdictPollResult:
    """Poll `comments` (already fetched by the caller, see bitbucket.py's
    `_fetch_comments` cache) for `/ai-pr-review` verdict commands and apply
    any new ones.

    `existing_body` is the current summary comment body, used both to
    resolve `F<n>` -> fingerprint (`fingerprint_for_finding_id`) and to
    read which comment ids are already acknowledged (`extract_acks`) so a
    rerun never double-replies.

    `feedback_store` (issue #906): when given, a `false-positive`/`wont-fix`
    verdict also persists a `FeedbackEntry` there (`fixed` never does, on
    either provider -- see `_reply_for_verdict`'s docstring). `None` means
    the learning loop is off for this run (``AI_FEEDBACK_LOOP`` unset);
    every verdict still applies to the PR exactly as it always did, only
    persistence is skipped. Authority for a store write is the same
    `check_authority`/`min_role` check already gating suppression itself
    (issue #906 Q8) -- no separate check.
    """
    from ai_pr_review.vcs.marker import extract_verdicts

    verdicts = dict(extract_verdicts(existing_body))
    already_acked = extract_acks(existing_body)
    newly_acked: list[int] = []
    # Issue #941: key alongside each reply is a stable identifier for "this
    # exact outcome, for this exact comment" -- never the rendered text
    # (see this module's docstring). Kept parallel to `replies` rather than
    # merged into `VerdictPollResult` itself, since callers outside this
    # module never need to see it.
    replies: list[tuple[int, str, str]] = []
    errors: list[str] = []
    authority_cache: dict[str, AuthorityCheck] = {}
    already_replied = _existing_reply_keys(comments)

    for item in comments[:_MAX_COMMENTS_SCANNED]:
        comment_id = item.get("id")
        if not isinstance(comment_id, int):
            continue
        if comment_id in already_acked:
            continue
        body = ((item.get("content") or {}).get("raw")) or ""
        if _is_own_comment(body):
            continue
        parsed = parse_commands(body)
        if not parsed:
            continue

        actor = _comment_actor(item)
        account_id = _comment_account_id(item)
        comment_had_a_command = False
        # True only for a "degraded" check_authority() outcome -- a
        # transient permission-lookup failure that a LATER run's lookup
        # could plausibly resolve differently, unlike every other
        # rejection reason here (malformed command, missing F<n>, unknown
        # F<n>, or a comment with no account_id at all -- Bitbucket
        # comments don't gain a user field on a later fetch), which are
        # all durable properties of the comment itself that retrying gains
        # nothing from. Keeping the comment un-acked when this fires means
        # the next run's lookup gets a fresh chance instead of the
        # rejection becoming permanent on what may have been a one-off API
        # blip.
        comment_had_retryable_failure = False

        for result in parsed:
            if isinstance(result, ParseError):
                token = result.unknown_token or "?"
                replies.append(
                    (comment_id, f"parse-error:{token}", _reply_for_parse_error(actor, result))
                )
                comment_had_a_command = True
                continue

            command = result
            is_feedback = command.canonical_name == "feedback"
            if not is_feedback and command.canonical_name not in _VERDICT_BY_CANONICAL_COMMAND:
                # Not a verdict or feedback command (explain/revise) -- out of
                # scope for this poller, which only ever applies
                # dismiss/false-positive/wont-fix/fixed and feedback. Leave it
                # alone entirely: don't ack it, don't reply, so a future phase
                # that does handle these commands isn't starved of seeing
                # them by this one having already marked the comment acked.
                continue

            comment_had_a_command = True
            feedback_reason = ""
            finding_id = command.finding_id
            if is_feedback:
                # The parser peels an F<n> only for the verdict commands, so
                # the first word of a feedback reason is still in the text.
                finding_id, feedback_reason = _split_feedback_text(command.reason)
                if not feedback_reason:
                    replies.append(
                        (comment_id, "feedback-usage", _reply_for_feedback_usage(actor))
                    )
                    continue
            elif finding_id is None:
                replies.append(
                    (
                        comment_id,
                        f"missing-fid:{command.canonical_name}",
                        _reply_for_missing_finding_id(actor, command),
                    )
                )
                continue

            fp: str | None = None
            if finding_id is not None:
                fp = fingerprint_for_finding_id([existing_body], finding_id)
                if fp is None:
                    replies.append(
                        (
                            comment_id,
                            f"unknown-fid:{finding_id}",
                            _reply_for_unknown_finding_id(actor, finding_id),
                        )
                    )
                    continue

            if account_id is None:
                replies.append(
                    (comment_id, "authority:degraded", _reply_for_authority(actor, "degraded"))
                )
                errors.append(
                    f"apply_pending_verdicts: comment {comment_id} has no "
                    "account_id, treating as a failed permission check"
                )
                continue

            if not is_feedback:
                # GitHub refuses a verdict command from the PR author, so the
                # author cannot clear their own blocker. Bitbucket does the
                # same, before any role lookup (GHSA-r6qw-75pj-xmjm). An
                # author that could not be read refuses too, and the comment
                # stays un-acked so a later run can try again.
                if pr_author_unreadable:
                    replies.append(
                        (comment_id, "author:unreadable", _reply_for_author_unreadable(actor))
                    )
                    comment_had_retryable_failure = True
                    continue
                if pr_author_account_id is not None and account_id == pr_author_account_id:
                    replies.append((comment_id, "author:refused", _reply_for_author_refused(actor)))
                    continue

            cached = authority_cache.get(account_id)
            if cached is None:
                cached = _authorize(
                    client, workspace=workspace, repo_slug=repo_slug,
                    account_id=account_id, min_role=min_role, item=item,
                    owners=owners,
                )
                authority_cache[account_id] = cached
            check = cached
            if check != "authorized":
                # "forbidden" is retryable too: it heals once the owners file
                # lists the commenter, or the bot account gets admin. The
                # reply-key dedup keeps the repeated reply to one.
                if check in ("degraded", "forbidden"):
                    comment_had_retryable_failure = True
                context = _forbidden_context(owners, min_role)
                key = f"authority:{check}" + (f":{context}" if check == "forbidden" else "")
                replies.append(
                    (comment_id, key, _reply_for_authority(actor, check, context))
                )
                continue

            if is_feedback:
                persisted_fb: bool | None = None
                if feedback_store is not None:
                    source, file_ = "", ""
                    if fp is not None:
                        source, file_, _line, _text_hash = split_fingerprint(fp)
                    extras: dict[str, Any] = {}
                    if finding_id is not None:
                        extras["finding_id"] = finding_id
                    else:
                        extras["context_missing"] = True
                    # Separates feedback lines in one comment in the store's
                    # comment-id dedup key. Two `feedback F3` lines, or a
                    # verdict and a `feedback F3` line, share the comment id
                    # and the finding id, so the key needs the line text too.
                    extras["source_line_key"] = _reply_key_hash(feedback_reason)
                    # Same keys `slash/handlers.py:build_entry` always writes.
                    # This poller has no judge data to recover, so they stay at
                    # their "unknown" values.
                    extras["judge_verdict"] = None
                    extras["corroborated"] = False
                    extras["confidence"] = None
                    extras["source_comment_id"] = comment_id
                    persisted_fb = feedback_store.append(
                        FeedbackEntry(
                            ts=_utcnow_iso(),
                            command="feedback",
                            reason=feedback_reason,
                            source=source,
                            file=file_,
                            extras=extras,
                        )
                    )
                    if persisted_fb is False:
                        comment_had_retryable_failure = True
                        errors.append(
                            f"apply_pending_verdicts: comment {comment_id}: "
                            "feedback store append failed, will retry on next run"
                        )
                fb_state = "none" if persisted_fb is None else str(persisted_fb).lower()
                replies.append(
                    (
                        comment_id,
                        f"feedback:{finding_id}:{fb_state}:{_reply_key_hash(feedback_reason)}",
                        _reply_for_feedback(actor, finding_id, persisted=persisted_fb),
                    )
                )
                continue

            assert fp is not None  # verdict commands always carry an F<n>
            verdict = _VERDICT_BY_CANONICAL_COMMAND[command.canonical_name]
            verdicts[fp] = verdict

            persisted: bool | None = None
            if verdict == "dismissed" and feedback_store is not None:
                source, file_, _line, _text_hash = split_fingerprint(fp)
                entry = FeedbackEntry(
                    ts=_utcnow_iso(),
                    command=command.canonical_name,
                    reason=command.reason,
                    source=source,
                    file=file_,
                    extras={
                        "finding_id": command.finding_id,
                        # Issue #906 Q6: lets the store's comment-id dedup
                        # recognize this exact command if the same comment
                        # is reprocessed on a later run (see
                        # _find_comment_id_duplicate's docstring).
                        "source_comment_id": comment_id,
                    },
                )
                persisted = feedback_store.append(entry)
                if persisted is False:
                    # A failed store write is retryable the same way a
                    # degraded authority check is (see this flag's docstring
                    # above): leaving the comment un-acked means the next
                    # run's append() attempt gets a fresh chance instead of
                    # the loss becoming permanent. The store's comment-id
                    # dedup (issue #906 Q6) makes this safe even if the
                    # write actually landed despite reporting failure.
                    comment_had_retryable_failure = True
                    errors.append(
                        f"apply_pending_verdicts: comment {comment_id} "
                        f"finding {command.finding_id}: feedback store "
                        "append failed, will retry on next run"
                    )

            persisted_key = "none" if persisted is None else str(persisted).lower()
            replies.append(
                (
                    comment_id,
                    f"verdict:{command.finding_id}:{command.canonical_name}:{persisted_key}",
                    _reply_for_verdict(actor, command, verdict, persisted=persisted),
                )
            )

        if comment_had_a_command and not comment_had_retryable_failure:
            newly_acked.append(comment_id)

    # Issue #941 review finding: `already_replied` only covers replies from
    # *prior* runs (derived from `comments`, fetched before this loop ran).
    # Two commands processed in this same pass can independently produce
    # the same key under the same parent -- e.g. two distinct malformed
    # commands in one comment both resolving to the same
    # `missing-fid:<canonical_name>` key, since that key has no
    # per-command discriminator beyond the command name. Without also
    # deduping against replies queued earlier in *this* loop, both would
    # post, defeating the "one reply per outcome" intent for that case
    # even though cross-run dedup (the actual #941 symptom) is unaffected.
    queued_this_run: set[tuple[int, str]] = set()
    marked_replies_list: list[tuple[int, str]] = []
    for comment_id, key, text in replies:
        dedup_key = (comment_id, _reply_key_hash(key))
        if dedup_key in already_replied or dedup_key in queued_this_run:
            continue
        queued_this_run.add(dedup_key)
        marked_replies_list.append(
            (
                comment_id,
                f"{text}\n\n{_REPLY_MARKER_HIDDEN}\n"
                f"{_REPLY_KEY_MARKER_PREFIX}{_reply_key_hash(key)})",
            )
        )
    marked_replies = tuple(marked_replies_list)
    return VerdictPollResult(
        verdicts=verdicts,
        newly_acked_ids=tuple(newly_acked),
        replies=marked_replies,
        errors=tuple(errors),
    )
