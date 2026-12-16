"""GitHub VCS provider.

Implements the VcsProvider protocol for GitHub REST + GraphQL. All stale
cleanup is marker-gated (closes #183, #184); cleanup runs only after a
successful post (2.FR-10).
"""

from __future__ import annotations

import dataclasses
import logging
import re
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, cast
from urllib.parse import quote

import httpx

from ai_pr_review.findings.models import Finding
from ai_pr_review.review.fork_gate import ForkGateFacts
from ai_pr_review.vcs._blockers import PriorBlocker, PriorBlockers, StaleScope, WaivedBlocker
from ai_pr_review.vcs._body import (
    GITHUB_MAX_BODY_SIZE,
    SLASH_COMMANDS_DOC_URL,
    compute_headline,
    truncate_body,
)
from ai_pr_review.vcs._inline import (
    is_inline_eligible,
    is_suggestion_range_valid,
    is_suggestion_safe,
    partition_findings,
    split_body_findings,
)
from ai_pr_review.vcs._permission import fetch_permission, fetch_role, has_write_permission
from ai_pr_review.vcs._stale import graphql_bot_login, is_owned_by_us
from ai_pr_review.vcs._thread import (
    count_unresolved_owned_threads,
)
from ai_pr_review.vcs._thread import (
    first_comment_author_login as _first_comment_author_login,
)
from ai_pr_review.vcs._thread import (
    first_comment_body as _first_comment_body,
)
from ai_pr_review.vcs._upsert import advance_sha_marker, upsert_comment
from ai_pr_review.vcs._waivers import Waiver, build_waivers_marker
from ai_pr_review.vcs.http import RecordingClient, RetryPolicy, TapeRecorder
from ai_pr_review.vcs.marker import (
    ID_MAP_MARKER_PREFIX,
    INLINE_MARKER,
    SUMMARY_MARKER_PREFIX,
    append_inline_marker,
    append_skip_marker,
    build_summary_marker,
    extract_summary_sha,
    has_skip_marker,
)
from ai_pr_review.vcs.protocol import (
    DiffContext,
    FindingsResult,
    PostEvent,
    StaleResult,
    SummaryResult,
)

if TYPE_CHECKING:
    from ai_pr_review.vcs._canonical import CanonicalReview, Classified, PriorThread

_log = logging.getLogger(__name__)

_BOT_LOGIN_DEFAULT: Final[str] = "github-actions[bot]"

_GRAPHQL_PATH: Final[str] = "/graphql"

# How to clear an earlier blocking finding (GHSA-r6qw-75pj-xmjm).
_PRIOR_BLOCKER_HINT: Final[str] = (
    "Someone with write access other than the pull request author replies "
    "`/ai-pr-review fixed F<n>` when a finding is fixed, or uses `dismiss`, "
    "`false-positive` or `wont-fix`. The author's own command is refused."
)


def _thread_in_scope(thread: Mapping[str, Any], scope: StaleScope) -> bool:
    """True when this run re-evaluated the lines of a GraphQL review thread."""
    path = thread.get("path")
    if not isinstance(path, str) or not path:
        return scope.full
    line = thread.get("line")
    start = thread.get("startLine")
    if not isinstance(line, int):
        return scope.touches(path, (), outdated=True)
    first = start if isinstance(start, int) and start <= line else line
    return scope.touches(
        path, range(first, line + 1), outdated=bool(thread.get("isOutdated"))
    )


# Review states `_list_prior_bot_reviews()` keeps -- every state a review can
# be submitted in except PENDING (a draft review with no visible body; our
# own reviews are always created with an explicit `event`, so the bot itself
# never leaves one PENDING). Excluding it is a deliberate narrowing for the
# canonical-review-reuse read path specifically -- see `_list_reviews_paginated`'s
# docstring for why `list_bot_reviews()` does not apply this same filter.
_CANONICAL_REVIEW_STATES: Final[frozenset[str]] = frozenset(
    {"CHANGES_REQUESTED", "COMMENTED", "APPROVED", "DISMISSED"}
)


def _blob_link(*, owner: str, repo: str, head_sha: str, file: str, line: int | None) -> str:
    """Build a GitHub blob-permalink URL, optionally anchored to a line.

    Used only for body-level findings, which have no diff-line anchor of
    their own for a reviewer to click through to (unlike an inline review
    comment, which GitHub already anchors natively). The documented
    diff-view anchor format requires a comment ID that doesn't exist for a
    body-level finding (confirmed live: an existing inline comment's
    `html_url` is `.../pull/{n}#discussion_r{comment_id}`, not a path-hash
    scheme) -- the blob permalink is the only always-constructible target.

    `Finding.file` carries no documented "always repo-relative" contract,
    and at least one static analyzer has been observed emitting an absolute
    container path (e.g. `/workspace/ai_pr_review/vcs/github.py`) instead --
    a leading "/" would otherwise survive into `quoted_path` as an empty
    first segment, producing a double-slash URL. Stripped here defensively;
    the resulting link may still point at the wrong location for a
    genuinely absolute path (that's the analyzer's bug to fix, tracked
    separately), but it is at least never malformed.
    """
    quoted_path = "/".join(quote(seg) for seg in file.lstrip("/").split("/"))
    url = f"https://github.com/{owner}/{repo}/blob/{head_sha}/{quoted_path}"
    if line is not None:
        url += f"#L{line}"
    return url


def _discussion_link(*, owner: str, repo: str, pr_number: int, comment_id: int) -> str:
    """Build a permalink to an existing inline review comment's thread.

    Format confirmed live against an existing inline comment's `html_url`
    (see `_blob_link`'s docstring, which found the same fact while building
    the sibling body-level-finding link): `.../pull/{n}#discussion_r{id}`.
    Used by `_render_carried_forward_section` (#766) so a still-open thread
    from an earlier review is one click away instead of buried in history.
    """
    return f"https://github.com/{owner}/{repo}/pull/{pr_number}#discussion_r{comment_id}"


_CARRIED_FORWARD_SECTION_RE = re.compile(
    r"\n\n### Still open from earlier reviews \((\d+)\)\n((?:- .+\n?)+)"
)


def strip_carried_forward_entry(body: str, comment_id: int) -> str:
    """Remove one bullet from a review body's "Still open from earlier
    reviews" section (`_render_carried_forward_section`), keyed by the inline
    comment id its `#discussion_r{id}` link points at, and update or remove
    the section header's count to match.

    `_record_verdict` (slash/github_ops.py) calls this when a human
    resolves the exact thread a carried-forward bullet still names: the invisible verdict
    marker gets updated in the same PUT via `upsert_verdicts_marker`, but
    without this, the *visible* markdown would still read "Still open from
    earlier reviews (1)" for a finding that was just marked fixed/dismissed —
    stale until the next full review run re-renders the body from scratch.
    Found live on PR #811: a `/ai-pr-review fixed` reply correctly resolved
    the thread and recorded the verdict, but the canonical review's own
    posted text kept naming that same finding as still open.

    No-op (returns `body` unchanged) if the section is absent, or present but
    doesn't name this comment id — this must never raise or corrupt a body it
    doesn't fully recognize; the verdict marker update is the operation that
    actually matters, this is a best-effort cosmetic follow-on to it.
    """
    match = _CARRIED_FORWARD_SECTION_RE.search(body)
    if match is None:
        return body
    bullets_block = match.group(2)
    lines = [ln for ln in bullets_block.splitlines() if ln.strip()]
    anchor = f"#discussion_r{comment_id})"
    remaining = [ln for ln in lines if anchor not in ln]
    if len(remaining) == len(lines):
        return body  # this bullet isn't in the section; nothing to change
    if not remaining:
        # That was the only bullet -- drop the whole section (header, blank
        # separators, and all), not just the now-empty bullet block.
        return body[: match.start()] + body[match.end():]
    new_section = (
        f"\n\n### Still open from earlier reviews ({len(remaining)})\n"
        + "\n".join(remaining)
    )
    return body[: match.start()] + new_section + body[match.end():]


_CARRIED_FORWARD_SEVERITY_RE = re.compile(r"\*\*\[(Critical|High|Medium|Low)\]\*\*")

_HEADLINE_RE = re.compile(
    r"(?P<icon>\S+) \*\*Overall Risk:\*\* (?P<risk>None|Unknown|Critical|High|Medium|Low)"
    r"(?P<lower> or lower)? \| \*\*Findings:\*\* (?P<count>\d+) \((?P<inline>\d+) inline\)"
)

_SEVERITY_RANK: Final[dict[str, int]] = {"Low": 0, "Medium": 1, "High": 2, "Critical": 3}


def carried_forward_entry_severity(body: str, comment_id: int) -> str | None:
    """Return the severity label of the "Still open" bullet that names
    `comment_id`, or `None` if the section or the bullet is absent.

    Read before `strip_carried_forward_entry` removes the bullet, so
    `adjust_headline_after_dismissal` knows what the dismissed finding was.
    """
    match = _CARRIED_FORWARD_SECTION_RE.search(body)
    if match is None:
        return None
    anchor = f"#discussion_r{comment_id})"
    for line in match.group(2).splitlines():
        if anchor in line:
            sev = _CARRIED_FORWARD_SEVERITY_RE.search(line)
            return sev.group(1) if sev else None
    return None


def adjust_headline_after_dismissal(body: str, severity: str) -> str:
    """Update the `Overall Risk | Findings` headline after one carried-forward
    finding of `severity` was dismissed (#1049).

    A carried-forward thread counts once toward the findings total and once
    toward the inline count, so both drop by one. The risk level can only be
    recomputed exactly when the dismissed finding was below it, since the
    body does not record the other findings' severities. In that case the
    risk is unchanged. Otherwise the risk is rewritten as "<risk> or lower",
    which stays true whatever else remains. A count of zero gives `None`
    (unless the run had failed agents, shown as `Unknown`, which is kept).

    No-op if the headline is not found. Never raises.
    """
    match = _HEADLINE_RE.search(body)
    if match is None:
        return body
    from ai_pr_review.vcs._body import severity_icon

    risk = match.group("risk")
    count = max(int(match.group("count")) - 1, 0)
    inline = max(int(match.group("inline")) - 1, 0)
    icon = match.group("icon")
    lower = match.group("lower") or ""
    if count == 0 and risk != "Unknown":
        risk, lower = "None", ""
        icon = severity_icon(risk)
    elif (
        risk in _SEVERITY_RANK
        and severity in _SEVERITY_RANK
        and _SEVERITY_RANK[severity] >= _SEVERITY_RANK[risk]
    ):
        lower = " or lower"
    headline = (
        f"{icon} **Overall Risk:** {risk}{lower} | "
        f"**Findings:** {count} ({inline} inline)"
    )
    return body[: match.start()] + headline + body[match.end():]


def recompute_headline_after_dismissal(
    body: str, fingerprint: str | None
) -> str:
    """Recompute the headline from the headline-map marker minus
    `fingerprint` (#1049), and write both back. Returns `body` unchanged when
    there is no headline, no marker, or `fingerprint` is not in the marker, so
    the caller can fall back to `adjust_headline_after_dismissal`.
    """
    from ai_pr_review.findings.models import Finding
    from ai_pr_review.vcs._body import compute_headline, severity_icon
    from ai_pr_review.vcs.marker import extract_headline_map, replace_headline_map_marker

    entries = extract_headline_map(body)
    match = _HEADLINE_RE.search(body)
    if entries is None or match is None or fingerprint not in entries:
        return body
    remaining = {fp: v for fp, v in entries.items() if fp != fingerprint}
    stubs = [
        Finding(
            severity=cast("Any", sev),
            confidence=0,
            finding="(headline map entry)",
            category="other",
            file="",
            line=None,
        )
        for sev, _inline in remaining.values()
    ]
    failed = ["unknown"] if match.group("risk") == "Unknown" else []
    headline = compute_headline(stubs, failed)
    inline = sum(1 for _sev, is_inline in remaining.values() if is_inline)
    text = (
        f"{severity_icon(headline.risk)} **Overall Risk:** {headline.risk} | "
        f"**Findings:** {headline.count} ({inline} inline)"
    )
    body = body[: match.start()] + text + body[match.end():]
    return replace_headline_map_marker(body, remaining)


def _parse_next_link(link_header: str) -> str | None:
    """Extract the rel=next URL from a GitHub Link response header."""
    if not link_header:
        return None
    for part in link_header.split(","):
        segs = part.strip().split(";")
        if len(segs) < 2:
            continue
        url = segs[0].strip().lstrip("<").rstrip(">")
        rels = [s.strip() for s in segs[1:]]
        if 'rel="next"' in rels:
            return url
    return None


def _safe_int(value: object, default: int = 0) -> int:
    """Convert value to int, returning default on ValueError/TypeError.

    Logs a warning when a non-None value cannot be converted, so unexpected
    API payloads (schema changes, malformed responses) are visible in logs.
    """
    try:
        if isinstance(value, (int, float, str, bytes)):
            return int(value)
    except (ValueError, TypeError):
        pass
    if value is not None:
        _log.warning("_safe_int: unexpected non-integer review ID %r; skipping", value)
    return default


@dataclass(frozen=True)
class GitHubConfig:
    owner: str
    repo: str
    pr_number: int
    token: str
    bot_login: str = _BOT_LOGIN_DEFAULT
    base_url: str = "https://api.github.com"
    # Kill switch for canonical-review reuse (issue tracker: PR #716). When
    # False, post_findings always POSTs a fresh review exactly like every
    # release before this feature -- an escape hatch for a consumer pinned
    # to @main who hits a bug in the reuse path without waiting for a
    # version pin or a revert. Set via AI_CANONICAL_REUSE=false.
    canonical_reuse: bool = True
    # Optional elevated token (a PAT or GitHub App token), distinct from
    # `token`, reserved for the two GraphQL mutations GitHub refuses to run
    # under the default Actions token from a comment-triggered workflow:
    # `resolveReviewThread`/`unresolveReviewThread` (issue #734). When unset,
    # `GitHubProvider` falls back to `token` for those calls too, matching
    # pre-#734 single-token behavior. Keeping this separate from `token`
    # means every *other* write (dismissing a superseded review, the
    # auto-approve review, replies, reactions) is attributed to the bot
    # identity that owns `token` instead of whichever identity owns the PAT.
    elevated_token: str | None = None
    # `AI_AUTHOR_VERDICT_ROLE`: `none`, `maintain` or `admin`. With a role set, the PR author may
    # waive findings on their own PR (see `vcs/_waivers.py`). The default honors no waiver.
    author_verdict_role: str = "none"


# GitHub's `GET /pulls/{n}/commits` returns at most this many commits.
_PR_COMMITS_API_CAP = 250

# A waivers marker larger than this is dropped (the waivers then lapse, which is safe).
_MAX_WAIVERS_MARKER_BYTES = 24_000


def _build_http_client(
    *, token: str, base_url: str, retry: RetryPolicy | None
) -> RecordingClient:
    http = httpx.Client(
        base_url=base_url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=30.0,
    )
    return RecordingClient(
        http=http,
        recorder=TapeRecorder.from_env(provider="github"),
        retry_policy=retry or RetryPolicy(),
    )


def build_client(config: GitHubConfig, retry: RetryPolicy | None = None) -> RecordingClient:
    """Build a RecordingClient preconfigured for GitHub API calls."""
    return _build_http_client(token=config.token, base_url=config.base_url, retry=retry)


def build_elevated_client(
    config: GitHubConfig, retry: RetryPolicy | None = None
) -> RecordingClient | None:
    """Build the elevated-token client for `resolve_thread`/`unresolve_thread`.

    Returns `None` when `config.elevated_token` is unset -- callers should
    treat that as "use the regular client for thread resolution too" (see
    `GitHubProvider._thread_client`).
    """
    if not config.elevated_token:
        return None
    return _build_http_client(
        token=config.elevated_token, base_url=config.base_url, retry=retry
    )


@dataclass
class _PriorReviewState:
    """Prior-review state `post_findings` classifies this run's findings against.

    Assembled by `GitHubProvider._load_prior_state`. Every field degrades to
    its "no prior state" value (empty map/list, `None`, `True` for
    `threads_fetch_complete`) on a fetch failure, matching pre-canonical-reuse
    behavior: every finding classifies "new" and a fresh review always POSTs.
    """

    id_map: dict[str, int]
    canonical: CanonicalReview | None
    verdicts: dict[str, str]
    all_threads: list[PriorThread]
    threads_fetch_complete: bool
    known_fingerprints: frozenset[str]
    # Every author waiver on record, honored or not. The review body carries them forward, so a
    # waiver that lost its role or author match comes back when the condition returns. With the
    # setting off nothing is carried, so a rebuilt body drops the waivers for good.
    waivers: dict[str, Waiver] = field(default_factory=dict)


@dataclass
class _ClassificationEffects:
    """Counters and state mutations from applying per-finding side effects.

    Returned by `GitHubProvider._apply_classification_side_effects`.
    """

    inline_updated: int
    replies_posted: int
    suppressed_count: int
    recurred_body_fps: set[str]
    updated_verdicts: dict[str, str]
    all_threads: list[PriorThread]


@dataclass
class GitHubProvider:
    """GitHub REST + GraphQL implementation of VcsProvider."""

    config: GitHubConfig
    client: RecordingClient
    # Elevated-token client for resolve_thread/unresolve_thread only (#734).
    # None means "no separate elevated token configured" -- _thread_client()
    # falls back to `client`, matching pre-#734 behavior.
    elevated_client: RecordingClient | None = None
    _errors: list[str] = field(default_factory=list, init=False, repr=False)
    # Fingerprints of `fixed` waivers that lapsed this run. The orchestrator decides the lapse
    # from the raw and the merged findings, and sets this before `post_findings`, so the review
    # body written there carries a tombstone for exactly those waivers.
    lapsed_waiver_fps: set[str] = field(default_factory=set, init=False, repr=False)
    # Number of the fork spend issue once this run has found or created it (story 17-7).
    _spend_issue: int | None = field(default=None, init=False, repr=False)
    # Thread ids post_findings PATCHed (update/escalate) or successfully
    # reopened (recurred) during its most recent call, in this same process.
    # resolve_stale consults this so it doesn't immediately re-resolve a
    # thread canonical-review reuse just deliberately kept alive -- see
    # issue #718. Reset at the top of every post_findings call, not
    # accumulated across calls.
    # NOTE: unlike GitLab's `_kept_alive_discussion_ids` (gitlab.py), a
    # brand-new GitHub inline comment cannot register itself here directly
    # at creation time -- see `_register_new_review_threads_as_kept_alive`
    # below for why (issue #774).
    _kept_alive_thread_ids: set[str] = field(
        default_factory=set, init=False, repr=False
    )

    # ------------------------------------------------------------------
    # Paths
    # ------------------------------------------------------------------
    def _issue_comments_url(self) -> str:
        c = self.config
        return f"/repos/{c.owner}/{c.repo}/issues/{c.pr_number}/comments"

    def _issue_comment_url(self, comment_id: int) -> str:
        c = self.config
        return f"/repos/{c.owner}/{c.repo}/issues/comments/{comment_id}"

    def _reviews_url(self) -> str:
        c = self.config
        return f"/repos/{c.owner}/{c.repo}/pulls/{c.pr_number}/reviews"

    def _dismiss_url(self, review_id: int) -> str:
        c = self.config
        return f"/repos/{c.owner}/{c.repo}/pulls/{c.pr_number}/reviews/{review_id}/dismissals"

    def _review_url(self, review_id: int) -> str:
        c = self.config
        return f"/repos/{c.owner}/{c.repo}/pulls/{c.pr_number}/reviews/{review_id}"

    def _review_comment_url(self, comment_id: int) -> str:
        c = self.config
        return f"/repos/{c.owner}/{c.repo}/pulls/comments/{comment_id}"

    def _review_comment_reply_url(self, comment_id: int) -> str:
        c = self.config
        return f"/repos/{c.owner}/{c.repo}/pulls/{c.pr_number}/comments/{comment_id}/replies"

    def _pull_request_url(self) -> str:
        c = self.config
        return f"/repos/{c.owner}/{c.repo}/pulls/{c.pr_number}"

    def _check_runs_url(self) -> str:
        c = self.config
        return f"/repos/{c.owner}/{c.repo}/check-runs"

    # ------------------------------------------------------------------
    # Summary comment find helpers
    # ------------------------------------------------------------------
    def _is_bot_authored(self, item: dict[str, Any]) -> bool:
        """True only when the comment author login equals the configured bot login.

        Fails closed: a null or missing user, or a missing login, is rejected.
        This stops a forged watermark or skip marker from another commenter.
        """
        login = (item.get("user") or {}).get("login")
        return isinstance(login, str) and login.casefold() == self.config.bot_login.casefold()

    def _list_summary_comments(self) -> list[dict[str, Any]]:
        """Return all issue comments containing the summary marker prefix."""
        results: list[dict[str, Any]] = []
        rejected = 0
        url: str | None = self._issue_comments_url()
        params: dict[str, Any] | None = {"per_page": 100}
        while url:
            resp = self.client.request("GET", url, params=params)
            if resp.status_code >= 400:
                self._errors.append(
                    f"list_summary_comments: HTTP {resp.status_code}: {resp.text[:200]}"
                )
                return results
            page = resp.json() or []
            for item in page:
                body = item.get("body") or ""
                if SUMMARY_MARKER_PREFIX in body:
                    if self._is_bot_authored(item):
                        results.append(item)
                    else:
                        rejected += 1
            # httpx returns the next link via headers
            next_url = _parse_next_link(resp.headers.get("link", ""))
            url = next_url
            params = None  # params are embedded in the next link URL
        if rejected and not results:
            _log.warning(
                "Ignored %d summary comment(s) not authored by %s. If the bot posts under a "
                "different login, set GITHUB_BOT_USERNAME.",
                rejected,
                self.config.bot_login,
            )
        return results

    # ------------------------------------------------------------------
    # Prior bot reviews — id/state/body reconstruction for ID-map assembly
    # and canonical-review-reuse classification
    # ------------------------------------------------------------------
    def _list_reviews_paginated(
        self, *, strict: bool, states: frozenset[str] | None = None
    ) -> list[dict[str, Any]]:
        """Shared paginated walk over `GET /pulls/{n}/reviews`, filtered to
        reviews authored by our own bot login.

        This is the single walk `list_bot_reviews()` and
        `_list_prior_bot_reviews()` both go through -- collapsing what used
        to be two independently-maintained copies of the same pagination
        loop (issue found during PR #716's comprehensive review: the two
        had drifted into inconsistent error-handling and state-filtering
        contracts, risking `ai_pr_review.vcs._canonical.select_canonical`
        picking a *different* canonical review on the write side
        (`_record_verdict`, fed from `list_bot_reviews()`) than on the read
        side (`post_findings`'s classification, fed from
        `_list_prior_bot_reviews()`) purely because of a pagination-bug
        divergence, not a deliberate difference). The two callers still
        legitimately need different data -- see the `strict`/`states`
        parameters below -- but now express that difference as two
        parameters to one method instead of two hand-written loops that
        could each independently acquire new bugs.

        strict:
            `True` (the `_list_prior_bot_reviews()` / canonical-review-reuse
            read path): on any HTTP error mid-pagination, returns `[]`
            rather than partial results, and logs only via `_log.warning`
            (never `self._errors`) -- this is the #550/#553 guarantee the
            now-removed `_list_prior_bot_review_bodies` always had.
            `post_findings` treats a failed fetch as "nothing to reuse yet"
            (every finding classifies `new`, exactly today's
            pre-canonical-reuse behavior) and must not surface a transient
            listing failure as a hard `FindingsResult` error.

            `False` (every `list_bot_reviews()` caller: `_dismiss_stale_reviews`,
            `ai_pr_review.slash.github_ops`'s F-id classification and
            verdict-recording call sites, and `ai_pr_review.cli`'s `dismiss`
            command): appends to `self._errors` and returns whatever was
            collected so far on an HTTP error (partial results) -- these
            callers have long-standing partial-result tolerance built into
            their own error handling.

        states:
            Optional set of review `state` values to keep (e.g. excluding
            `PENDING`, which `list_bot_reviews()` deliberately does not
            filter -- see that method's docstring for why). `None` (the
            default) keeps every state, matching `list_bot_reviews()`'s
            long-standing contract.
        """
        c = self.config
        reviews: list[dict[str, Any]] = []
        url: str | None = self._reviews_url()
        params: dict[str, Any] | None = {"per_page": 100}
        while url:
            resp = self.client.request("GET", url, params=params)
            if resp.status_code >= 400:
                if strict:
                    _log.warning(
                        "github: could not list reviews: HTTP %d", resp.status_code
                    )
                    return []
                self._errors.append(
                    f"list reviews: HTTP {resp.status_code}: {resp.text[:200]}"
                )
                return reviews
            for review in resp.json() or []:
                login = (review.get("user") or {}).get("login")
                if not isinstance(login, str) or login.casefold() != c.bot_login.casefold():
                    continue
                if states is not None and review.get("state") not in states:
                    continue
                reviews.append(review)
            url = _parse_next_link(resp.headers.get("link", ""))
            params = None
        return reviews

    def _list_prior_bot_reviews(self) -> list[dict[str, Any]]:
        """Return `{"id", "state", "body"}` for every prior bot review, in
        the non-`PENDING` states (see `_CANONICAL_REVIEW_STATES`), via the
        shared `_list_reviews_paginated(strict=True, ...)` walk -- returns
        `[]` rather than partial results on any HTTP error mid-pagination
        (see that method's docstring for why).

        Feeds both the body-finding ID-map assembler in `post_findings`
        (filtering for `ID_MAP_MARKER_PREFIX`/`"**[F"` inline, replacing the
        old dedicated method) and the canonical-review-reuse classification
        path (`ai_pr_review.vcs._canonical.select_canonical`/
        `merge_verdicts`, which need every prior review's id/state/body, not
        just the id-map-bearing subset).
        """
        reviews = self._list_reviews_paginated(
            strict=True, states=_CANONICAL_REVIEW_STATES
        )
        result: list[dict[str, Any]] = []
        for review in reviews:
            rid = review.get("id")
            if not isinstance(rid, int):
                continue
            result.append(
                {"id": rid, "state": review.get("state") or "", "body": review.get("body") or ""}
            )
        return result

    # ------------------------------------------------------------------
    # get_last_reviewed_sha
    # ------------------------------------------------------------------
    def get_last_reviewed_sha(self) -> str | None:
        comments = self._list_summary_comments()
        if not comments:
            return None
        # GitHub returns comments in created order ascending by default, so the
        # last entry is the most recent.
        latest = comments[-1]
        return extract_summary_sha(
            latest.get("body") or "",
            context_hint=f"issue_comment#{latest.get('id')}",
        )

    def get_summary_body(self) -> str | None:
        comments = self._list_summary_comments()
        if not comments:
            return None
        return comments[-1].get("body") or None

    # ------------------------------------------------------------------
    # post_summary — upsert the single summary comment keyed by marker
    # ------------------------------------------------------------------
    def post_summary(self, summary_body: str, head_sha: str) -> SummaryResult:
        if not summary_body.strip():
            return SummaryResult(
                comment_id=None, created=False, updated=False, error="empty summary body"
            )

        marker = build_summary_marker(head_sha)
        truncated = truncate_body(summary_body)
        body = (
            f"{marker}\n{truncated}\n\n---\n"
            "*AI Review Summary — generated by "
            "[ai-pr-review](https://github.com/tag1consulting/ai-pr-review)*"
        )

        return upsert_comment(
            list_existing=self._list_summary_comments,
            item_id=lambda item: int(item["id"]),
            payload={"body": body},
            update_verb="PATCH",
            item_url=self._issue_comment_url,
            create_url=self._issue_comments_url,
            request=self.client.request,
            errors=self._errors,
            update_label="update summary",
            create_label="create summary",
        )

    # ------------------------------------------------------------------
    # _list_skip_comments — find existing skip comments by SKIP_MARKER
    # ------------------------------------------------------------------
    def _list_skip_comments(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        url: str | None = self._issue_comments_url()
        params: dict[str, Any] | None = {"per_page": 100}
        while url:
            resp = self.client.request("GET", url, params=params)
            if resp.status_code >= 400:
                self._errors.append(
                    f"list_skip_comments: HTTP {resp.status_code}: {resp.text[:200]}"
                )
                return results
            page = resp.json() or []
            for item in page:
                body = item.get("body") or ""
                if has_skip_marker(body) and self._is_bot_authored(item):
                    results.append(item)
            next_url = _parse_next_link(resp.headers.get("link", ""))
            url = next_url
            params = None
        return results

    # ------------------------------------------------------------------
    # Fork budget ledger (CAP-2, story 17-6). Every method raises on any failure: a partial
    # list would undercount spend, so unlike the summary helpers nothing goes to self._errors.
    # ------------------------------------------------------------------
    def _pr_author(self) -> str:
        """The login of the pull request author, read once. An empty string means unknown, and
        then nobody is credited for a rescan. ``get_fork_gate_facts`` sets it as a side effect when
        it runs first, so the common path makes no extra request."""
        known = getattr(self, "_pr_author_login", "")
        if known:
            return str(known)
        c = self.config
        try:
            resp = self.client.request("GET", f"/repos/{c.owner}/{c.repo}/pulls/{c.pr_number}")
            user = resp.json().get("user") if resp.status_code < 400 else None
            login = user.get("login") if isinstance(user, dict) else ""
        except (httpx.HTTPError, ValueError, AttributeError):
            login = ""
        self._pr_author_login = login if isinstance(login, str) else ""
        if not self._pr_author_login:
            _log.warning("fork budget: the pull request author is unknown, so no rescan is credited")
        return self._pr_author_login

    def list_budget_comments(self) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
        """Return ``(ledger, maintainer)`` comments of the pull request, as ``(id, body)`` lists.

        ``ledger`` holds bot-authored comments whose body is a valid ledger entry. Any other comment
        is ignored, even one that holds the tag. ``maintainer`` holds non-bot comments whose
        ``author_association`` is OWNER, MEMBER or COLLABORATOR, that are a rescan command, and whose
        author has write access or higher (GHSA-w78g-2cr2-mhpm, F-C: an org member without write
        access cannot resume a paused fork). Raises ``RuntimeError`` on an HTTP error, a bad page
        or a bad comment on any page. A failed permission lookup only drops that comment.
        """
        from ai_pr_review.review.fork_budget import (
            MAINTAINER_ASSOCIATIONS,
            is_entry_body,
            is_rescan_comment,
        )

        writers: dict[str, bool] = {}

        ledger: list[tuple[int, str]] = []
        maintainer: list[tuple[int, str]] = []
        url: str | None = self._issue_comments_url()
        params: dict[str, Any] | None = {"per_page": 100}
        while url:
            resp = self.client.request("GET", url, params=params)
            if resp.status_code >= 400:
                raise RuntimeError(f"list comments: HTTP {resp.status_code}")
            try:
                page = resp.json()
            except ValueError as exc:
                raise RuntimeError("list comments: response is not JSON") from exc
            if not isinstance(page, list):
                raise RuntimeError("list comments: response is not a list")
            for item in page:
                if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                    raise RuntimeError("list comments: a comment has no integer id")
                body = item.get("body")
                body = body if isinstance(body, str) else ""
                if self._is_bot_authored(item):
                    if is_entry_body(body):
                        ledger.append((item["id"], body))
                elif str(item.get("author_association") or "").upper() in MAINTAINER_ASSOCIATIONS:
                    # The pull request author cannot lift their own cap, and with an unknown author
                    # nobody is credited. A rescan from another maintainer is the only way to resume.
                    commenter = (item.get("user") or {}).get("login") if isinstance(item.get("user"), dict) else None
                    pr_author = self._pr_author()
                    if (
                        pr_author
                        and isinstance(commenter, str)
                        and commenter.casefold() != pr_author.casefold()
                        and is_rescan_comment(body)
                    ):
                        key = commenter.casefold()
                        if key not in writers:
                            writers[key] = self.has_write_permission(commenter)
                        if writers[key]:
                            maintainer.append((item["id"], body))
            url = _parse_next_link(resp.headers.get("link", ""))
            params = None
        return ledger, maintainer

    def create_budget_entry(self, body: str) -> int:
        resp = self.client.request("POST", self._issue_comments_url(), json_body={"body": body})
        if resp.status_code >= 400:
            raise RuntimeError(f"create budget entry: HTTP {resp.status_code}")
        try:
            comment_id = resp.json()["id"]
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError("create budget entry: no comment id in the response") from exc
        if not isinstance(comment_id, int):
            raise RuntimeError("create budget entry: the comment id is not an integer")
        return comment_id

    def update_budget_entry(self, comment_id: int, body: str) -> None:
        resp = self.client.request("PATCH", self._issue_comment_url(comment_id), json_body={"body": body})
        if resp.status_code >= 400:
            raise RuntimeError(f"update budget entry: HTTP {resp.status_code}")

    def delete_budget_entry(self, comment_id: int) -> None:
        resp = self.client.request("DELETE", self._issue_comment_url(comment_id))
        if resp.status_code >= 400 and resp.status_code != 404:
            raise RuntimeError(f"delete budget entry: HTTP {resp.status_code}")

    # ------------------------------------------------------------------
    # Fork author cap and daily spend ledger (CAP-2, story 17-7). Same rule as above: every
    # method raises on any failure, because a partial list would undercount.
    # ------------------------------------------------------------------
    _MAX_PAGES = 100

    def _get_pages(
        self, url: str, params: dict[str, Any], label: str, *, truncate: bool = False
    ) -> list[dict[str, Any]]:
        """Every item of a paged list endpoint. Raises ``RuntimeError`` on any HTTP error, bad page,
        non-object item, or more than ``_MAX_PAGES`` pages. With ``truncate``, the page cap is not an
        error: a warning is logged and the items seen so far are returned."""
        items: list[dict[str, Any]] = []
        next_url: str | None = url
        next_params: dict[str, Any] | None = params
        for _ in range(self._MAX_PAGES):
            if not next_url:
                return items
            resp = self.client.request("GET", next_url, params=next_params)
            if resp.status_code >= 400:
                raise RuntimeError(f"{label}: HTTP {resp.status_code}")
            try:
                page = resp.json()
            except ValueError as exc:
                raise RuntimeError(f"{label}: response is not JSON") from exc
            if not isinstance(page, list) or not all(isinstance(i, dict) for i in page):
                raise RuntimeError(f"{label}: response is not a list of objects")
            items.extend(page)
            next_url = _parse_next_link(resp.headers.get("link", ""))
            next_params = None
        if next_url:
            if truncate:
                _log.warning("%s: more than %d pages, using the items seen so far.", label, self._MAX_PAGES)
                return items
            raise RuntimeError(f"{label}: more than {self._MAX_PAGES} pages")
        return items

    def list_open_pulls(self) -> list[tuple[int, str, str]]:
        """Open pull requests as ``(number, author login, head repository full name)``."""
        c = self.config
        pulls = self._get_pages(
            f"/repos/{c.owner}/{c.repo}/pulls", {"state": "open", "per_page": 100}, "list pulls")
        result: list[tuple[int, str, str]] = []
        for item in pulls:
            number = item.get("number")
            if not isinstance(number, int):
                raise RuntimeError("list pulls: a pull request has no integer number")
            login = (item.get("user") or {}).get("login")
            head = (item.get("head") or {}).get("repo")
            repo_name = head.get("full_name") if isinstance(head, dict) else ""
            result.append((number, login if isinstance(login, str) else "",
                           repo_name if isinstance(repo_name, str) else ""))
        return result

    def _is_spend_issue(self, item: dict[str, Any]) -> bool:
        """A look-alike never passes: it must not be a pull request, must be bot-authored and must
        carry the exact title."""
        from ai_pr_review.review.fork_spend import SPEND_ISSUE_TITLE

        return (
            "pull_request" not in item and isinstance(item.get("number"), int)
            and self._is_bot_authored(item) and item.get("title") == SPEND_ISSUE_TITLE)

    _SEARCH_MAX_PAGES = 10  # GitHub search returns at most 1000 results

    def _search_spend_issue(self) -> list[int]:
        """Numbers of spend issue candidates from a bounded GitHub search (never a full listing scan).

        The query is ``repo:o/r is:issue in:title "<title>" author:app/<name>`` for a ``[bot]``
        login and ``author:<login>`` otherwise. Every hit is still checked with ``_is_spend_issue``.
        """
        from ai_pr_review.review.fork_spend import SPEND_ISSUE_TITLE

        c = self.config
        login = c.bot_login
        author = f"app/{login[:-5]}" if login.lower().endswith("[bot]") else login
        query = f'repo:{c.owner}/{c.repo} is:issue in:title "{SPEND_ISSUE_TITLE}" author:{author}'
        found: list[int] = []
        for page in range(1, self._SEARCH_MAX_PAGES + 1):
            resp = self.client.request(
                "GET", "/search/issues", params={"q": query, "per_page": 100, "page": page})
            if resp.status_code >= 400:
                raise RuntimeError(f"search spend issue: HTTP {resp.status_code}")
            try:
                items = resp.json().get("items")
            except (ValueError, AttributeError) as exc:
                raise RuntimeError("search spend issue: bad response") from exc
            if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                raise RuntimeError("search spend issue: bad response")
            found += [int(i["number"]) for i in items if self._is_spend_issue(i)]
            if len(items) < 100:
                break
        return found

    def _find_spend_issue(self) -> int | None:
        """The lowest-numbered bot-created spend issue, open or closed. ``None`` when there is none.

        The ``creator`` listing is bounded by the bot's own issues and runs first. When it finds
        nothing, a bounded search confirms before the caller creates an issue, so a filter that does
        not match a bot login cannot cause one new issue per run. The listing of all issues and pull
        requests is never scanned: a repository can hold more than ``_MAX_PAGES`` pages of them. A
        search that fails raises, and the fork run pauses. Treating it as not found would create a
        second spend issue and split the entries.
        """
        c = self.config
        url = f"/repos/{c.owner}/{c.repo}/issues"
        params = {"state": "all", "per_page": 100, "creator": c.bot_login}
        found = [
            int(i["number"]) for i in self._get_pages(url, params, "list issues", truncate=True)
            if self._is_spend_issue(i)]
        if not found:
            # A search that fails is not "not found". Creating a second issue then would split the
            # spend entries and undercount, so the error propagates and the fork run pauses.
            found = self._search_spend_issue()
        return min(found) if found else None

    def _spend_issue_number(self, *, create: bool) -> int | None:
        if self._spend_issue is not None:
            return self._spend_issue
        number = self._find_spend_issue()
        if number is None and create:
            from ai_pr_review.review.fork_spend import SPEND_ISSUE_TITLE

            c = self.config
            body = ("This issue holds the daily spend entries of automatic fork pull request reviews. "
                    "The bot adds and edits the comments. Do not close, lock or edit this issue.")
            resp = self.client.request(
                "POST", f"/repos/{c.owner}/{c.repo}/issues", json_body={"title": SPEND_ISSUE_TITLE, "body": body})
            if resp.status_code >= 400:
                raise RuntimeError(f"create spend issue: HTTP {resp.status_code}")
            number = self._find_spend_issue()  # two first runs converge on the lowest number
            if number is None:
                raise RuntimeError("create spend issue: the new issue is not in the listing")
        self._spend_issue = number
        return number

    def list_spend_entries(self, since: str) -> list[tuple[int, str]]:
        """Bot-authored comments with the spend tag, updated at or after *since*. A comment from
        anyone else that holds the tag is ignored. No spend issue gives an empty list."""
        from ai_pr_review.review.fork_spend import SPEND_TAG

        number = self._spend_issue_number(create=False)
        if number is None:
            return []
        c = self.config
        comments = self._get_pages(
            f"/repos/{c.owner}/{c.repo}/issues/{number}/comments",
            {"since": since, "per_page": 100}, "list spend entries")
        result: list[tuple[int, str]] = []
        for item in comments:
            if not isinstance(item.get("id"), int):
                raise RuntimeError("list spend entries: a comment has no integer id")
            body = item.get("body")
            if self._is_bot_authored(item) and isinstance(body, str) and SPEND_TAG in body:
                result.append((item["id"], body))
        return result

    def create_spend_entry(self, body: str) -> int:
        number = self._spend_issue_number(create=True)
        c = self.config
        resp = self.client.request(
            "POST", f"/repos/{c.owner}/{c.repo}/issues/{number}/comments", json_body={"body": body})
        if resp.status_code >= 400:
            raise RuntimeError(f"create spend entry: HTTP {resp.status_code}")
        try:
            comment_id = resp.json()["id"]
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError("create spend entry: no comment id in the response") from exc
        if not isinstance(comment_id, int):
            raise RuntimeError("create spend entry: the comment id is not an integer")
        return comment_id

    def update_spend_entry(self, comment_id: int, body: str) -> None:
        resp = self.client.request("PATCH", self._issue_comment_url(comment_id), json_body={"body": body})
        if resp.status_code >= 400:
            raise RuntimeError(f"update spend entry: HTTP {resp.status_code}")

    def delete_spend_entry(self, comment_id: int) -> None:
        resp = self.client.request("DELETE", self._issue_comment_url(comment_id))
        if resp.status_code >= 400 and resp.status_code != 404:
            raise RuntimeError(f"delete spend entry: HTTP {resp.status_code}")

    # ------------------------------------------------------------------
    # post_skip_comment — upsert skip comment (mirrors post_summary)
    # ------------------------------------------------------------------
    def post_skip_comment(
        self, reason: str, *, findings: Sequence[Finding] = ()
    ) -> SummaryResult:
        from ai_pr_review.vcs._body import render_skip_findings_section

        body = f"**AI Review skipped.** {reason.strip() or 'No changes to review.'}"
        body += render_skip_findings_section(findings)
        body = truncate_body(body, limit=GITHUB_MAX_BODY_SIZE)
        body = append_skip_marker(body)
        return upsert_comment(
            list_existing=self._list_skip_comments,
            item_id=lambda item: int(item["id"]),
            payload={"body": body},
            update_verb="PATCH",
            item_url=self._issue_comment_url,
            create_url=self._issue_comments_url,
            request=self.client.request,
            errors=self._errors,
            update_label="update skip comment",
            create_label="skip comment",
        )

    # ------------------------------------------------------------------
    # advance_sha_watermark — patches the existing summary comment's marker
    # ------------------------------------------------------------------
    def advance_sha_watermark(self, new_sha: str) -> bool:
        """Rewrite the sha= field in the existing summary marker. Returns True if
        a summary comment was found and patched successfully.

        Picks the OLDEST marker-bearing comment (`existing[0]`) so this is
        consistent with post_summary, which keeps existing[0] and deletes
        the rest. GitLab and Bitbucket use existing[0] in both code paths;
        this aligns GitHub with that convention.
        """
        return advance_sha_marker(
            list_existing=self._list_summary_comments,
            item_id=lambda item: int(item["id"]),
            extract_body=lambda item: item.get("body") or "",
            make_payload=lambda body: {"body": body},
            update_verb="PATCH",
            item_url=self._issue_comment_url,
            request=self.client.request,
            errors=self._errors,
            new_sha=new_sha,
            context_hint_prefix="issue_comment",
        )

    # ------------------------------------------------------------------
    # post_findings — pull-request review with inline comments + fallbacks
    # ------------------------------------------------------------------
    def _load_prior_state(self, findings: Sequence[Finding]) -> _PriorReviewState:
        """Fetch prior bot reviews/threads and derive id-map/canonical/verdicts.

        Fetched unconditionally -- NOT gated on `if findings:` as the
        ID-map fetch alone used to be -- because canonical-review selection
        matters just as much on a fully clean run (zero findings, event
        APPROVE): that's exactly the "quiet rerun" case this feature exists
        to stop from posting a brand-new APPROVE review every single cycle.
        Fail-soft throughout: any fetch error degrades every field to its
        "no prior state" value, which is exactly today's pre-canonical-reuse
        behavior (every finding classifies "new", a fresh review always
        POSTs) rather than crashing the review run.
        """
        from ai_pr_review.vcs._canonical import (
            merge_verdicts,
            parse_prior_thread,
            select_canonical,
        )
        from ai_pr_review.vcs._finding_ids import assemble_id_map, known_fingerprints

        # Reset, not accumulate: this set describes only the most recent
        # post_findings call, which is what the very next resolve_stale call
        # (orchestrate.py runs them back-to-back) needs to know about.
        self._kept_alive_thread_ids = set()

        try:
            reviews = self._list_prior_bot_reviews()
        except Exception as exc:  # noqa: BLE001
            import os as _os
            # Emit a GitHub Actions ::warning:: annotation only when running
            # inside GitHub Actions to avoid polluting local/test output.
            if _os.environ.get("GITHUB_ACTIONS") == "true":
                print(
                    f"::warning::ai-pr-review: failed to fetch prior reviews; "
                    f"body-finding IDs and cross-run classification may not "
                    f"be stable this cycle: {exc}",
                    flush=True,
                )
            _log.warning(
                "github: failed to fetch prior reviews; body-finding IDs may "
                "not be stable and every finding will classify as new: %s", exc,
            )
            reviews = []
        prior_bodies = [
            r["body"] for r in reviews
            if ID_MAP_MARKER_PREFIX in r["body"] or "**[F" in r["body"]
        ]
        id_map = assemble_id_map(prior_bodies, list(findings))
        prior_known_fps = known_fingerprints(prior_bodies)

        canonical: CanonicalReview | None
        verdicts: dict[str, str]
        all_threads: list[PriorThread]
        threads_fetch_complete: bool
        if self.config.canonical_reuse:
            canonical = select_canonical(reviews)
            verdicts = merge_verdicts(reviews)

            # fetch_review_threads() never raises on an HTTP/GraphQL error --
            # it appends to self._errors and returns whatever it collected so
            # far (possibly []), so completeness has to be checked via
            # self._errors, not a try/except. threads_fetch_complete gates
            # the dismiss-superseded-review step below: an incomplete fetch
            # must never be treated as "zero unresolved threads".
            errors_before_threads = len(self._errors)
            try:
                thread_nodes = self.fetch_review_threads()
            except Exception as exc:  # noqa: BLE001
                _log.warning(
                    "github: failed to fetch review threads for classification; "
                    "every finding will classify as new this cycle: %s", exc,
                )
                thread_nodes = []
                self._errors.append(f"fetch_review_threads: {exc}")
            threads_fetch_complete = len(self._errors) == errors_before_threads
            all_threads = []
            for node in thread_nodes:
                # graphql_bot_login() strips the REST-style "[bot]" suffix:
                # GitHub's GraphQL API reports the bot's login as
                # "github-actions" (no suffix) -- verified live against a
                # real thread -- while self.config.bot_login is the
                # REST-style "github-actions[bot]" constant. Comparing the
                # raw constant here would make is_owned_by_us() reject every
                # real thread, leaving all_threads permanently empty in
                # production (#717); passing bot_login=None instead would
                # fix that but drop the author check as a defense-in-depth
                # signal entirely -- normalizing is strictly better now that
                # the exact format difference is confirmed, not hypothesized.
                parsed = parse_prior_thread(
                    node,
                    bot_login=graphql_bot_login(self.config.bot_login),
                    id_map_bodies=prior_bodies,
                )
                if parsed is not None:
                    all_threads.append(parsed)
        else:
            # Kill switch (AI_CANONICAL_REUSE=false): behave exactly like
            # every release before this feature existed -- no canonical to
            # reuse, no verdicts to suppress/recur against, no threads to
            # match. Every finding classifies "new" below and this run
            # always POSTs a fresh review.
            canonical = None
            verdicts = {}
            all_threads = []
            threads_fetch_complete = True

        return _PriorReviewState(
            id_map=id_map,
            canonical=canonical,
            verdicts=verdicts,
            all_threads=all_threads,
            threads_fetch_complete=threads_fetch_complete,
            known_fingerprints=prior_known_fps,
            waivers=self._carried_waivers(reviews, findings) if canonical is not None else {},
        )

    def _carried_waivers(
        self, reviews: Sequence[Mapping[str, Any]], findings: Sequence[Finding]
    ) -> dict[str, Waiver]:
        """Waivers to write into the rebuilt review body. Fail-soft: none on any error.

        A `fixed` waiver whose finding is posted again this run is dropped here, so the lapse
        lasts. Without this, the next incremental run would honor the old waiver again.
        """
        from ai_pr_review.vcs._finding_ids import fingerprint
        from ai_pr_review.vcs._waivers import merge_waivers

        if self.config.author_verdict_role == "none":
            return {}
        try:
            posted = {fingerprint(f) for f in findings}
            from dataclasses import replace as _replace

            from ai_pr_review.vcs._waivers import REVOKED_COMMAND

            # A lapsed `fixed` waiver becomes a tombstone. Older review bodies still hold the
            # original, and the newest entry wins when the bodies are merged.
            return {
                fp: _replace(w, command=REVOKED_COMMAND)
                if (w.is_fixed_claim and (fp in posted or fp in self.lapsed_waiver_fps))
                else w
                for fp, w in merge_waivers(reviews).items()
            }
        except Exception as exc:  # noqa: BLE001
            _log.warning("github: could not read earlier waivers, none are carried: %s", exc)
            return {}

    def _apply_classification_side_effects(
        self,
        classified: Sequence[Classified],
        *,
        verdicts: dict[str, str],
        all_threads: list[PriorThread],
        head_sha: str,
        enable_suggestions: bool,
    ) -> _ClassificationEffects:
        """Apply side effects for update/escalate/recurred-with-thread findings.

        `suppressed` produces no side effect (never reposted, permanently).
        `recurred`-without-thread (body-level) produces no side effect here
        either -- it's rendered in the body by the caller instead of the
        original comment it no longer has.
        """
        from ai_pr_review.vcs._finding_ids import fingerprint


        inline_updated = 0
        replies_posted = 0
        suppressed_count = 0
        recurred_body_fps: set[str] = set()
        updated_verdicts = dict(verdicts)
        for c in classified:
            if c.kind == "suppressed":
                suppressed_count += 1
                # Observability for the actual harm surface identified in
                # #771's review: neither this branch nor merge_verdicts'
                # passive warning (_canonical.py) can distinguish a
                # legitimate dismissal from a phantom verdict entry of
                # unknown origin (#755) -- classify() has already made that
                # call by the time a finding reaches here, and does so via
                # an exact OR fuzzy dismissed/fixed match, so a corrupted
                # entry could suppress a different, nearby finding than the
                # one it was originally attached to. This INFO log is not a
                # guard -- it changes nothing -- it exists so "why did this
                # finding disappear" has a fingerprint to grep for. Kept at
                # INFO, not WARNING, because a legitimately-dismissed
                # finding is suppressed again on every subsequent run for as
                # long as it keeps recurring in the diff, so this fires on
                # routine operation constantly; INFO is where high-volume,
                # investigate-on-demand signal belongs, not an alerting
                # channel.
                _log.info(
                    "github: finding fp=%r suppressed by verdict marker "
                    "(file=%s line=%s)",
                    fingerprint(c.finding), c.finding.file, c.finding.line,
                )
            elif c.kind == "new":
                # Invariant: classify() only returns "new" after checking
                # verdicts.get(fp) is neither "dismissed" nor "fixed" (see
                # _canonical.classify -- an exact or fuzzy "dismissed" match
                # returns "suppressed", and an exact "fixed" match returns
                # "recurred", both before falling through to "new"). So a
                # "new"-classified finding provably had no "dismissed"/"fixed"
                # entry in `verdicts` at classification time (issue #755: a
                # "dismissed" entry was observed in a *freshly posted* review
                # for findings that had never been dismissed by a human --
                # root cause not found via static tracing or expired CI
                # logs). Rather than trust that invariant silently, enforce
                # it here: strip any contradictory carried-forward entry so a
                # never-dismissed finding can never render as "dismissed" in
                # the marker THIS run writes, and log loudly so a recurrence
                # has an actual stack/context to debug from. This is now the
                # SOLE guard against the #755 symptom (issue #771 / ADR 0003
                # removed the read-time counterpart in `_canonical
                # .merge_verdicts`, which could not distinguish a genuinely
                # corrupted body from a review a human had since legitimately
                # patched a verdict onto -- both produce the identical
                # shape). This guard has no such ambiguity: it only ever
                # inspects output THIS run is about to construct, before it
                # is posted, so there is nothing for a later human patch to
                # be confused with.
                fp = fingerprint(c.finding)
                stale_verdict = updated_verdicts.get(fp)
                if stale_verdict in ("dismissed", "fixed"):
                    _log.error(
                        "github: invariant violation (issue #755) -- finding "
                        "classified 'new' but verdicts carried a stale %r "
                        "entry for fingerprint %r; stripping it before "
                        "writing the verdicts marker. file=%s line=%s",
                        stale_verdict, fp, c.finding.file, c.finding.line,
                    )
                    del updated_verdicts[fp]
            elif c.kind == "recurred":
                updated_verdicts[fingerprint(c.finding)] = "recurred"
                if c.thread is not None:
                    reopened = self._notify_recurrence(c.thread, head_sha)
                    replies_posted += 1
                    if reopened:
                        # Keep all_threads in sync with the reopen this just
                        # performed on GitHub: the dismiss-superseded-review
                        # gate below (_has_unresolved_owned_threads) reads
                        # this same list, and without this update it would
                        # see the stale is_resolved=True snapshot fetched
                        # before this side effect ran -- letting a review
                        # with a thread this run just reopened be dismissed
                        # as if it had no unresolved threads at all.
                        reopened_thread = c.thread
                        all_threads = [
                            dataclasses.replace(t, is_resolved=False)
                            if t.thread_id == reopened_thread.thread_id
                            else t
                            for t in all_threads
                        ]
                        # Only now (post-reopen) does this thread show up as
                        # unresolved to resolve_stale's own GraphQL fetch --
                        # record it so that fetch doesn't immediately
                        # re-resolve the thread this run just reopened (#718).
                        self._kept_alive_thread_ids.add(reopened_thread.thread_id)
                else:
                    recurred_body_fps.add(fingerprint(c.finding))
            elif c.kind in ("update", "escalate") and c.thread is not None:
                # This thread corresponds to a still-active finding whether
                # or not the cosmetic PATCH below succeeds -- resolve_stale
                # must never resolve it out from under an open finding (#718).
                self._kept_alive_thread_ids.add(c.thread.thread_id)
                patched = self._apply_thread_update(
                    c, enable_suggestions=enable_suggestions
                )
                if patched:
                    inline_updated += 1
                    # Only claim an escalation happened if the underlying
                    # PATCH actually landed -- otherwise the reply would
                    # assert "severity escalated" for a comment that still
                    # shows the old severity.
                    if c.kind == "escalate":
                        self._notify_escalation(c.thread, c.finding, head_sha)
                        replies_posted += 1

        return _ClassificationEffects(
            inline_updated=inline_updated,
            replies_posted=replies_posted,
            suppressed_count=suppressed_count,
            recurred_body_fps=recurred_body_fps,
            updated_verdicts=updated_verdicts,
            all_threads=all_threads,
        )

    def _render_body_bullets(
        self,
        findings_list: Sequence[Finding],
        *,
        eligible_new: set[tuple[str, int]],
        recurred_body_fps: set[str],
        head_sha: str,
        id_map: dict[str, int],
        reincarnated_fps: AbstractSet[str] = frozenset(),
        regressed_from: Mapping[str, PriorThread] | None = None,
    ) -> list[str]:
        """Render one column (in-diff or out-of-diff) of body-level findings.

        `reincarnated_fps` (issue #779): fingerprints `find_resolved_match()`
        matched against a thread a human resolved without ever recording a
        verdict. A short annotation, same style as `*(recurred)*`/`*(line not
        in diff)*` below, rather than the fuller `_REINCARNATION_NOTE` prose
        used for an inline comment -- a body bullet is already terse by
        convention. Deliberately worded without "reopened"/"recurred": unlike
        the `*(recurred)*` case just above (a `fixed` verdict whose finding
        came back, which really does reopen the original thread via
        `_notify_recurrence`), nothing is reopened here -- the old thread
        stays resolved and this is a brand-new bullet. A finding that stays
        body-level forever (out-of-diff, or past `max_inline`) re-earns this
        annotation on every run for as long as the resolved thread keeps
        exact-fingerprint-matching it and no verdict is recorded -- an
        intentional, if repetitive, nudge rather than a one-time notice.
        """
        from ai_pr_review.vcs._body import format_body_finding
        from ai_pr_review.vcs._finding_ids import fingerprint

        bullets: list[str] = []
        for f in findings_list:
            loc_note = ""
            if f.file and f.line is not None and (f.file, f.line) not in eligible_new:
                loc_note = " *(line not in diff)*"
            if fingerprint(f) in recurred_body_fps:
                loc_note += " *(recurred)*"
            if fingerprint(f) in reincarnated_fps:
                loc_note += (
                    " *(resolved earlier with no verdict recorded — reply "
                    "`/ai-pr-review false-positive`, `wont-fix`, or `dismiss` "
                    "to suppress for good)*"
                )
            if regressed_from is not None and fingerprint(f) in regressed_from:
                old_id = regressed_from[fingerprint(f)].finding_id
                which = f" [F{old_id}]" if old_id is not None else ""
                loc_note += f" *(a similar finding{which} here was resolved earlier and is back)*"
            if f.file:
                url = _blob_link(
                    owner=self.config.owner, repo=self.config.repo,
                    head_sha=head_sha, file=f.file, line=f.line,
                )
                loc_note += f" [↗]({url})"
            bullets.append(format_body_finding(
                f,
                location_note=loc_note,
                finding_id=id_map.get(fingerprint(f)),
            ))
        return bullets

    def _render_carried_forward_section(self, threads: Sequence[PriorThread]) -> str:
        """Render one bullet per still-open bot-owned thread this run's
        classification pass didn't touch (#766).

        `_carried_forward_finding` synthesizes a stub `Finding` for each of
        these threads so the headline count/risk describe the PR's true
        current state, but that stub is deliberately never rendered --
        without this, the count has nothing behind it. Sorted worst-severity
        first so a Critical/High thread isn't lost under a pile of older Low
        ones. `severity`/`finding_id` are `None` on a legacy thread with no
        metadata marker; default the icon/label to Low (matching
        `_carried_forward_finding`'s own fallback) and omit the `[F<n>]`
        token rather than inventing one.
        """
        if not threads:
            return ""
        from ai_pr_review.vcs._body import sanitize_bullet_text, severity_icon

        order = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}
        ranked = sorted(threads, key=lambda t: order.get(t.severity or "Low", 4))
        c = self.config
        bullets: list[str] = []
        for t in ranked:
            sev = t.severity or "Low"
            parts = [severity_icon(sev), f"**[{sev}]**"]
            if t.finding_id is not None:
                parts.append(f"**[F{t.finding_id}]**")
            # `t.path` is a real filename from the PR diff, so a PR author
            # controls it, and both backticks and newlines are valid on most
            # filesystems. sanitize_display_text() only defangs
            # structure-breaking HTML, not Markdown -- a raw backtick would
            # terminate the code span early and let the rest of the path
            # render as live Markdown (arbitrary link text/URL) under the
            # bot's own trusted identity. Neutralize both before the path
            # ever reaches the code span. Uses sanitize_bullet_text (issue
            # #914) rather than a bare \r/\n strip, since str.splitlines()
            # recognizes several other line-break codepoints a forged path
            # could use to inject a standalone line.
            safe_path = t.path.replace("`", "'")
            location = sanitize_bullet_text(safe_path)
            if t.line is not None:
                location = f"{location}:{t.line}"
            link = _discussion_link(
                owner=c.owner, repo=c.repo, pr_number=c.pr_number,
                comment_id=t.comment_id,
            )
            bullets.append(f"- {' '.join(parts)} `{location}` — [open thread]({link})")
        return "\n".join(bullets)

    def post_findings(
        self,
        findings: Sequence[Finding],
        diff: DiffContext,
        *,
        event: PostEvent,
        failed_agents: Sequence[str] = (),
        usage_block: str = "",
        usage_warning: str = "",
        agent_prompt: str = "",
        max_inline: int = 25,
        enable_suggestions: bool = True,
        summary_comment_id: int | None = None,  # Bitbucket-only (#930); unused here
    ) -> FindingsResult:
        from ai_pr_review.diff.linemap import parse_diff_sets
        from ai_pr_review.vcs._body import join_findings
        from ai_pr_review.vcs._canonical import (
            classify,
            decide_action,
            dedupe_thread_claims,
            find_regressed_match,
            find_resolved_match,
        )
        from ai_pr_review.vcs._finding_ids import fingerprint

        _added, _new_file = parse_diff_sets(diff.diff_text)
        eligible_new = {(lr.file, lr.line) for lr in _added}
        eligible_ctx = {(lr.file, lr.line) for lr in _new_file}

        prior_state = self._load_prior_state(findings)
        id_map = prior_state.id_map
        canonical = prior_state.canonical
        verdicts = prior_state.verdicts
        all_threads = prior_state.all_threads
        threads_fetch_complete = prior_state.threads_fetch_complete
        prior_known_fps = prior_state.known_fingerprints

        classified = dedupe_thread_claims(
            [classify(f, verdicts=verdicts, all_threads=all_threads) for f in findings]
        )

        # Issue #779: a "new"-classified finding may actually be reappearing
        # at the exact spot a human resolved a bot-owned thread through the
        # native GitHub UI, without ever running a verdict command. classify()
        # already filters resolved threads out of open-thread matching before
        # even looking at verdicts (that's what makes a resolve-without-verdict
        # different from a dismiss/false-positive/wont-fix), so by design it
        # cannot tell that case apart from a genuinely brand-new finding.
        # find_resolved_match() runs only against this run's own "new" results,
        # using the pre-side-effects thread snapshot (a thread this run itself
        # resolves happens in _apply_classification_side_effects below and is
        # irrelevant here -- only a thread that was *already* resolved before
        # this run started can mean "posting this would look like an
        # unexplained duplicate"). Recorded as a set of fingerprints, not
        # threaded through Classified, so classify()'s decision table and
        # GitLab's identical call (verdicts={}) stay entirely unaware of it.
        # find_resolved_match() itself only matches a thread confirmed
        # resolved by someone other than this bot -- resolve_stale()'s own
        # routine housekeeping produces the identical resolved+no-verdict
        # shape on every run for an unrelated reason, and must not be
        # reported here as if a human had made a decision.
        reincarnated_fps = {
            fingerprint(c.finding)
            for c in classified
            if c.kind == "new"
            and find_resolved_match(fingerprint(c.finding), all_threads) is not None
        }
        # #1089: a "new" finding near a thread this bot itself resolved may be a
        # defect that came back. find_resolved_match() above skips
        # those on purpose (the bot's housekeeping is not a human decision), so
        # this is a separate, hedged hint. Nothing is reopened or suppressed.
        regressed_from: dict[str, PriorThread] = {}
        for c in classified:
            fp = fingerprint(c.finding)
            if c.kind != "new" or fp in reincarnated_fps:
                continue
            old = find_regressed_match(c.finding, all_threads, verdicts)
            if old is not None:
                regressed_from[fp] = old
                _log.info(
                    "github: finding fp=%r resembles thread %s that this bot "
                    "resolved earlier (issue #1089); annotating (file=%s line=%s)",
                    fp, old.thread_id, c.finding.file, c.finding.line,
                )

        for fp in reincarnated_fps:
            match = next(c for c in classified if fingerprint(c.finding) == fp)
            _log.info(
                "github: finding fp=%r reappearing at a thread resolved without "
                "a verdict (issue #779); annotating repost (file=%s line=%s)",
                fp, match.finding.file, match.finding.line,
            )

        # #720 fix, part 2: a fuzzy "update"/"escalate" match keeps the
        # matched thread's visible **[F<n>]** token (thread.finding_id is
        # passed to _apply_thread_update below, never reassigned), but
        # id_map above was assembled before classification ran and has no
        # idea a thread claimed this finding -- it already minted a brand
        # new id for the finding's (possibly just-changed) fingerprint,
        # which is never rendered anywhere a human sees it. Re-point that
        # fingerprint at the thread's existing id instead, so this run's
        # id-map marker (and any future github_orchestration.py reverse F-id
        # lookup that reads it) agrees with what the comment actually shows.
        for c in classified:
            if (
                c.kind in ("update", "escalate")
                and c.thread is not None
                and c.thread.finding_id is not None
            ):
                id_map[fingerprint(c.finding)] = c.thread.finding_id

        effects = self._apply_classification_side_effects(
            classified,
            verdicts=verdicts,
            all_threads=all_threads,
            head_sha=diff.head_sha,
            enable_suggestions=enable_suggestions,
        )
        inline_updated = effects.inline_updated
        replies_posted = effects.replies_posted
        suppressed_count = effects.suppressed_count
        recurred_body_fps = effects.recurred_body_fps
        updated_verdicts = effects.updated_verdicts
        all_threads = effects.all_threads

        # Only genuinely-new findings, plus body-level recurrences (which have
        # no existing comment to reply on), go through the normal render
        # pipeline below. Everything else either already has its own
        # up-to-date comment (update/escalate/recurred-with-thread) or is
        # permanently suppressed.
        render_findings = [
            c.finding
            for c in classified
            if c.kind == "new" or (c.kind == "recurred" and c.thread is None)
        ]

        # partition_findings/_build_inline_comment_payload run before
        # decide_action (not after, as in the original draft) so
        # any_new_inline_eligible reflects which findings actually landed an
        # inline comment, not just which were eligible in principle. Raw
        # eligibility (is_inline_eligible) also counts a finding that
        # `max_inline` bumped to the body, or whose payload build failed, as
        # if it got an inline slot -- which would force a fresh POST for a
        # PR simply over the inline cap even when nothing about it actually
        # changed (issue #719).
        inline_candidates, body_findings = partition_findings(
            render_findings, eligible_new=eligible_new, max_inline=max_inline
        )
        inline_comments: list[dict[str, Any]] = []
        actually_inline_fps: set[str] = set()
        for f in inline_candidates:
            payload = _build_inline_comment_payload(
                f,
                eligible_new=eligible_new,
                eligible_context=eligible_ctx,
                enable_suggestions=enable_suggestions,
                finding_id=id_map.get(fingerprint(f)),
                reincarnated=fingerprint(f) in reincarnated_fps,
                regressed_note=(
                    _regression_note(regressed_from[fingerprint(f)].finding_id)
                    if fingerprint(f) in regressed_from
                    else ""
                ),
            )
            if payload is not None:
                inline_comments.append(payload)
                actually_inline_fps.add(fingerprint(f))
            else:
                body_findings.append(f)

        any_new_inline_eligible = any(
            c.kind == "new" and fingerprint(c.finding) in actually_inline_fps
            for c in classified
        )
        action = decide_action(
            canonical,
            event=event,
            classified=classified,
            any_new_inline_eligible=any_new_inline_eligible,
            known_fingerprints=prior_known_fps,
        )
        _log.info(
            "github: canonical-review decision=%s (canonical=%s, canonical_state=%s, "
            "event=%s, new=%d, any_new_inline_eligible=%s, "
            "new_high_or_critical=%s)",
            action,
            canonical.review_id if canonical is not None else None,
            canonical.state if canonical is not None else None,
            event,
            sum(1 for c in classified if c.kind == "new"),
            any_new_inline_eligible,
            any(
                c.kind == "new" and c.finding.severity in ("Critical", "High")
                for c in classified
            ),
        )

        # Judge-verdict instrumentation (#841) for body-level findings: a
        # body bullet has no per-comment marker of its own (unlike an inline
        # finding), so this is the only recovery mechanism for a body
        # finding's judge state at dismiss time. Only findings that actually
        # went through the judge pass are included — see
        # `build_judge_map_marker`'s docstring.

        judge_map: dict[str, dict[str, object]] = {}
        for f in body_findings:
            if f.judge_verdict is None:
                continue
            entry: dict[str, object] = {"jv": f.judge_verdict}
            if f.corroborated:
                entry["corr"] = True
            if f.confidence is not None:
                entry["conf"] = f.confidence
            judge_map[fingerprint(f)] = entry

        in_diff_body, ood_body = split_body_findings(body_findings)
        body_bullets = self._render_body_bullets(
            in_diff_body,
            eligible_new=eligible_new,
            recurred_body_fps=recurred_body_fps,
            head_sha=diff.head_sha,
            id_map=id_map,
            reincarnated_fps=reincarnated_fps,
            regressed_from=regressed_from,
        )
        ood_bullets = self._render_body_bullets(
            ood_body,
            eligible_new=eligible_new,
            recurred_body_fps=recurred_body_fps,
            head_sha=diff.head_sha,
            id_map=id_map,
            reincarnated_fps=reincarnated_fps,
            regressed_from=regressed_from,
        )

        # The headline must describe the PR's current state, not just this
        # run's diff: fold in every still-active classified finding
        # (update/escalate/recurred-with-thread keep their own comment, just
        # not re-rendered in the body list above) plus any open owned thread
        # this run didn't touch at all.
        touched_thread_ids = {
            c.thread.thread_id for c in classified if c.thread is not None
        }
        # (#766) Named separately from the headline_findings.extend() below
        # (rather than inlined into it, as before) because it now also feeds
        # headline_inline_count, _render_carried_forward_section, and the
        # approve-suppression check just below -- all three need the actual
        # PriorThread objects, not the throwaway stub Finding each one maps to.
        carried_forward = [
            t for t in all_threads
            if not t.is_resolved and t.thread_id not in touched_thread_ids
        ]

        headline_findings = list(render_findings)
        headline_findings.extend(
            c.finding for c in classified if c.kind in ("update", "escalate")
        )
        headline_findings.extend(
            c.finding for c in classified
            if c.kind == "recurred" and c.thread is not None
        )
        headline_findings.extend(_carried_forward_finding(t) for t in carried_forward)
        # A carried-forward thread *is* a live inline comment on the PR --
        # omitting it here (pre-#766) made "(0 inline)" false whenever it was
        # the only thing behind a nonzero count. Issue #767: a `recurred`
        # finding with `c.thread is not None` (a `fixed`-verdicted finding
        # that came back, on its original still-existing inline comment) is
        # the same shape -- it's in `headline_findings` above, and it *is* a
        # live inline comment (this run posts a fresh reply on it via
        # `_notify_recurrence`), so omitting it here left the exact same
        # "count > 0, inline == 0" contradiction #766 fixed for carried-
        # forward threads, just via a different classification path #766
        # didn't touch. A body-level `recurred` (`c.thread is None`, nothing
        # to reopen) is unaffected -- it already renders in
        # `body_findings_text` via `render_findings`, so it correctly counts
        # as a body finding, not an inline one.
        headline_inline_count = (
            len(inline_comments)
            + sum(1 for c in classified if c.kind in ("update", "escalate"))
            + sum(1 for c in classified if c.kind == "recurred" and c.thread is not None)
            + len(carried_forward)
        )

        # (#766) A still-open Critical/High thread from an earlier run must
        # not be silently approved over: on GitHub a newer APPROVE from the
        # same reviewer supersedes an older CHANGES_REQUESTED review, so
        # posting an APPROVE here -- even though *this run* found nothing
        # new -- would unblock a PR that should stay blocked.
        # `classify_review_outcome` (review/outcome.py) can't see this on its
        # own: it only knows this run's own findings, never prior threads.
        #
        # `action == "put"` only ever PATCHes an existing review's body --
        # GitHub's PUT /reviews/{id} cannot change a review's already
        # submitted state -- so reusing the canonical review here would leave
        # its "Approved" badge in place while the body underneath switches to
        # findings language, a worse, self-contradicting state than either
        # alone. Forcing `action = "post"` can't retract a stale approval an
        # earlier (pre-fix) run already recorded, but it does put a real,
        # separately visible COMMENT review in the PR timeline naming what's
        # still open, matching the language `_render_review_body` renders
        # for `render_event`.
        #
        # `not threads_fetch_complete` (an incomplete GraphQL fetch, e.g. a
        # transient HTTP error -- never true just because `canonical_reuse`
        # is off, which sets it True with an intentionally empty
        # `all_threads`) also forces the downgrade, but *only* when
        # `canonical is not None` -- i.e. only when we already know this bot
        # has an existing active review on this PR, so an incomplete fetch
        # could genuinely be hiding one of its still-open threads. Without
        # that qualifier, a transient GraphQL blip on this PR's very *first*
        # review (nothing to carry forward, ever) would needlessly downgrade
        # every clean APPROVE to COMMENT -- a regression against this
        # method's existing fail-soft design (`_load_prior_state`'s own
        # docstring: any fetch error degrades to "no prior state", never to
        # blocking the post itself) and the far more common case in
        # practice. This still isn't airtight (a canonical-less PR whose
        # only prior reviews are all `DISMISSED` could theoretically still
        # carry an unresolved thread), but it targets the realistic #766
        # scenario -- a rerun against an existing active review -- without
        # trading a rare compound failure for a common one.
        carried_forward_blocks_approval = event == "APPROVE" and (
            (not threads_fetch_complete and canonical is not None)
            or any((t.severity or "Low") in ("Critical", "High") for t in carried_forward)
        )
        render_event: PostEvent
        if carried_forward_blocks_approval:
            action = "post"
            render_event = "COMMENT"
            # The decision=%s logged just above (before this override can
            # run) would otherwise claim "put" on a run that's actually
            # about to POST a fresh COMMENT review -- log the override
            # explicitly rather than leaving that log line stale.
            _log.info(
                "github: carried-forward Critical/High thread (or incomplete "
                "thread fetch) forces action=post, render_event=COMMENT "
                "(intended event was %s)",
                event,
            )
        else:
            render_event = event

        carried_forward_text = self._render_carried_forward_section(carried_forward)

        # #1049: what the headline counts, per fingerprint, so a later
        # dismissal can recompute it exactly. Skipped (None) whenever a
        # counted finding has no usable fingerprint or two share one, so the
        # map can never undercount.
        headline_map = _build_headline_map(
            classified=classified,
            render_findings=render_findings,
            actually_inline_fps=actually_inline_fps,
            carried_forward=carried_forward,
            expected_count=sum(1 for f in headline_findings if not f.out_of_diff),
            expected_inline=headline_inline_count,
        )

        body = _render_review_body(
            event=render_event,
            findings=headline_findings,
            inline_count=headline_inline_count,
            body_findings_text=join_findings(body_bullets),
            out_of_diff_findings_text=join_findings(ood_bullets),
            carried_forward_text=carried_forward_text,
            carried_forward_count=len(carried_forward),
            failed_agents=failed_agents,
            usage_block=usage_block,
            usage_warning=usage_warning,
            agent_prompt=agent_prompt,
        )
        body = self._finalize_body_with_markers(
            body,
            id_map=id_map,
            verdicts=updated_verdicts,
            judge_map=judge_map,
            headline_map=headline_map,
            waivers=prior_state.waivers,
        )

        if action == "put" and canonical is not None:
            put_ok, _put_status, put_snippet, put_skipped = self._try_put_canonical(
                canonical, body, diff
            )
            if put_ok:
                return FindingsResult(
                    review_id=canonical.review_id,
                    inline_posted=0,
                    body_findings=len(body_bullets),
                    event=render_event,
                    inline_updated=inline_updated,
                    suppressed=suppressed_count,
                    replies_posted=replies_posted,
                    reused_review=True,
                    skipped=put_skipped,
                )
            _log.warning(
                "github: could not reuse canonical review %d (%s); "
                "falling back to posting a fresh review",
                canonical.review_id, put_snippet,
            )

        # action == "post", or the PUT attempt above was abandoned.
        result = self._post_new_review(
            body=body,
            inline_comments=inline_comments,
            event=render_event,
            diff=diff,
            body_bullets_count=len(body_bullets),
        )

        # Dismiss the superseded canonical review only *after* confirming the
        # replacement actually landed as a real REQUEST_CHANGES review --
        # not before. Dismissing first (the original ordering here) mirrors
        # the exact hazard `_dismiss_stale_reviews` is already careful to
        # avoid: if `_post_new_review`'s own fallback chain degrades to a
        # COMMENT review or a plain issue comment, dismissing the old CR
        # beforehand would leave the PR with no blocking review at all,
        # silently unblocking something that should still be blocked.
        # `threads_fetch_complete` additionally guards against the fail-open
        # case where `fetch_review_threads()` degraded to a partial/empty
        # list on an HTTP or GraphQL error: an incomplete fetch must never
        # be treated as "zero unresolved threads".
        if (
            canonical is not None
            and canonical.state == "CHANGES_REQUESTED"
            and event == "REQUEST_CHANGES"
            and result.event == "REQUEST_CHANGES"
            and not result.degraded_to_comment
            and not result.error
            and threads_fetch_complete
            and not self._has_unresolved_owned_threads(canonical.review_id, all_threads)
        ):
            ok, status, snippet = self.dismiss_review(
                canonical.review_id, "Superseded by a subsequent review run."
            )
            if not ok:
                _log.warning(
                    "github: failed to dismiss superseded review %d: HTTP %d",
                    canonical.review_id, status,
                )
                self._errors.append(
                    f"dismiss superseded review {canonical.review_id}: "
                    f"HTTP {status}: {snippet}"
                )

        return FindingsResult(
            review_id=result.review_id,
            inline_posted=result.inline_posted,
            body_findings=result.body_findings,
            event=result.event,
            # `result.degraded_to_comment` is True only when `_post_new_review`
            # itself had to fall back after an HTTP failure; OR in our own
            # policy-driven downgrade (#766) so reporting.py's existing
            # "intended review event was APPROVE but it was posted as COMMENT"
            # warning covers this cause too, even though _post_new_review saw
            # a normal 200 for the COMMENT it was asked to post.
            degraded_to_comment=result.degraded_to_comment or carried_forward_blocks_approval,
            error=result.error,
            inline_updated=inline_updated,
            suppressed=suppressed_count,
            replies_posted=replies_posted,
            reused_review=False,
        )

    def _register_new_review_threads_as_kept_alive(self, review_id: int | None) -> None:
        """After successfully posting a review that created brand-new inline
        comments, register those comments' GraphQL review-thread ids into
        `_kept_alive_thread_ids` so `resolve_stale` (run immediately after
        `post_findings` by `orchestrate.py`, in this same process) doesn't
        resolve a thread this same run just created before a human ever
        sees it as open (issue #774).

        GitLab's equivalent (`gitlab.py:571`) can register immediately: its
        one-discussion-per-POST API returns the new discussion's id directly
        in the response it already has in hand. GitHub's review-creation API
        does not: `POST .../pulls/{n}/reviews` returns a Pull Request Review
        object with no per-comment id array (confirmed against the live API
        during the `ai-pr-review-e2e` workflow's own verify step, which has
        to fall back to a separate `GET .../reviews/{id}/comments` call for
        the same reason), and even that REST comment id is not the GraphQL
        `PullRequestReviewThread` node id `resolve_stale` actually keys its
        skip-check on -- a review thread only exists as a GraphQL-level
        grouping. So this re-fetches threads via the same GraphQL query
        `resolve_stale` itself uses (`fetch_review_threads`), and keeps only
        the ones whose comments were authored by the review this call just
        created (matched via `pullRequestReview.databaseId`). One extra
        GraphQL round trip, paid only when a review that created new inline
        comments was actually posted.
        """
        if review_id is None:
            return
        for thread in self.fetch_review_threads():
            comments = (thread.get("comments") or {}).get("nodes") or []
            for c in comments:
                pr_review = c.get("pullRequestReview") or {}
                if pr_review.get("databaseId") == review_id:
                    thread_id = thread.get("id")
                    if isinstance(thread_id, str):
                        self._kept_alive_thread_ids.add(thread_id)
                    break

    def _post_new_review(
        self,
        *,
        body: str,
        inline_comments: list[dict[str, Any]],
        event: PostEvent,
        diff: DiffContext,
        body_bullets_count: int,
    ) -> FindingsResult:
        """POST a brand-new review: GitHub's APPROVE+inline-comments
        workaround, then the three-tier degrade path (COMMENT retry, then a
        plain issue comment). Extracted verbatim from the pre-canonical-reuse
        `post_findings` so this always-available fallback keeps its
        existing, well-tested behavior unchanged; `post_findings` calls this
        only when `decide_action()` actually warrants a fresh review object,
        or when reusing the canonical review failed/was abandoned.
        """
        original_inline_comments: list[dict[str, Any]] = []
        # GitHub disallows inline comments on an APPROVE review. When approving
        # with inline findings, post them as COMMENT first then APPROVE body-only.
        if event == "APPROVE" and inline_comments:
            pre_payload = {
                "body": body,
                "event": "COMMENT",
                "commit_id": diff.head_sha,
                "comments": inline_comments,
            }
            resp_pre = self.client.request(
                "POST", self._reviews_url(), json_body=pre_payload
            )
            if resp_pre.status_code >= 400:
                self._errors.append(
                    f"pre-APPROVE COMMENT: HTTP {resp_pre.status_code}: "
                    f"{resp_pre.text[:200]}"
                )
                inline_posted_count = 0
            else:
                inline_posted_count = len(inline_comments)
                pre_data = resp_pre.json() or {}
                self._register_new_review_threads_as_kept_alive(
                    int(pre_data.get("id", 0)) or None
                )
            # Keep a copy for the fallback path — fallback needs the original
            # inline findings even after inline_comments is cleared below.
            original_inline_comments = inline_comments
            inline_comments = []
        else:
            inline_posted_count = 0

        review_payload: dict[str, Any] = {
            "body": body,
            "event": event,
            "commit_id": diff.head_sha,
            "comments": inline_comments,
        }

        resp = self.client.request("POST", self._reviews_url(), json_body=review_payload)
        if resp.status_code < 400:
            data = resp.json() or {}
            new_review_id = int(data.get("id", 0)) or None
            if inline_comments:
                self._register_new_review_threads_as_kept_alive(new_review_id)
            return FindingsResult(
                review_id=new_review_id,
                inline_posted=inline_posted_count + len(inline_comments),
                body_findings=body_bullets_count,
                event=event,
                degraded_to_comment=False,
            )

        # Fallback 1: retry as COMMENT (GITHUB_TOKEN may not be able to block/approve)
        degrade_detail = f"HTTP {resp.status_code}: {resp.text[:200]}"
        self._errors.append(f"post review ({event}): {degrade_detail}")
        if event in ("APPROVE", "REQUEST_CHANGES"):
            import os as _os
            _log.warning(
                "github: post review as %s failed (%s); retrying as COMMENT — "
                "the PR will NOT actually be %s",
                event, degrade_detail,
                "approved" if event == "APPROVE" else "marked as changes requested",
            )
            if _os.environ.get("GITHUB_ACTIONS") == "true":
                print(
                    f"::warning::ai-pr-review: could not post review as {event} "
                    f"({degrade_detail}); falling back to a plain COMMENT review. "
                    "This PR has NOT been approved by ai-pr-review.",
                    flush=True,
                )
            if event == "APPROVE":
                # The body was rendered for an APPROVE outcome and claims the
                # PR was approved. Since GitHub is about to receive this as a
                # COMMENT instead, that claim would be false — prepend a
                # visible correction so nobody mistakes the comment for a
                # real approval. The raw HTTP detail stays in the log/annotation
                # above rather than the public body: it's upstream response
                # text of unknown shape, and embedding it here risks breaking
                # the blockquote (embedded newline) or widening its audience
                # from log readers to anyone with PR read access.
                note = (
                    "> **Note:** GitHub rejected posting this review as an "
                    "approval; posting the findings below as a comment "
                    "instead. **This PR has NOT been approved by "
                    "ai-pr-review.** See the workflow run log for details.\n\n"
                )
                # body may already sit near GITHUB_MAX_BODY_SIZE (truncated
                # earlier in this method for the original event) — reserve
                # room for the note so the COMMENT retry can't itself fail
                # for being too long.
                note_bytes = len(note.encode("utf-8"))
                body = truncate_body(
                    body, limit=max(0, GITHUB_MAX_BODY_SIZE - note_bytes)
                )
                body = note + body
            review_payload["event"] = "COMMENT"
            review_payload["body"] = body
            resp2 = self.client.request(
                "POST", self._reviews_url(), json_body=review_payload
            )
            if resp2.status_code < 400:
                data = resp2.json() or {}
                retry_review_id = int(data.get("id", 0)) or None
                if inline_comments:
                    self._register_new_review_threads_as_kept_alive(retry_review_id)
                return FindingsResult(
                    review_id=retry_review_id,
                    inline_posted=inline_posted_count + len(inline_comments),
                    body_findings=body_bullets_count,
                    event="COMMENT",
                    degraded_to_comment=True,
                )
            self._errors.append(
                f"retry as COMMENT: HTTP {resp2.status_code}: {resp2.text[:200]}"
            )

        # Fallback 2: plain PR issue comment (loses inline anchoring).
        # original_inline_comments is initialized at method entry so it is always
        # defined here — APPROVE path saves the pre-clear copy; other paths leave it [].
        fallback_inline = original_inline_comments or inline_comments
        fallback = self._render_fallback_body(body, fallback_inline)
        resp3 = self.client.request(
            "POST", self._issue_comments_url(), json_body={"body": fallback}
        )
        if resp3.status_code < 400:
            return FindingsResult(
                review_id=None,
                inline_posted=0,
                body_findings=body_bullets_count + len(fallback_inline),
                event="COMMENT",
                degraded_to_comment=True,
            )

        err = f"All three posting attempts failed; last HTTP {resp3.status_code}"
        self._errors.append(err)
        return FindingsResult(
            review_id=None,
            inline_posted=0,
            body_findings=0,
            event=event,
            degraded_to_comment=True,
            error=err,
        )

    def _finalize_body_with_markers(
        self,
        body: str,
        *,
        id_map: dict[str, int],
        verdicts: dict[str, str],
        judge_map: dict[str, dict[str, object]] | None = None,
        headline_map: dict[str, tuple[str, bool]] | None = None,
        waivers: Mapping[str, Waiver] | None = None,
    ) -> str:
        """Truncate `body` to GitHub's limit, then append the inline-ownership
        marker plus (space permitting) the id-map, judge-map, and verdicts
        markers.

        Reserves room for ALL applicable markers before truncating the visible
        body -- fixes a pre-existing bug where only the id-map marker's size
        was reserved and the inline-ownership marker (`INLINE_MARKER`,
        always appended) was added *after* truncation, letting the final
        body exceed `GITHUB_MAX_BODY_SIZE` by `len(INLINE_MARKER)` bytes. If
        space is tight, drop order is: headline-map first (#1049, display-only:
        a dismissal then falls back to a plain decrement), then judge-map (pure instrumentation,
        never anything else's source of truth), then id-map (reconstructible
        from prior review bodies via the fallback bullet-scan in
        `_finding_ids.py`); the verdicts marker -- durable human dismiss/fixed
        decisions, not reconstructible from anything else -- is kept even if
        it still doesn't fit, with a loud warning rather than a silent drop.
        """
        from ai_pr_review.vcs.marker import (
            build_headline_map_marker,
            build_id_map_marker,
            build_judge_map_marker,
            build_verdicts_marker,
        )

        headline_map_marker = ""
        if headline_map is not None:
            try:
                headline_map_marker = build_headline_map_marker(headline_map)
            except Exception as exc:  # noqa: BLE001
                _log.warning("github: failed to build headline-map marker: %s", exc)

        id_map_marker = ""
        try:
            id_map_marker = build_id_map_marker(id_map)
        except Exception as exc:  # noqa: BLE001
            _log.warning("github: failed to build id-map marker: %s", exc)

        judge_map_marker = ""
        if judge_map:
            try:
                judge_map_marker = build_judge_map_marker(judge_map)
            except Exception as exc:  # noqa: BLE001
                _log.warning("github: failed to build judge-map marker: %s", exc)

        # Always emit a real verdicts marker, even an empty one (#886
        # hardening) -- extract_verdicts() trusts whichever marker-shaped
        # string appears LAST in the body, so a body with no real marker at
        # all lets a forged one anywhere in the rendered findings/summary
        # text win by default. A trailing `{}` marker guarantees the last
        # match is always ours.
        verdicts_marker = ""
        try:
            verdicts_marker = build_verdicts_marker(verdicts)
        except Exception as exc:  # noqa: BLE001
            _log.warning("github: failed to build verdicts marker: %s", exc)

        _MIN_BODY_BYTES = 4096
        inline_reserve = len(INLINE_MARKER.encode("utf-8")) + 1
        id_map_reserve = len(id_map_marker.encode("utf-8")) + 1 if id_map_marker else 0
        judge_map_reserve = (
            len(judge_map_marker.encode("utf-8")) + 1 if judge_map_marker else 0
        )
        verdicts_reserve = (
            len(verdicts_marker.encode("utf-8")) + 1 if verdicts_marker else 0
        )
        headline_map_reserve = (
            len(headline_map_marker.encode("utf-8")) + 1 if headline_map_marker else 0
        )
        # Author waivers (`vcs/_waivers.py`). Dropping the marker only makes the waivers lapse,
        # so it is the first to go when space is tight.
        waivers_marker = ""
        if waivers:
            try:
                waivers_marker = build_waivers_marker(waivers)
            except Exception as exc:  # noqa: BLE001
                _log.warning("github: failed to build waivers marker: %s", exc)
        waivers_reserve = len(waivers_marker.encode("utf-8")) + 1 if waivers_marker else 0
        reserve = (
            inline_reserve + id_map_reserve + judge_map_reserve + verdicts_reserve
            + headline_map_reserve + waivers_reserve
        )
        if waivers_marker and (
            waivers_reserve > _MAX_WAIVERS_MARKER_BYTES
            or reserve > GITHUB_MAX_BODY_SIZE - _MIN_BODY_BYTES
        ):
            _log.warning(
                "github: waivers marker (%d bytes) does not fit in the review body; "
                "dropping it, so the author waivers lapse this cycle", waivers_reserve,
            )
            waivers_marker = ""
            reserve -= waivers_reserve
            waivers_reserve = 0

        # Display-only (#1049): the first marker to go when space is tight.
        # Without it a dismissal falls back to a plain count decrement.
        if headline_map_marker and reserve > GITHUB_MAX_BODY_SIZE - _MIN_BODY_BYTES:
            _log.warning(
                "github: markers (%d bytes) too large to fit in review body for "
                "%s/%s PR #%s; dropping headline-map marker for this cycle",
                reserve, self.config.owner, self.config.repo, self.config.pr_number,
            )
            headline_map_marker = ""
            reserve -= headline_map_reserve
            headline_map_reserve = 0

        if judge_map_marker and reserve > GITHUB_MAX_BODY_SIZE - _MIN_BODY_BYTES:
            _log.warning(
                "github: markers (%d bytes) too large to fit in review body for "
                "%s/%s PR #%s; dropping judge-map marker for this cycle — "
                "body-level judge-verdict instrumentation degrades for this run",
                reserve, self.config.owner, self.config.repo, self.config.pr_number,
            )
            judge_map_marker = ""
            judge_map_reserve = 0
            reserve = (
                inline_reserve + id_map_reserve + verdicts_reserve + headline_map_reserve
                + waivers_reserve
            )

        if id_map_marker and reserve > GITHUB_MAX_BODY_SIZE - _MIN_BODY_BYTES:
            _log.warning(
                "github: id-map + verdicts markers (%d bytes) too large to fit in "
                "review body for %s/%s PR #%s; dropping id-map marker for this "
                "cycle — ID stability may degrade",
                reserve, self.config.owner, self.config.repo, self.config.pr_number,
            )
            id_map_marker = ""
            id_map_reserve = 0
            reserve = inline_reserve + verdicts_reserve + headline_map_reserve + waivers_reserve

        if verdicts_marker and reserve > GITHUB_MAX_BODY_SIZE - _MIN_BODY_BYTES:
            _log.warning(
                "github: verdicts marker (%d bytes) alone still too large to fit "
                "for %s/%s PR #%s; keeping it anyway — human dismiss/fixed "
                "decisions must not be silently lost, even if the provider then "
                "rejects the oversized body instead",
                verdicts_reserve, self.config.owner, self.config.repo,
                self.config.pr_number,
            )

        # Floor at 0 as a defensive guard; reserve is always <= GITHUB_MAX_BODY_SIZE
        # in the ordinary case, but clamp to prevent any edge case producing a
        # negative limit.
        truncate_limit = max(0, GITHUB_MAX_BODY_SIZE - reserve)
        body = truncate_body(body, limit=truncate_limit)
        body = append_inline_marker(body)
        if id_map_marker:
            body += "\n" + id_map_marker
        if judge_map_marker:
            body += "\n" + judge_map_marker
        if headline_map_marker:
            body += "\n" + headline_map_marker
        if verdicts_marker:
            body += "\n" + verdicts_marker
        if waivers_marker:
            body += "\n" + waivers_marker
        return body

    def _try_put_canonical(
        self, canonical: CanonicalReview, body: str, diff: DiffContext
    ) -> tuple[bool, int, str, bool]:
        """Pre-write concurrency re-check, then PUT the canonical review's
        body. Returns (ok, status, snippet, skipped).

        `ok=False` means: something else wrote to the canonical review since
        it was selected (a concurrent run or slash command) -- the caller
        must fall through to POSTing a fresh review rather than clobbering a
        concurrent write. This narrows the lost-update window from "the
        whole run" to "one re-check to one write"; it does not eliminate the
        race (no distributed lock exists) -- see docs/features.md for the
        `concurrency:` group recommendation for consumers that push rapidly.

        `skipped=True` (only possible alongside `ok=True`) means: the PR's
        head has already moved past this run's diff, so a newer run already
        owns the canonical -- no write happened at all, distinct from a
        write that actually landed. The caller must not treat this the same
        as a real post for watermark-advance or stale-cleanup purposes: this
        run's `diff.head_sha` is stale, and advancing the watermark to it
        after a newer run has already advanced it to a later SHA would
        regress the incremental-diff baseline backward.
        """
        recheck = self.get_review_state_and_body(canonical.review_id)
        if recheck is None:
            return False, 0, "could not re-fetch canonical review before write", False
        state, current_body = recheck
        if state != canonical.state or current_body != canonical.body:
            return (
                False, 0,
                "canonical review changed since selection (concurrent write)",
                False,
            )

        head_sha = self.get_pr_head_sha()
        if head_sha is not None and head_sha != diff.head_sha:
            _log.info(
                "github: PR head has advanced past this run's diff (%s != %s); "
                "skipping canonical write, a newer run owns it",
                diff.head_sha, head_sha,
            )
            return True, 200, "skipped: PR head advanced past this run's diff", True

        ok, status, snippet = self.update_review_body(canonical.review_id, body)
        return ok, status, snippet, False

    def _has_unresolved_owned_threads(
        self, review_id: int, all_threads: Sequence[PriorThread]
    ) -> bool:
        """Does `review_id` still have at least one unresolved thread we own?

        Mirrors the exact rule `_dismiss_stale_reviews` already applies
        (`unresolved_by_review.get(rid, 0) > 0`, now `_thread.count_unresolved_owned_threads`):
        a `CHANGES_REQUESTED` review must never be dismissed while it still
        has open findings, or the slash-command PR-wide auto-approve check
        (`ai_pr_review.slash.github_ops._approve_if_pr_fully_resolved`)
        — which only counts unresolved threads on reviews whose *current* state is
        `CHANGES_REQUESTED` — would no longer see them and could approve a
        PR with a High finding still open on the review this method just
        allowed to be dismissed.

        Deliberately NOT unified with `count_unresolved_owned_threads` (#822):
        that helper counts over raw GraphQL thread dicts and re-applies the
        marker/ownership check itself, while this one counts over already-
        parsed `PriorThread` objects that `parse_prior_thread` has already
        filtered to owned-and-marker-passing threads (see its `is_owned_by_us`
        call). Routing this through the dict-based helper would mean either
        re-serializing `PriorThread` back into GraphQL-node shape (pointless)
        or dropping the ownership check that helper performs (silently
        correct here only because it's already been done, which is exactly
        the kind of implicit precondition a shared helper shouldn't rely on).
        """
        return any(
            t.review_id == review_id and not t.is_resolved for t in all_threads
        )

    def _apply_thread_update(
        self, classified: Classified, *, enable_suggestions: bool
    ) -> bool:
        """PATCH a still-open thread's comment in place for an `update` or
        `escalate` classification. Returns whether the PATCH succeeded --
        the caller only counts `inline_updated` and posts an escalation
        reply when it did, since a failed PATCH leaves the comment showing
        the old content/severity and a reply claiming otherwise would itself
        be a silent-failure risk.

        The `suggestion` fence is only kept when the matched thread's
        anchored range exactly matches this finding's -- `PATCH` cannot move
        a comment's line/range, so a fuzzy match (up to `PROXIMITY_LINES` of
        drift) or an outdated thread would otherwise offer a one-click apply
        against the wrong lines, or fail to apply at all.
        """
        from ai_pr_review.vcs._finding_ids import fingerprint

        thread = classified.thread
        if thread is None:
            return False
        include_fence = (
            enable_suggestions
            and not thread.is_outdated
            and thread.line == classified.finding.line
            and thread.start_line == classified.finding.start_line
        )
        # #720 fix: carry the thread's current fingerprint (and anything it
        # already carried forward) into the new marker as a "prior"
        # fingerprint, unless this finding's fingerprint didn't actually
        # change (a re-detection of literally the same finding, harmless to
        # skip). A dismiss/false-positive/wont-fix/fixed verdict recorded
        # against the fingerprint this PATCH is about to replace must still
        # be able to locate this thread afterwards --
        # `_canonical._find_thread_by_fingerprint` checks these alongside
        # the new fingerprint.
        new_fp = fingerprint(classified.finding)
        carried_forward = set(thread.prior_fingerprints)
        if thread.fingerprint is not None and thread.fingerprint != new_fp:
            carried_forward.add(thread.fingerprint)
        carried_forward.discard(new_fp)
        new_body = _build_inline_comment_body(
            classified.finding,
            finding_id=thread.finding_id,
            include_suggestion_fence=include_fence,
            prior_fingerprints=sorted(carried_forward),
        )
        ok, status, snippet = self.update_review_comment(thread.comment_id, new_body)
        if not ok:
            _log.warning(
                "github: failed to update comment %d for a %s classification: "
                "HTTP %d", thread.comment_id, classified.kind, status,
            )
            self._errors.append(
                f"update comment {thread.comment_id}: HTTP {status}: {snippet}"
            )
        return ok

    def _notify_escalation(
        self, thread: PriorThread, finding: Finding, head_sha: str
    ) -> None:
        old_severity = thread.severity or "an unknown severity"
        message = (
            f"Severity escalated from **{old_severity}** to **{finding.severity}** "
            f"in the latest run (`{head_sha[:7]}`)."
        )
        ok, status, snippet = self.reply_to_review_comment(thread.comment_id, message)
        if not ok:
            _log.warning(
                "github: failed to post escalation reply on comment %d: HTTP %d",
                thread.comment_id, status,
            )
            self._errors.append(
                f"escalation reply {thread.comment_id}: HTTP {status}: {snippet}"
            )

    def _notify_recurrence(self, thread: PriorThread, head_sha: str) -> bool:
        """Reply on the recurred finding's thread and reopen it. Returns
        whether the thread was actually reopened (`unresolve_thread`
        succeeded) -- the caller uses this to keep its in-memory thread
        snapshot in sync, since a successful reopen changes the thread's
        resolved state on GitHub with no corresponding update to any
        already-fetched `PriorThread` (frozen, and fetched before this side
        effect runs)."""
        message = (
            "This finding was marked fixed but reappeared unchanged in the "
            f"latest run (`{head_sha[:7]}`)."
        )
        ok, status, snippet = self.reply_to_review_comment(thread.comment_id, message)
        if not ok:
            _log.warning(
                "github: failed to post recurrence reply on comment %d: HTTP %d",
                thread.comment_id, status,
            )
            self._errors.append(
                f"recurrence reply {thread.comment_id}: HTTP {status}: {snippet}"
            )
        ok2, status2, snippet2 = self.unresolve_thread(thread.thread_id)
        if not ok2:
            _log.warning(
                "github: failed to unresolve thread %s: HTTP %d",
                thread.thread_id, status2,
            )
            self._errors.append(
                f"unresolve thread {thread.thread_id}: HTTP {status2}: {snippet2}"
            )
        return ok2

    def _render_fallback_body(
        self, body: str, inline_comments: Sequence[dict[str, Any]]
    ) -> str:
        if not inline_comments:
            return body
        rendered = "\n".join(
            "- " + (c.get("body") or "").replace("\n", "\n  ") for c in inline_comments
        )
        section = "### Findings (inline anchoring unavailable)\n" + rendered
        if "All findings are attached as inline comments." in body:
            return body.replace(
                "All findings are attached as inline comments.", section
            )
        return f"{body}\n\n{section}"

    # ------------------------------------------------------------------
    # resolve_stale — marker-gated stale-thread resolution + review dismissal
    # ------------------------------------------------------------------
    def resolve_stale(
        self, current_review_id: int | None = None, *, scope: StaleScope | None = None
    ) -> StaleResult:
        # Single snapshot before any sub-calls write to self._errors; all new
        # entries from fetch_review_threads and _dismiss_stale_reviews are
        # collected via self._errors[errors_before:] at the end.
        errors_before = len(self._errors)
        threads = self.fetch_review_threads()
        threads_complete = len(self._errors) == errors_before
        resolved = 0
        skipped_no_marker = 0
        thread_errors: list[str] = []
        for thread in threads:
            if thread.get("isResolved"):
                continue
            thread_id = thread.get("id")
            if isinstance(thread_id, str) and thread_id in self._kept_alive_thread_ids:
                # canonical-review reuse's post_findings just PATCHed this
                # thread's comment (update/escalate) or reopened it
                # (recurred) in this same run -- it corresponds to a still-
                # active finding, not something to resolve as stale (#718).
                continue
            body = _first_comment_body(thread)
            author = _first_comment_author_login(thread) or None
            # graphql_bot_login() strips the REST-style "[bot]" suffix
            # before comparing: GitHub's GraphQL API reports the bot's login
            # without it (verified live), so comparing the raw constant here
            # rejected every real thread (#717).
            if not is_owned_by_us(
                body, author, graphql_bot_login(self.config.bot_login), kind="inline"
            ):
                skipped_no_marker += 1
                continue
            if not isinstance(thread_id, str):
                continue
            if scope is not None and not _thread_in_scope(thread, scope):
                # GHSA-r6qw-75pj-xmjm: an incremental run did not look at
                # this line again, so it cannot say the finding is gone.
                continue
            ok, status, body_snippet = self.resolve_thread(thread_id)
            if not ok:
                thread_errors.append(
                    f"resolve thread {thread_id}: HTTP {status}: {body_snippet}"
                )
                continue
            resolved += 1

        dismissed = self._dismiss_stale_reviews(
            threads, current_review_id, threads_complete=threads_complete
        )

        return StaleResult(
            threads_resolved=resolved,
            reviews_dismissed=dismissed,
            threads_skipped_no_marker=skipped_no_marker,
            errors=tuple(thread_errors) + tuple(self._errors[errors_before:]),
        )

    def prior_blocking_findings(self) -> PriorBlockers:
        """Earlier High/Critical bot findings with no clearing verdict.

        GHSA-r6qw-75pj-xmjm. Reads every bot review (any state, because the
        bot dismisses its own superseded reviews) and every review thread,
        resolved or not. Resolving a thread does not clear a finding. Only a
        `dismiss`, `false-positive`, `wont-fix` or `fixed` verdict does.
        Fails closed: any read error returns `PriorBlockers.unknown()`.
        """
        errors_before = len(self._errors)
        try:
            reviews = self.list_bot_reviews()
            thread_nodes = self.fetch_review_threads()
            honored = self._honored_waivers(reviews)
            waived: list[WaivedBlocker] = []
            blockers = self._prior_blockers_from(
                reviews, thread_nodes, waivers=honored, waived_out=waived
            )
        except Exception as exc:  # noqa: BLE001 -- fail closed on any error
            _log.warning(
                "github: could not read earlier findings, so APPROVE is blocked "
                "this run: %s", exc,
            )
            return PriorBlockers.unknown()
        if len(self._errors) != errors_before:
            _log.warning(
                "github: could not read earlier findings, so APPROVE is blocked "
                "this run: %s", "; ".join(self._errors[errors_before:]),
            )
            return PriorBlockers.unknown()
        # Only a waiver that still covers an earlier blocker counts. A waiver for a finding that
        # another user cleared with a verdict, or that is gone, must not hold back an approval.
        covering = {wb.waiver.fingerprint: wb.waiver for wb in waived}
        return PriorBlockers(
            blockers=blockers, hint=_PRIOR_BLOCKER_HINT,
            waived=tuple(waived), honored_waivers=covering,
        )

    def _honored_waivers(self, reviews: Sequence[Mapping[str, Any]]) -> dict[str, Waiver]:
        """The author waivers that count this run (`AI_AUTHOR_VERDICT_ROLE`).

        A waiver counts only while the setting is on, its actor is the current PR author, and the
        actor's current role meets the setting. Each condition is read fresh, one role lookup per
        distinct actor. Any failure drops the waiver, so the finding blocks again.
        """
        from ai_pr_review.vcs._permission import author_verdict_role_allows
        from ai_pr_review.vcs._waivers import merge_waivers

        setting = self.config.author_verdict_role
        if setting == "none":
            return {}
        waivers = {fp: w for fp, w in merge_waivers(reviews).items() if not w.is_revoked}
        if not waivers:
            return {}
        author = self.get_pr_author()
        if not author:
            _log.warning(
                "github: could not read the PR author, so %d author waiver(s) do not count",
                len(waivers),
            )
            return {}
        allowed: dict[str, bool] = {}
        for waiver in waivers.values():
            actor = waiver.actor.lower()
            if actor in allowed:
                continue
            if actor != author.lower():
                _log.warning(
                    "github: the waiver by %s does not count, they are not the PR author", waiver.actor
                )
                allowed[actor] = False
                continue
            permission, role_name = self.get_collaborator_role(waiver.actor)
            allowed[actor] = author_verdict_role_allows(setting, permission, role_name)
            if not allowed[actor]:
                _log.warning(
                    "github: the waiver by %s does not count, their role %r does not meet "
                    "author-verdict-role=%s (an unreadable role also lands here)",
                    waiver.actor, role_name or permission or "unknown", setting,
                )
        return {fp: w for fp, w in waivers.items() if allowed[w.actor.lower()]}

    def _prior_blockers_from(
        self,
        reviews: Sequence[Mapping[str, Any]],
        thread_nodes: Sequence[Mapping[str, Any]],
        *,
        waivers: Mapping[str, Waiver] | None = None,
        waived_out: list[WaivedBlocker] | None = None,
    ) -> tuple[PriorBlocker, ...]:
        """Pure part of `prior_blocking_findings`: join review bodies and
        threads that the caller already fetched (all bot-authored)."""
        from ai_pr_review.vcs._blockers import collect_prior_blockers, scan_body
        from ai_pr_review.vcs._canonical import merge_verdicts, parse_prior_thread
        from ai_pr_review.vcs._finding_ids import _parse_existing_ids
        from ai_pr_review.vcs.marker import extract_headline_map

        bodies = [str(r.get("body") or "") for r in reviews]
        bot = graphql_bot_login(self.config.bot_login)
        thread_items: list[tuple[str, int | None, Sequence[str | None], str]] = []
        for node in thread_nodes:
            t = parse_prior_thread(node, bot_login=bot, id_map_bodies=bodies)
            if t is None or t.severity is None:
                continue
            location = f"{t.path}:{t.line}" if t.path and t.line is not None else t.path
            thread_items.append(
                (t.severity, t.finding_id, [t.fingerprint, *t.prior_fingerprints], location)
            )
        return collect_prior_blockers(
            body_items=[item for b in bodies for item in scan_body(b)],
            fingerprint_items=[
                (fp, sev)
                for b in bodies
                for fp, (sev, _inline) in (extract_headline_map(b) or {}).items()
            ],
            thread_items=thread_items,
            verdicts=merge_verdicts(reviews),
            id_map=_parse_existing_ids(bodies),
            waivers=waivers,
            waived_out=waived_out,
        )

    def fetch_review_threads(self) -> list[dict[str, Any]]:
        query = (
            "query($owner:String!,$repo:String!,$pr:Int!,$after:String){"
            "repository(owner:$owner,name:$repo){pullRequest(number:$pr){"
            "reviewThreads(first:100,after:$after){"
            "pageInfo{hasNextPage endCursor}"
            "nodes{id isResolved resolvedBy{login} path line originalLine startLine isOutdated "
            "comments(first:100){nodes{databaseId body author{login} "
            "pullRequestReview{databaseId}}}}}}}}"
        )
        threads: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            variables: dict[str, Any] = {
                "owner": self.config.owner,
                "repo": self.config.repo,
                "pr": self.config.pr_number,
                "after": cursor,
            }
            resp = self.client.request(
                "POST",
                _GRAPHQL_PATH,
                json_body={"query": query, "variables": variables},
            )
            if resp.status_code >= 400:
                self._errors.append(
                    f"fetch_review_threads: HTTP {resp.status_code}: {resp.text[:200]}"
                )
                break
            data = resp.json() or {}
            if data.get("errors"):
                msgs = "; ".join(
                    (e.get("message") or str(e)) for e in data["errors"]
                )
                self._errors.append(f"fetch_review_threads GraphQL error: {msgs}")
                break
            rt = (
                data.get("data", {})
                .get("repository", {})
                .get("pullRequest", {})
                .get("reviewThreads", {})
            )
            threads.extend(rt.get("nodes") or [])
            page_info = rt.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break
            cursor = page_info.get("endCursor")
            if not cursor:
                break
        return threads

    def _thread_client(self) -> RecordingClient:
        """Client for the resolveReviewThread/unresolveReviewThread mutations.

        These are the only two calls this provider makes that GitHub refuses
        to run under the default Actions token from a comment-triggered
        workflow, hence the separate elevated token (#734). Every other
        write stays on `self.client` so it's attributed to that token's
        identity rather than the elevated one.
        """
        return self.elevated_client or self.client

    def resolve_thread(self, thread_id: str) -> tuple[bool, int, str]:
        mutation = (
            "mutation($id:ID!){resolveReviewThread(input:{threadId:$id})"
            "{thread{id isResolved}}}"
        )
        resp = self._thread_client().request(
            "POST",
            _GRAPHQL_PATH,
            json_body={"query": mutation, "variables": {"id": thread_id}},
        )
        return resp.status_code < 400, resp.status_code, resp.text[:200]

    def dismiss_review(self, review_id: int, message: str) -> tuple[bool, int, str]:
        """PUT a dismissal for a single review. Returns (ok, status, body_snippet).

        Thin primitive with no policy about *which* review to dismiss or
        *when* — that decision belongs to the caller (e.g.
        `_dismiss_stale_reviews` for the review-posting path, or
        `ai_pr_review.slash.github_ops` for the
        slash-command path, which has different semantics: it dismisses the
        review whose thread was just resolved, not "all but the current run's
        review").
        """
        resp = self.client.request(
            "PUT",
            self._dismiss_url(review_id),
            json_body={"message": message},
        )
        return resp.status_code < 400, resp.status_code, resp.text[:200]

    def update_review_body(self, review_id: int, body: str) -> tuple[bool, int, str]:
        """PUT a new body onto an existing review. Returns (ok, status, body_snippet).

        `PUT /pulls/{n}/reviews/{id}` can only ever change a review's body
        text, never its `state`/event (confirmed against GitHub's REST docs
        -- the only way to change state is the separate submit-events
        endpoint, which does not accept a body). Thin primitive, same shape
        as `dismiss_review`: no policy about *which* review to update or
        *when* -- that belongs to the caller (the canonical-review reuse
        path in `post_findings`).
        """
        resp = self.client.request(
            "PUT",
            self._review_url(review_id),
            json_body={"body": body},
        )
        return resp.status_code < 400, resp.status_code, resp.text[:200]

    def get_review_state(self, review_id: int) -> str | None:
        """Fetch a single review's current `state` (e.g. `CHANGES_REQUESTED`,
        `DISMISSED`, `APPROVED`, `COMMENTED`).

        Returns `None` on any HTTP error (appended to `self._errors`). A
        dedicated single-review GET rather than a re-list via
        `list_bot_reviews()` — that method paginates the full review list and
        filters to bot-authored reviews, which is unnecessary work when the
        caller already has a specific `review_id` in hand (e.g.
        `ai_pr_review.slash.github_ops._dismiss_if_all_resolved`,
        which needs this immediately before a dismiss PUT to avoid attempting one against
        a review no longer in a dismissable state — issue #562).
        """
        resp = self.client.request("GET", self._review_url(review_id))
        if resp.status_code >= 400:
            self._errors.append(
                f"get_review_state {review_id}: HTTP {resp.status_code}: {resp.text[:200]}"
            )
            return None
        data = resp.json() or {}
        state = data.get("state")
        return state if isinstance(state, str) else None

    def update_review_comment(self, comment_id: int, body: str) -> tuple[bool, int, str]:
        """PATCH an existing inline review comment's body in place. Returns
        (ok, status, body_snippet).

        Backs the canonical-review-reuse `update`/`escalate` paths in
        `post_findings`: a still-open, fuzzy-matched thread gets its comment
        body refreshed (severity, id-map/verdicts-independent per-comment
        metadata marker) without creating a new comment or review object.
        Thin primitive, same shape as `update_review_body`/`dismiss_review`:
        no policy about *which* comment or *when* -- that belongs to the
        caller.
        """
        resp = self.client.request(
            "PATCH", self._review_comment_url(comment_id), json_body={"body": body}
        )
        return resp.status_code < 400, resp.status_code, resp.text[:200]

    def reply_to_review_comment(self, comment_id: int, body: str) -> tuple[bool, int, str]:
        """POST a reply into an existing review comment's thread. Returns
        (ok, status, body_snippet).

        Backs the `escalate` (severity-change notice) and `recurred`
        (fixed-then-reappeared notice) side effects in `post_findings` --
        both need to notify on the existing thread without creating a new
        top-level review object. No Python code posted a reply before this;
        the prior implementation of this interaction lived in
        `.github/workflows/slash-commands.yml` (shell), unrelated to this
        provider's own write paths.
        """
        resp = self.client.request(
            "POST", self._review_comment_reply_url(comment_id), json_body={"body": body}
        )
        return resp.status_code < 400, resp.status_code, resp.text[:200]

    def unresolve_thread(self, thread_id: str) -> tuple[bool, int, str]:
        """GraphQL `unresolveReviewThread` -- the inverse of `resolve_thread`.

        Used when a `fixed`-flagged finding recurs unchanged (issue
        recurred): the thread was marked resolved by the `fixed` command,
        and reopening it makes the recurrence visible in the PR's
        Conversation tab as an active thread again, alongside the reply
        `post_findings` posts explaining why.
        """
        mutation = (
            "mutation($id:ID!){unresolveReviewThread(input:{threadId:$id})"
            "{thread{id isResolved}}}"
        )
        resp = self._thread_client().request(
            "POST",
            _GRAPHQL_PATH,
            json_body={"query": mutation, "variables": {"id": thread_id}},
        )
        return resp.status_code < 400, resp.status_code, resp.text[:200]

    def get_review_state_and_body(self, review_id: int) -> tuple[str, str] | None:
        """Fetch a single review's current `(state, body)`. Returns `None` on
        any HTTP error (appended to `self._errors`) or a response missing a
        usable `state`.

        A sibling to `get_review_state` (which returns only `state`, for the
        pre-existing `slash/github_ops.py` call sites this method
        deliberately does not touch) rather than a breaking change to that method's
        contract. Used by `post_findings`'s pre-write concurrency re-check
        immediately before PUTing/PATCHing the canonical review: if the
        state or body has changed since the canonical was selected --
        another run or a slash command wrote to it in the meantime -- the
        write is abandoned in favor of posting a fresh review rather than
        clobbering the concurrent write.
        """
        resp = self.client.request("GET", self._review_url(review_id))
        if resp.status_code >= 400:
            self._errors.append(
                f"get_review_state_and_body {review_id}: HTTP {resp.status_code}: "
                f"{resp.text[:200]}"
            )
            return None
        data = resp.json()
        # Defensive: a malformed/unexpected response shape (e.g. a list, if a
        # caller or test double ever routes this to the list-reviews
        # endpoint by mistake) must fail soft, not raise -- this feeds a
        # concurrency re-check whose only contract is "None means don't
        # trust this write."
        if not isinstance(data, dict):
            self._errors.append(
                f"get_review_state_and_body {review_id}: unexpected response shape "
                f"{type(data).__name__}"
            )
            return None
        state = data.get("state")
        if not isinstance(state, str):
            return None
        body = data.get("body")
        return state, (body if isinstance(body, str) else "")

    def get_pr_head_sha(self) -> str | None:
        """GET the PR's current head SHA. Returns `None` on any HTTP error
        (appended to `self._errors`) or a response missing a usable SHA.

        Used by `post_findings`'s concurrency guard: if the PR's head no
        longer equals the SHA this run computed its diff against, a newer
        run is already in flight (or about to be) -- the canonical write is
        skipped entirely (treated as a successful no-op) rather than racing
        to overwrite what that newer run is about to post.
        """
        resp = self.client.request("GET", self._pull_request_url())
        if resp.status_code >= 400:
            self._errors.append(
                f"get_pr_head_sha: HTTP {resp.status_code}: {resp.text[:200]}"
            )
            return None
        data = resp.json()
        if not isinstance(data, dict):
            self._errors.append(
                f"get_pr_head_sha: unexpected response shape {type(data).__name__}"
            )
            return None
        head = data.get("head")
        sha = head.get("sha") if isinstance(head, dict) else None
        return sha if isinstance(sha, str) else None

    def get_pr_description(self) -> tuple[str, str] | None:
        """GET the PR's title and body. Returns `None` on any HTTP error
        (appended to `self._errors`) or a response missing a usable title.

        See VcsProvider.get_pr_description for the fail-soft contract this
        implements (#813).
        """
        resp = self.client.request("GET", self._pull_request_url())
        if resp.status_code >= 400:
            self._errors.append(
                f"get_pr_description: HTTP {resp.status_code}: {resp.text[:200]}"
            )
            return None
        try:
            data = resp.json()
        except ValueError:
            self._errors.append(
                f"get_pr_description: non-JSON body (status={resp.status_code})"
            )
            return None
        if not isinstance(data, dict):
            self._errors.append(
                f"get_pr_description: unexpected response shape {type(data).__name__}"
            )
            return None
        title = data.get("title")
        if not isinstance(title, str):
            return None
        body = data.get("body")
        return title, (body if isinstance(body, str) else "")

    def _gate_error(self, message: str) -> None:
        """Record why the fork gate could not read the facts. It is logged too, because a paused run
        has no other place that shows the cause."""
        self._errors.append(f"get_fork_gate_facts: {message}")
        _log.warning("fork gate: %s", message)

    def get_fork_gate_facts(
        self, head_sha: str, context: str, *, read_approval: bool = True,
    ) -> ForkGateFacts | None:
        """What the fork gate needs (see ``review/fork_gate.py``): the head and base repository
        names, and the state of the status named *context* on *head_sha*.

        The status is read from the BASE repository only, never the fork, and only for a fork (a
        same-repository pull request needs no approval, so its run does not depend on the
        ``statuses: read`` permission). The combined-status endpoint returns the newest status for
        each context. Returns ``None`` on any HTTP error or odd response shape, and the gate then
        fails closed.

        The facts also carry the author login and ``author_association`` of the pull request (an
        empty string when the response lacks them, which is never trusted). With
        ``read_approval=False`` (policies ``auto`` and ``block``) the statuses are not read.
        """
        if not re.fullmatch(r"[0-9a-f]{40}", head_sha or ""):
            self._gate_error("head sha is not a full commit id")
            return None
        try:
            resp = self.client.request("GET", self._pull_request_url())
        except httpx.HTTPError as exc:
            self._gate_error(f"pull request request failed: {type(exc).__name__}")
            return None
        if resp.status_code >= 400:
            self._gate_error(f"pull request HTTP {resp.status_code}: {resp.text[:200]}")
            return None
        try:
            pr = resp.json()
            base_repo = pr["base"]["repo"]["full_name"]
            head = pr["head"]["repo"]  # null when the fork was deleted
            head_repo = head["full_name"] if isinstance(head, dict) else ""
        except (ValueError, KeyError, TypeError):
            self._gate_error("unexpected pull request response shape")
            return None
        if not isinstance(base_repo, str) or not isinstance(head_repo, str):
            self._gate_error("repository names are not strings")
            return None
        author = pr.get("user")
        login = author.get("login") if isinstance(author, dict) else ""
        self._pr_author_login = login if isinstance(login, str) else ""
        association = pr.get("author_association")
        who = {
            "author_login": login if isinstance(login, str) else "",
            "author_association": association if isinstance(association, str) else "",
        }
        same_repo = bool(head_repo) and head_repo.casefold() == base_repo.casefold()
        if not same_repo and who["author_association"].strip().upper() == "COLLABORATOR":
            # #1119: COLLABORATOR also covers read and triage roles. The gate trusts it only with
            # write access, read here. A failed lookup gives "", which is never trusted.
            who["author_permission"] = fetch_permission(
                self.client, self.config.owner, self.config.repo, who["author_login"])
        if same_repo or not read_approval:
            return ForkGateFacts(head_repo=head_repo, base_repo=base_repo, approval_state="", **who)
        c = self.config
        try:
            status_resp = self.client.request(
                "GET", f"/repos/{c.owner}/{c.repo}/commits/{head_sha}/status", params={"per_page": 100}
            )
        except httpx.HTTPError as exc:
            self._gate_error(f"statuses request failed: {type(exc).__name__}")
            return None
        if status_resp.status_code >= 400:
            self._gate_error(
                f"statuses HTTP {status_resp.status_code} (a fork pull request needs the "
                f"statuses: read permission): {status_resp.text[:200]}")
            return None
        try:
            statuses = status_resp.json()["statuses"]
        except (ValueError, KeyError, TypeError):
            self._gate_error("unexpected statuses response shape")
            return None
        if not isinstance(statuses, list):
            self._gate_error("statuses response is not a list")
            return None
        state = ""
        for status in statuses:
            if isinstance(status, dict) and status.get("context") == context:
                raw_state = status.get("state")
                state = raw_state if isinstance(raw_state, str) else ""
                break
        return ForkGateFacts(head_repo=head_repo, base_repo=base_repo, approval_state=state, **who)

    def has_write_permission(self, login: str) -> bool:
        """True only when the collaborator permission API gives *login* write access or higher on
        this repository. Fails closed (see ``vcs/_permission.py``)."""
        return has_write_permission(self.client, self.config.owner, self.config.repo, login)

    def get_collaborator_role(self, login: str) -> tuple[str, str]:
        """The ``(permission, role_name)`` pair that the collaborator permission API gives for
        *login*. ``("", "")`` when it cannot be read (see ``vcs/_permission.py``)."""
        return fetch_role(self.client, self.config.owner, self.config.repo, login)

    def verify_fix_commit(
        self, sha: str, *, path: str, reported_commit: str | None
    ) -> tuple[str, str]:
        """Check a claimed fix commit against this pull request.

        Returns ``(full_sha, "")`` when *sha* (a 7 to 40 character prefix) names one commit of
        this pull request, that commit comes after *reported_commit* (the commit the bot last
        reviewed the finding on), and it changes *path*. Otherwise ``("", reason)``. It checks that
        a later commit touched the finding's file. It cannot show that the finding is gone, which
        the next review decides. Any read failure is a refusal.
        """
        c = self.config
        wanted = (sha or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{7,40}", wanted):
            return "", "needs the commit SHA of the fix, for example `/ai-pr-review fixed F3 <sha>`"
        shas: list[str] = []
        try:
            for page in range(1, 11):
                resp = self.client.request(
                    "GET", f"{self._pull_request_url()}/commits", params={"per_page": 100, "page": page}
                )
                if resp.status_code >= 400:
                    _log.warning("github: verify_fix_commit: commits list gave HTTP %s", resp.status_code)
                    return "", "could not read the commits of this pull request"
                batch = resp.json()
                if not isinstance(batch, list):
                    _log.warning("github: verify_fix_commit: commits list was not a list")
                    return "", "could not read the commits of this pull request"
                shas.extend(str(x.get("sha", "")).lower() for x in batch if isinstance(x, dict))
                if len(batch) < 100:
                    break
        except (httpx.HTTPError, ValueError) as exc:
            _log.warning("github: verify_fix_commit: could not read the commits: %r", exc)
            return "", "could not read the commits of this pull request"
        matches = [s for s in shas if s.startswith(wanted)]
        if len(matches) != 1:
            # GitHub's pull request commits endpoint returns at most 250 commits. At or past the
            # cap, a missing SHA may be a read limit, not a real mismatch.
            if len(shas) >= _PR_COMMITS_API_CAP:
                return "", (
                    "cannot be verified, this pull request has too many commits for the "
                    "commit list to be complete"
                )
            return "", f"`{wanted[:12]}` is not a commit of this pull request"
        full = matches[0]
        if not reported_commit or not re.fullmatch(r"[0-9a-fA-F]{40}", reported_commit):
            return "", "cannot be placed after the last review, the reviewed commit is unknown"
        # Ancestry decides the order, not the position in a list: the fix commit must descend
        # from the commit the bot reviewed and must not be reachable from it.
        try:
            cmp_resp = self.client.request(
                "GET", f"/repos/{c.owner}/{c.repo}/compare/{reported_commit.lower()}...{full}"
            )
            if cmp_resp.status_code >= 400:
                _log.warning("github: verify_fix_commit: compare gave HTTP %s", cmp_resp.status_code)
                return "", (
                    "cannot be placed after the last review, the reviewed commit is not an "
                    "ancestor of it (a force push can cause this)"
                )
            cmp = cmp_resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            _log.warning("github: verify_fix_commit: could not compare: %r", exc)
            return "", "could not compare the fix commit with the reviewed commit"
        if not (
            isinstance(cmp, dict) and cmp.get("status") == "ahead"
            and isinstance(cmp.get("ahead_by"), int) and cmp["ahead_by"] >= 1
            and cmp.get("behind_by") == 0
        ):
            return "", f"`{full[:12]}` is not after the commit the bot reviewed, so it cannot fix the finding"
        if not path:
            return "", "has no file to check against, so a fix commit cannot be verified for this finding"
        if path:
            try:
                resp = self.client.request("GET", f"/repos/{c.owner}/{c.repo}/commits/{full}")
                if resp.status_code >= 400:
                    _log.warning("github: verify_fix_commit: fix commit gave HTTP %s", resp.status_code)
                    return "", "could not read the fix commit"
                files = resp.json().get("files") or []
            except (httpx.HTTPError, ValueError, AttributeError) as exc:
                _log.warning("github: verify_fix_commit: could not read the fix commit: %r", exc)
                return "", "could not read the fix commit"
            names = {
                n for f in files if isinstance(f, dict)
                for n in (f.get("filename"), f.get("previous_filename")) if isinstance(n, str)
            }
            if path not in names:
                return "", f"`{full[:12]}` does not change `{path}`, the file of the finding"
        return full, ""

    def get_pr_author(self) -> str | None:
        """The login of the pull request author, read fresh. ``None`` when it cannot be read."""
        try:
            resp = self.client.request("GET", self._pull_request_url())
        except httpx.HTTPError as exc:
            self._errors.append(f"get_pr_author: {type(exc).__name__}")
            return None
        if resp.status_code >= 400:
            self._errors.append(f"get_pr_author: HTTP {resp.status_code}: {resp.text[:200]}")
            return None
        try:
            user = resp.json().get("user")
        except (ValueError, AttributeError):
            self._errors.append("get_pr_author: unexpected response shape")
            return None
        login = user.get("login") if isinstance(user, dict) else None
        if not isinstance(login, str) or not login:
            self._errors.append("get_pr_author: the response has no author login")
            return None
        return login

    def submit_approval(self, message: str, *, commit_id: str) -> tuple[bool, int, str]:
        """POST a standalone APPROVE review. Returns (ok, status, body_snippet).

        GHSA-w78g-2cr2-mhpm: ``commit_id`` is required. It is the commit that the bot reviewed, so
        the approval never lands on a newer head that nobody reviewed.

        A thin, lightweight primitive for the slash-command "approve on
        clear" path (issue #590): GitHub's REST API has no endpoint to
        convert an existing review's state, so the only way to reach an
        `APPROVED` `reviewDecision` after a `dismiss`/`false-positive`/
        `wont-fix` command clears the last active finding is to dismiss the
        stale `CHANGES_REQUESTED` review(s) (`dismiss_review`) and then POST a
        brand-new review with `event: "APPROVE"`.

        Deliberately does not reuse `post_findings`: that method's APPROVE
        path exists to post a whole findings summary (with an optional
        pre-APPROVE COMMENT review to carry inline comments GitHub disallows
        on an APPROVE payload) after a fresh analysis run. This primitive has
        no findings to render and no inline comments to attach. It only
        needs the pinned `commit_id` and a short attribution body, mirroring
        `dismiss_review`'s minimal-payload style.

        The `AI_APPROVAL_CEILING` guard (#858) lives caller-side, not here:
        `cli.py`'s `dismiss`/`dismiss_inline` commands fold a non-`approve`
        ceiling into `approve_allowed` before this is ever reached, so this
        method itself carries no ceiling-awareness.
        """
        resp = self.client.request(
            "POST",
            self._reviews_url(),
            json_body={"body": message, "event": "APPROVE", "commit_id": commit_id},
        )
        return resp.status_code < 400, resp.status_code, resp.text[:200]

    def post_check_run(
        self, head_sha: str, name: str, conclusion: str, title: str, summary: str
    ) -> bool:
        """Create a GitHub check run reporting whether a required policy.yml
        tier (see docs/policy.md) has run for `head_sha`.

        GitHub-only (no GitLab/Bitbucket equivalent is wired here) — a
        follow-up, not required for the policy.yml routing feature itself.
        This is intentionally a create-only primitive: it never updates a
        prior run, each call posts a new check run for `head_sha`, and the
        newest run for a name is the one the Checks tab shows. That is only
        correct if runs finish in the order they started, which they do not
        (#979: a slow automatic quick review can post `action_required`
        after `review-full` already posted `success`), so callers that
        could downgrade a satisfied gate must consult
        `list_check_run_conclusions` first (see cli.py's
        `_post_policy_gate_check_run`).
        Never raises — a failure to post is logged to self._errors and
        must never block or fail the review itself (fail-soft, matching
        every other best-effort posting step in this provider).

        `conclusion` must be a valid GitHub check-run conclusion value —
        this method only ever calls it with "success" or "action_required"
        (see cli.py's post-review policy-gate step). "failure" is
        deliberately never used here (see docs/policy.md's rationale: an
        unmet requirement on the automatic push is not itself a failure,
        only an unactioned manual step) — "action_required" carries that
        softer meaning while still excluding the check from GitHub's
        required-status-check pass set (`success`/`neutral`/`skipped`
        only), so it actually blocks merge like a real gate. A plain
        "neutral" conclusion was tried first and found to satisfy required
        status checks the same as "success", silently defeating the gate
        (see #688) — do not revert to "neutral" here.
        """
        try:
            resp = self.client.request(
                "POST",
                self._check_runs_url(),
                json_body={
                    "name": name,
                    "head_sha": head_sha,
                    "status": "completed",
                    "conclusion": conclusion,
                    "output": {"title": title, "summary": summary},
                },
            )
        except Exception as exc:  # noqa: BLE001 -- the client raises on transport errors and exhausted 429/5xx retries
            self._errors.append(f"post_check_run: {type(exc).__name__}: {exc}")
            _log.warning("policy-gate: posting check run %r raised %s: %s", name, type(exc).__name__, exc)
            return False
        if resp.status_code >= 400:
            self._errors.append(
                f"post_check_run: HTTP {resp.status_code}: {resp.text[:200]}"
            )
            _log.warning(
                "policy-gate: posting check run %r failed with HTTP %d: %s",
                name, resp.status_code, resp.text[:200],
            )
            return False
        return True

    def list_check_run_conclusions(self, head_sha: str, name: str) -> list[str] | None:
        """Return the conclusions of every completed check run named `name`
        on `head_sha` that was posted by the GitHub Actions app (#979).

        `filter=all` is required: the endpoint's default, `latest`, returns
        only the most recent run per name, which would hide the earlier
        `success` this exists to find. Runs from other GitHub Apps are dropped,
        but that is not an authentication check: every workflow's
        `GITHUB_TOKEN` posts as the `github-actions` app, so anyone who can
        run a workflow in this repository can post a same-named `success`.
        That is the same trust boundary as before this lookup existed (they
        could already post one after the bot's run), and the lookup only
        makes such a run stick for later runs on the same commit. Pinning
        this to the review workflow would need a marker the bot sets and
        that a workflow author could copy, so it would not change that.
        One page of 100 is enough for one check name on one commit, and a
        larger `total_count` is logged rather than paginated.

        Returns `None` on any failure so the caller can fall back to its
        pre-#979 behavior, and logs a warning saying why: a token without
        read access to check runs would otherwise make this fix a silent
        no-op on every run. Never raises. That includes transport errors
        and `RetryExhaustedError` after persistent 429/5xx responses, which
        `self.client.request` raises rather than returns.
        """
        c = self.config

        def _fail(reason: str) -> None:
            self._errors.append(f"list_check_run_conclusions: {reason}")
            _log.warning(
                "policy-gate: could not list existing %r check runs on %s (%s)",
                name, head_sha, reason,
            )

        try:
            resp = self.client.request(
                "GET",
                f"/repos/{c.owner}/{c.repo}/commits/{head_sha}/check-runs",
                params={"check_name": name, "filter": "all", "per_page": 100},
            )
            if resp.status_code >= 400:
                _fail(f"HTTP {resp.status_code}: {resp.text[:200]}")
                return None
            data = resp.json()
            if not isinstance(data, dict):
                _fail("unexpected response shape")
                return None
            total = int(data.get("total_count") or 0)
            runs = data.get("check_runs") or []
            if total > 100:
                _log.warning(
                    "list_check_run_conclusions: %s runs named %r on %s, only the first 100 inspected",
                    total, name, head_sha,
                )
            completed = [r for r in runs if r.get("status") == "completed"]
            ours = [r for r in completed if (r.get("app") or {}).get("slug") == "github-actions"]
            if completed and not ours:
                # A token that is a GitHub App installation token posts under a
                # different app slug, which would make this lookup a silent
                # no-op. Say so.
                _log.warning(
                    "policy-gate: %d completed %r run(s) on %s were posted by another "
                    "app and were ignored, so a prior success from this workflow's own "
                    "token would not be found",
                    len(completed), name, head_sha,
                )
            return [str(run.get("conclusion") or "") for run in ours]
        except Exception as exc:  # noqa: BLE001 -- documented fail-soft contract
            _fail(f"{type(exc).__name__}: {exc}")
            return None

    def fetch_review_comment(self, comment_id: int) -> dict[str, Any] | None:
        """Fetch a single PR review (inline) comment by its REST databaseId.

        Returns `{"login": ..., "path": ..., "body": ...}` or `None` on any
        HTTP error (appended to `self._errors`) or non-2xx response. Used by
        `feedback-command`'s context-extraction step, which needs the parent
        comment's author, file path, and rendered body to derive
        source/file/rule_id for the FeedbackEntry.
        """
        resp = self.client.request("GET", self._review_comment_url(comment_id))
        if resp.status_code >= 400:
            self._errors.append(
                f"fetch_review_comment {comment_id}: HTTP {resp.status_code}: {resp.text[:200]}"
            )
            return None
        data = resp.json() or {}
        return {
            "login": (data.get("user") or {}).get("login") or "",
            "path": data.get("path") or "",
            "body": data.get("body") or "",
        }

    def list_bot_reviews(self) -> list[dict[str, Any]]:
        """Return all reviews authored by our bot login, paginated, in
        every state (including `PENDING`) via the shared
        `_list_reviews_paginated(strict=False, states=None)` walk.

        Originally factored out of `_dismiss_stale_reviews`, which used to
        inline this same paginated `/pulls/{n}/reviews` walk; now also the
        write-side source for `ai_pr_review.slash.github_ops`'s
        classification (`dismiss_by_finding_id` needs every prior review's body, regardless
        of state, to scan for `**[F<n>]**` tokens) and verdict-recording
        (`_record_verdict`, via `select_canonical`/`merge_verdicts`) call
        sites. On a mid-pagination HTTP error, appends to `self._errors` and
        returns whatever it collected so far (partial results) -- distinct
        from `_list_prior_bot_reviews()`'s `strict=True`, empty-on-error
        contract; see `_list_reviews_paginated`'s docstring for why both
        behaviors are legitimate for their respective callers.
        """
        return self._list_reviews_paginated(strict=False, states=None)

    def _dismiss_stale_reviews(
        self,
        threads: Sequence[dict[str, Any]],
        current_review_id: int | None,
        *,
        threads_complete: bool = True,
    ) -> int:
        """Dismiss CHANGES_REQUESTED reviews from our bot whose threads are all
        resolved, but only when at least one such thread was authored by us
        (marker gate via thread-body check already applied above).

        GHSA-r6qw-75pj-xmjm: also dismiss nothing while any High/Critical
        bot finding on the PR has no clearing verdict, or when the reviews
        or threads could not be read in full (`threads_complete=False`).

        current_review_id: the review ID the current run posted (may be an APPROVE
        or COMMENT review, not necessarily CHANGES_REQUESTED). Only this exact review
        is protected from dismissal. When None, we have no knowledge of what the
        current run posted, so we leave all CR reviews intact as a safety guard.

        This correctly handles the case where the current run posts APPROVE (0
        findings): the sole remaining CHANGES_REQUESTED review is the stale one from
        the prior run and must be dismissed.
        """
        if current_review_id is None:
            # Cannot determine which CR review the current run posted (degraded path).
            # Leave all CR reviews intact rather than risk dismissing an active one.
            return 0
        if not threads_complete:
            return 0

        errors_before = len(self._errors)
        reviews = self.list_bot_reviews()
        if len(self._errors) != errors_before:
            return 0
        try:
            # A finding under an honored author waiver no longer blocks, so a stale
            # CHANGES_REQUESTED review can go. The waiver never produces an APPROVE.
            open_blockers = self._prior_blockers_from(
                reviews, threads, waivers=self._honored_waivers(reviews), waived_out=[]
            )
        except Exception as exc:  # noqa: BLE001 -- fail closed on any error
            _log.warning("github: could not read open findings, dismissing no review: %s", exc)
            return 0
        if open_blockers:
            _log.info(
                "github: %d High/Critical finding(s) still open (%s), dismissing no review",
                len(open_blockers), ", ".join(b.label for b in open_blockers),
            )
            return 0

        # Map review id -> unresolved thread count, only counting threads
        # where the comment body carries OUR inline marker. See
        # resolve_stale's matching comment (#717) for why bot_login is
        # normalized via graphql_bot_login() here.
        unresolved_by_review = count_unresolved_owned_threads(
            threads, bot_login=graphql_bot_login(self.config.bot_login)
        )

        dismissed = 0
        for review in reviews:
            if review.get("state") != "CHANGES_REQUESTED":
                continue
            rid = _safe_int(review.get("id"))
            if rid <= 0:
                continue
            if rid == current_review_id:
                continue  # never dismiss the review the current run posted
            if unresolved_by_review.get(rid, 0) > 0:
                continue
            _log.debug("github: dismissing stale review %d", rid)
            ok, status, body_snippet = self.dismiss_review(
                rid, "Superseded by a subsequent review run."
            )
            if ok:
                dismissed += 1
            else:
                _log.warning(
                    "github: failed to dismiss review %d: HTTP %d", rid, status
                )
                self._errors.append(
                    f"dismiss review {rid}: HTTP {status}: {body_snippet}"
                )
        return dismissed


def _render_review_body(
    *,
    event: PostEvent,
    findings: Sequence[Finding],
    inline_count: int,
    body_findings_text: str,
    out_of_diff_findings_text: str = "",
    carried_forward_text: str = "",
    carried_forward_count: int = 0,
    failed_agents: Sequence[str],
    usage_block: str,
    usage_warning: str,
    agent_prompt: str,
) -> str:
    """Compose the review body for GitHub's reviews API."""
    from ai_pr_review.vcs._body import severity_icon

    # The headline risk/count come from the shared compute_headline() helper
    # (vcs/_body.py) rather than being recomputed independently here — this is
    # the #622 fix. Only genuine out_of_diff findings (analyzer findings
    # outside the changed-line set, always capped to Low) are excluded; a
    # judge-downranked finding (demoted_to_body=True) counts at its true
    # severity, matching review.outcome.classify_review_outcome's decision.
    # NOTE: the review event (APPROVE / REQUEST_CHANGES) is determined by the
    # caller before this function is invoked.
    headline = compute_headline(findings, failed_agents)
    finding_total = headline.count
    risk = headline.risk
    ood_count = len(findings) - finding_total
    footer = (
        "\n\n---\n*AI Review — generated by "
        "[ai-pr-review](https://github.com/tag1consulting/ai-pr-review)*"
    )

    def _ood_section() -> str:
        if not out_of_diff_findings_text:
            return ""
        return (
            f"\n\n<details>\n<summary>{severity_icon('low')} Out-of-diff analyzer findings ({ood_count})"
            " — pre-existing issues on unchanged lines, capped to Low</summary>\n\n"
            f"{out_of_diff_findings_text}\n</details>"
        )

    def _carried_forward_section() -> str:
        # Deliberately flat, not a <details> block: a still-open finding
        # from an earlier review is exactly what issue #766 found silently
        # counted-but-invisible, so this section must never be collapsed
        # the way _ood_section() collapses lower-priority analyzer noise.
        if not carried_forward_text:
            return ""
        return (
            f"\n\n### Still open from earlier reviews ({carried_forward_count})\n"
            f"{carried_forward_text}"
        )

    def _usage_section() -> str:
        # build_usage_block prefixes usage_block with the mode-independent
        # marker (#758) -- present even when usage_block itself is "" (e.g.
        # token-usage-display: off), so every posted body carries the same
        # anchor regardless of display mode. usage_warning is always
        # appended as its own segment after it, never concatenated into
        # usage_block itself -- see protocol.py's post_findings docstring
        # for why.
        from ai_pr_review.vcs.marker import build_usage_block

        block = build_usage_block(usage_block, hidden=False)
        if usage_warning:
            return f"\n\n{block}\n\n{usage_warning}"
        return f"\n\n{block}"

    if event == "APPROVE":
        if finding_total == 0:
            body = (
                "## AI Review: Approved\n\n"
                "No findings above the confidence threshold. The changes look good."
            )
        else:
            body = (
                "## AI Review: Approved\n\n"
                f"{severity_icon(risk)} **Overall Risk:** {risk} | "
                f"**Findings:** {finding_total} ({inline_count} inline)"
            )
            # Only claim "the changes look good" when the count is actually
            # backed by something a reader can see: an inline comment
            # elsewhere on the diff, a body-level bullet below, or (#766) the
            # new carried-forward section below. Before #766 this sentence
            # rendered unconditionally, which is exactly how a carried-forward
            # thread produced a count with nothing anywhere to back it.
            # `event == "APPROVE"` here already guarantees risk is never
            # Critical/High (post_findings forces a COMMENT instead when a
            # carried-forward thread is), so the sentence stays true whenever
            # it's shown.
            if inline_count > 0 or body_findings_text or carried_forward_text:
                body += (
                    "\n\nNo Critical or High findings. The changes look good — "
                    "Medium/Low findings are informational only."
                )
            if body_findings_text:
                body += f"\n\n### Findings (informational)\n{body_findings_text}"
        body += _carried_forward_section()
        body += _ood_section()
        body += _usage_section()
        return body + (_SLASH_HELP_LINE if finding_total else "") + footer

    if event == "COMMENT" and failed_agents and finding_total == 0:
        joined = ", ".join(failed_agents)
        body = (
            "## AI Review: Incomplete\n\n"
            "No findings above the confidence threshold, but one or more agents "
            f"failed: {joined}\n\n"
            "The review may be incomplete. Please verify manually or re-run the review."
        )
        body += _carried_forward_section()
        body += _ood_section()
        body += _usage_section()
        return body + footer

    # COMMENT with findings or REQUEST_CHANGES
    body = (
        "## AI Review Findings\n\n"
        f"{severity_icon(risk)} **Overall Risk:** {risk} | "
        f"**Findings:** {finding_total} ({inline_count} inline)"
    )
    if body_findings_text:
        body += f"\n\n### Findings not attached to specific lines\n{body_findings_text}"
    elif inline_count > 0:
        body += "\n\nAll findings are attached as inline comments."
    body += _carried_forward_section()
    body += _ood_section()
    body += _usage_section()
    body += _SLASH_HELP_LINE
    body += footer
    if agent_prompt:
        body += f"\n\n{agent_prompt}"
    return body


# One-line pointer to the slash-command docs, placed before the footer. It is
# deliberately NOT part of the footer text: _canonical.py matches "generated by
# [ai-pr-review]" in it and the summary-extraction code splits on its prefix.
_SLASH_HELP_LINE = (
    "\n\nReply with a slash command to dismiss a finding. "
    f"See [the command reference]({SLASH_COMMANDS_DOC_URL})."
)


# Issue #779: appended to a fresh inline comment when find_resolved_match()
# (in post_findings, _canonical.py) determines this "new"-classified finding
# is reappearing at the exact spot a prior thread was resolved with no
# verdict command ever recorded against it -- so a human sees why an
# apparently-brand-new comment showed up for something they thought they'd
# already handled, instead of silently either dropping it (the #771/ADR 0003
# risk) or reposting with no explanation at all.
_REINCARNATION_NOTE = (
    "**Note:** a similar finding here was previously resolved without a "
    "verdict command, so it was not permanently suppressed and has "
    "reappeared on this run. Reply with `/ai-pr-review false-positive`, "
    "`wont-fix`, or `dismiss` if it should stay suppressed for good."
)


def _regression_note(old_finding_id: int | None) -> str:
    """The inline note for a finding that may have come back (#1089).

    It does not say a push happened. The match only knows that this review
    resolved a similar thread earlier, which a rescan of one commit also does.
    """
    which = f" ([F{old_finding_id}])" if old_finding_id is not None else ""
    return (
        f"**Note:** a similar finding here{which} was resolved earlier by this "
        "review, when it stopped appearing. A similar one is back on this run. "
        "Check whether an earlier fix was undone."
    )


def _build_inline_comment_body(
    f: Finding,
    *,
    finding_id: int | None = None,
    include_suggestion_fence: bool = True,
    prior_fingerprints: Sequence[str] = (),
    reincarnated: bool = False,
    regressed_note: str = "",
) -> str:
    """Render the markdown body for a GitHub inline review comment.

    Parameters
    ----------
    f:
        The finding to render: its severity, source, text, remediation and the
        location the marker records.
    finding_id:
        Optional stable per-PR ID (e.g. 3 → ``**[F3]**``).  When provided,
        the token is inserted between severity and source tag, mirroring
        the body-finding render so all findings have a consistent ID token
        regardless of whether they are anchored inline or fall to the body.
    include_suggestion_fence:
        Set `False` when re-rendering an *existing* comment in place
        (canonical-review-reuse `update`/`escalate` paths) and the matched
        thread's anchored line/range no longer exactly matches this
        finding's (a fuzzy match tolerates up to `PROXIMITY_LINES` of drift,
        or the thread is outdated) -- `PATCH` cannot move a comment's
        anchored line/range, so a mismatched ```suggestion``` fence would
        either silently fail to offer the one-click apply or offer it
        against the wrong lines. The proposed code still renders, just as a
        plain fence without the one-click affordance.
    prior_fingerprints:
        Fingerprints this same comment was previously rendered with (#720
        fix). Only ever non-empty when `_apply_thread_update` is
        re-rendering an existing comment whose fingerprint is about to
        change -- carries the superseded fingerprint(s) forward into the new
        marker so a verdict recorded against one of them can still locate
        this thread later (`_canonical._find_thread_by_fingerprint`). Empty
        for a first-time render, which keeps the marker's pre-#720 shape.
    reincarnated:
        Set `True` when this comment is reappearing at the exact fingerprint
        of a thread a human resolved with no verdict command recorded
        (issue #779). Appends `_REINCARNATION_NOTE` after the header/
        remediation text. Only ever meaningful for a first-time render (the
        `update`/`escalate` PATCH paths never set it -- there is no "new"
        classification to reincarnate from once a thread is still open and
        being matched against).
    regressed_note:
        The text from `_regression_note`, when `find_regressed_match` found a
        thread this bot resolved earlier (#1089). Appended after the
        remediation text. Only a first-time render sets it, for the same reason
        as `reincarnated`.
    """
    from ai_pr_review.vcs._body import (
        also_reported_notes,
        badge_suffix,
        detail_lines,
        format_source_tag,
        sanitize_bullet_text,
        severity_icon,
        suggestion_code,
    )
    from ai_pr_review.vcs._finding_ids import fingerprint
    from ai_pr_review.vcs.marker import build_inline_meta_marker

    icon = severity_icon(f.severity)
    tag = format_source_tag(f)
    id_token = f" **[F{finding_id}]**" if finding_id is not None else ""
    header = f"{icon} **[{f.severity}]**{id_token} {tag} {sanitize_bullet_text(f.finding)}{badge_suffix(f)}".strip()
    parts = [header]
    parts.extend(f"\n**{label}:** {text}" for label, text in detail_lines(f))
    if f.remediation:
        parts.append(f"\n**Remediation:** {sanitize_bullet_text(f.remediation)}")
    parts.extend(f"\n**Also reported by:** {note}" for note in also_reported_notes(f))
    code = suggestion_code(f)
    if code and "```" not in code:
        fence = "suggestion" if include_suggestion_fence else ""
        parts.append(f"\n```{fence}\n{code}\n```")
    if reincarnated:
        parts.append(f"\n{_REINCARNATION_NOTE}")
    if regressed_note:
        parts.append(f"\n{regressed_note}")
    body = "".join(parts)
    # Attach inline marker so resolve_stale can identify ownership later,
    # then the per-comment metadata marker (canonical-review reuse, read
    # side) carrying this finding's exact fingerprint/category/severity --
    # see vcs/marker.py's module comment for why it's appended last and
    # base64-encoded.
    body = append_inline_marker(body)
    meta_marker = build_inline_meta_marker(
        fingerprint=fingerprint(f),
        category=f.category,
        severity=f.severity,
        prior_fingerprints=prior_fingerprints,
        judge_verdict=f.judge_verdict,
        corroborated=f.corroborated,
        confidence=f.confidence,
    )
    return f"{body}\n{meta_marker}"


def _build_headline_map(
    *,
    classified: Sequence[Classified],
    render_findings: Sequence[Finding],
    actually_inline_fps: set[str],
    carried_forward: Sequence[PriorThread],
    expected_count: int,
    expected_inline: int,
) -> dict[str, tuple[str, bool]] | None:
    """Fingerprint -> `(severity, inline)` for every finding the headline
    counts (#1049), mirroring how `post_findings` builds `headline_findings`
    and `headline_inline_count`. Returns `None` when the map cannot match the
    headline's count exactly (a missing fingerprint, a collision, or an
    `out_of_diff` mismatch), so a dismissal falls back to a plain decrement.
    """
    from ai_pr_review.vcs._finding_ids import fingerprint

    entries: dict[str, tuple[str, bool]] = {}
    for f in render_findings:
        if f.out_of_diff:
            continue
        fp = fingerprint(f)
        entries[fp] = (f.severity, fp in actually_inline_fps)
    thread_bound = (
        c for c in classified
        if c.kind in ("update", "escalate")
        or (c.kind == "recurred" and c.thread is not None)
    )
    for c in thread_bound:
        if c.finding.out_of_diff:
            continue
        key = (
            c.thread.fingerprint
            if c.kind == "recurred" and c.thread is not None and c.thread.fingerprint
            else fingerprint(c.finding)
        )
        entries[key] = (c.finding.severity, True)
    for t in carried_forward:
        if not t.fingerprint:
            return None
        entries[t.fingerprint] = (t.severity or "Low", True)
    inline_total = sum(1 for _sev, is_inline in entries.values() if is_inline)
    if len(entries) != expected_count or inline_total != expected_inline:
        return None
    return entries


def _carried_forward_finding(thread: PriorThread) -> Finding:
    """Minimal `Finding` stand-in for an open owned thread this run's
    classification pass never matched (neither suppressed, recurred,
    updated, nor escalated) -- fed only to `compute_headline` (via
    `_render_review_body`) so the rendered headline ("Findings: N") counts
    the PR's currently-active findings, not just this run's diff. Never
    rendered as an actual finding of its own; `thread.severity`/`category`
    default to `"Low"`/`"other"` when unrecoverable (legacy thread, no
    metadata marker) -- an undercount is the safer failure than inventing a
    severity that was never actually observed.
    """
    return Finding(
        severity=cast("Any", thread.severity or "Low"),
        confidence=0,
        finding="(carried forward from a still-open thread)",
        category=cast("Any", thread.category or "other"),
        file=thread.path,
        line=thread.line,
    )


def _build_inline_comment_payload(
    f: Finding,
    *,
    eligible_new: set[tuple[str, int]],
    eligible_context: set[tuple[str, int]],
    enable_suggestions: bool,
    finding_id: int | None = None,
    reincarnated: bool = False,
    regressed_note: str = "",
) -> dict[str, Any] | None:
    """Return a GitHub reviews-API inline-comment dict, or None if ineligible.

    Eligibility logic delegated to ai_pr_review.vcs._inline so all providers
    share identical diff-anchor / suggestion-range / fence-escape rules.
    `reincarnated` is passed straight through to `_build_inline_comment_body`
    -- see its docstring (issue #779).
    """
    if not is_inline_eligible(f, eligible_new):
        return None

    body = _build_inline_comment_body(
        f, finding_id=finding_id, reincarnated=reincarnated, regressed_note=regressed_note
    )
    payload: dict[str, Any] = {"path": f.file, "line": f.line, "body": body}

    if (
        enable_suggestions
        and is_suggestion_safe(f)
        and is_suggestion_range_valid(f, eligible_context=eligible_context)
        and f.start_line is not None
    ):
        payload["start_line"] = f.start_line

    return payload


