"""GitHub slash-command HTTP/GraphQL orchestration — the calling half of
`ai_pr_review.slash.github_orchestration` (issue #849 split).

Split out of `github_orchestration.py` (~1,600 lines pre-split, itself
renamed from `dismiss.py` in #833) once that module's own docstring
started listing #849 as unfinished business: the module mixed two
genuinely different concerns that happened to share one file --

- `github_orchestration.py` (kept): pure F-ID/body classification, reply-text
  templates, and the thin CLI-adjacent helpers that need no HTTP mocking to
  test (`tests/python/slash/test_github_orchestration.py` /
  `test_github_orchestration_cli_helpers.py`).
- `github_ops.py` (this module): everything that needs network I/O -- most of
  it a `GitHubProvider` HTTP/GraphQL call to resolve threads, dismiss or
  approve reviews, record verdict markers, or fetch a parent comment, plus
  `persist_verdict`'s feedback-store call (`feedback/store.py`'s
  `GitBranchStore`, no `GitHubProvider` involved) -- tested via the
  `RecordingClient`/`TapeRecorder` HTTP-mock harness in
  `tests/python/vcs/test_github_orchestration_http.py` /
  `test_github_orchestration_verdicts.py`.

This module imports classification primitives from
`ai_pr_review.slash.github_orchestration` (one-directional: this module
depends on that one, never the reverse) -- see that module's docstring for
why the dependency runs this way rather than the other, and why both halves
stayed under `ai_pr_review.slash` rather than moving into `ai_pr_review.vcs`
despite the HTTP-mocked tests living in `tests/python/vcs/`.

GitHub-only: GitLab and Bitbucket have no F-ID / id-map system.
"""

from __future__ import annotations

import html
import logging
import os as _os
import re
import sys as _sys
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final

import httpx

from ai_pr_review.config import _int_env
from ai_pr_review.findings.scope import is_analyzer_source
from ai_pr_review.slash.github_orchestration import (
    FeedbackContext,
    FindingLocation,
    bodies_newest_first,
    classify_finding,
    context_from_body_finding_id,
    list_active_body_ids,
    parse_inline_comment_header,
)
from ai_pr_review.vcs._finding_ids import _ID_RE, fingerprint_for_finding_id
from ai_pr_review.vcs._permission import author_verdict_role_allows, normalize_author_verdict_role
from ai_pr_review.vcs._stale import is_owned_by_us
from ai_pr_review.vcs._thread import (
    count_unresolved_owned_threads,
)
from ai_pr_review.vcs._thread import (
    first_comment_author_login as _first_comment_author_login,
)
from ai_pr_review.vcs._thread import (
    first_comment_body as _first_comment_body,
)
from ai_pr_review.vcs._thread import (
    first_comment_id as _first_comment_id,
)
from ai_pr_review.vcs._thread import (
    first_comment_review_id as _thread_review_id,
)
from ai_pr_review.vcs._waivers import (
    Waiver,
    clean_reason,
    merge_waivers,
    reason_problem,
    upsert_waivers_marker,
)
from ai_pr_review.vcs.marker import extract_inline_meta, extract_judge_map, upsert_verdicts_marker

if TYPE_CHECKING:
    from ai_pr_review.slash.parser import SlashCommand
    from ai_pr_review.vcs.github import GitHubProvider

_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Relocated from github_orchestration.py (issue #854, follow-up to #849): each
# of these had zero remaining callers in that module after the #849 split --
# every call site was already here. Pure moves, no behavior change.
# ---------------------------------------------------------------------------

_BOT_LOGIN: Final[str] = "github-actions[bot]"

# "fixed" reply wording — see SlashCommand.is_feedback_command's docstring for
# why "fixed" is neither a feedback-store verdict nor auto-approving, unlike
# dismiss/false-positive/wont-fix.
_FIXED_NO_APPROVE_NOTE = (
    " The review will re-run on the new commit, so findings are not "
    "auto-approved for a `fixed` claim."
)

# Issue #775: a verdict (dismiss/false-positive/wont-fix) on a static-analyzer
# finding is scoped to that exact fingerprint (file + line + code) -- it can
# never stop the same analyzer pattern from recurring in a different file,
# since analyzer findings never pass through an LLM-agent prompt and the
# learning-loop store is advisory-only for agents (feedback/inject.py). The
# only durable suppression mechanism for analyzer findings is a repo-level
# suppressions.json rule. Appended only when `is_analyzer_source` matches the
# finding's source -- LLM-agent findings already benefit from the soft
# suppression the learning-loop's <repo-feedback> injection provides, so this
# note would be misleading there and is deliberately left off.
_ANALYZER_SUPPRESSION_HINT = (
    " This dismissal applies to this exact occurrence only. If this analyzer "
    "keeps flagging the same pattern in other files, add a rule to "
    "`.github/ai-pr-review/suppressions.json` (see docs/suppression.md)."
)


@dataclass(frozen=True)
class DismissResult:
    """Outcome of a dismiss/false-positive/wont-fix orchestration call."""

    reply: str
    thread_resolved: bool = False
    review_dismissed: bool = False
    pr_approved: bool = False
    feedback_source: str = ""
    feedback_file: str = ""
    feedback_rule_id: str = ""
    # The F<n> this verdict is for, when known. Threaded into the feedback-
    # store entry's dedup key (see feedback/store.py's _dedup_key) -- without
    # it, dismissing two DIFFERENT findings that share command/source/file
    # within the dedup window would collide on the same key and the second
    # one would be silently dropped as a false-positive "duplicate". Always
    # known on the top-level (dismiss_by_finding_id) path, since the caller
    # supplies finding_id directly; on the inline-reply
    # (dismiss_inline_reply) path it comes from the `**[F<n>]**` token this
    # bot embeds in every inline comment it posts (present for effectively
    # every real finding since F-ids were extended to inline findings), so
    # this is empty only for a legacy inline comment posted before that.
    feedback_finding_id: int | None = None
    # True only for a dismiss/false-positive/wont-fix verdict that actually
    # took effect (BODY or INLINE) -- never for `fixed` (not a maintainer
    # verdict on validity) or UNKNOWN (nothing to record). This is the caller's
    # single signal for whether to persist a feedback-store entry -- see
    # persist_verdict below. Kept distinct from feedback_source/feedback_file
    # being non-empty because those are also (ab)used as BODY-vs-INLINE
    # classification signals elsewhere; this field exists so that
    # distinction never has to double as "should we write".
    feedback_eligible: bool = False
    # True when the command was refused because the actor is the pull request
    # author (or the author could not be read). Nothing was changed, and
    # `feedback_eligible` stays False.
    verdict_refused: bool = False
    # The `AI_AUTHOR_VERDICT_ROLE` setting ("maintain" or "admin") when the actor is the pull
    # request author and the author exception let the command through. Empty otherwise.
    author_exception: str = ""
    # Judge-pass state for the feedback-store entry's `extras` (judge-verdict
    # instrumentation, #841): read back from the inline comment's own
    # metadata marker (`vcs.marker.extract_inline_meta`) for an INLINE
    # finding, or from the review body's sibling judge-map marker
    # (`vcs.marker.extract_judge_map`, via `_judge_data_for_finding_id`) for a
    # BODY finding -- either way, since this CLI process has no access to the
    # original in-memory `Finding`. Default (None/False/None) when the
    # fingerprint can't be resolved, the finding predates this feature, or it
    # never went through the judge pass at all.
    feedback_judge_verdict: str | None = None
    feedback_corroborated: bool = False
    feedback_confidence: int | None = None
    # True whenever this call resolved/dismissed/recorded/approved something
    # real -- drives the done/confused reaction. Explicit rather than derived
    # from the fields above (issue #769): a successful BODY `fixed` sets none
    # of feedback_source/feedback_file/thread_resolved/review_dismissed/
    # pr_approved (there's no thread to resolve for a body-level finding), so
    # a derived expression reacted "confused" to a command that fully
    # succeeded.
    acted: bool = False
    active_body_ids: tuple[int, ...] = ()
    errors: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class InlineFeedbackContext:
    """Result of `_inline_feedback_context` -- an INLINE finding's
    feedback-store context, resolved from its own comment body.

    A named dataclass rather than a positional tuple specifically because
    `corroborated: bool` and `confidence: int | None` sit adjacent to each
    other: `bool` is a subtype of `int` in Python's type system, so a
    positional swap between them would type-check cleanly and only surface
    as bad data in the feedback store. Matches this module's existing
    convention (`DismissResult`) for exactly this reason.
    """

    eligible: bool
    source: str
    rule_id: str
    finding_id: int | None
    judge_verdict: str | None
    corroborated: bool
    confidence: int | None


def _thread_by_comment_id(
    threads: Sequence[dict[str, Any]], comment_id: int
) -> dict[str, Any] | None:
    """Find the thread containing a comment with the given REST databaseId.

    Matches on `comments.nodes[].databaseId == parent_comment_id`. A
    reply-to-a-reply's parent may not be the thread's first comment, so all
    comments in the thread are checked, not just `_first_comment`.
    """
    for t in threads:
        comments = ((t.get("comments") or {}).get("nodes")) or []
        if any(c.get("databaseId") == comment_id for c in comments):
            return t
    return None


def _not_found_reply(actor: str, finding_id: int, had_errors: bool) -> str:
    """Reply text for 'could not locate F<n>' — distinguishes a genuine miss
    from a failed lookup (partial/empty data from an errored sub-call), so the
    reply never asserts "not found" when the truth is "couldn't check"."""
    if had_errors:
        return (
            f"@{actor} could not complete the lookup for **F{finding_id}** "
            "due to an API error; see errors."
        )
    return f"@{actor} could not find finding **F{finding_id}** on this pull request."


def _sha_citation(commit_sha: str) -> str:
    """Render " in <sha>" for the reply, or "" if no SHA was supplied.

    Emitted bare (no backticks/code-span) so GitHub auto-links the SHA to its
    commit. The SHA is never validated against the repo -- an unknown or
    mistyped SHA simply renders as plain text; it plays no role in thread
    resolution or dismissal, both of which are driven by the finding ID or
    comment ID alone.
    """
    return f" in {commit_sha}" if commit_sha else ""


def _judge_data_for_finding_id(
    bodies: Sequence[str], finding_id: int
) -> tuple[str | None, bool, int | None]:
    """Recover a BODY-level finding's judge-pass state (judge-verdict
    instrumentation, #841), or (None, False, None) if unavailable.

    Mirrors `github_orchestration._scan_body_bullets_one`'s reverse-lookup
    pattern: resolve the fingerprint first, then scan `bodies` (already
    newest-first) for the first judge-map marker (`vcs.marker.extract_judge_map`)
    carrying an entry for that fingerprint. Returns the defaults whenever the
    fingerprint can't be resolved, no body carries a judge-map entry for it
    (the finding predates this feature, or never went through the judge
    pass), or the entry fails validation inside `extract_judge_map` itself.
    """
    fp = fingerprint_for_finding_id(bodies, finding_id)
    if fp is None:
        return None, False, None
    for body in bodies:
        entry = extract_judge_map(body).get(fp)
        if entry is not None:
            jv = entry.get("jv")
            conf = entry.get("conf")
            return (
                jv if isinstance(jv, str) else None,
                entry.get("corr") is True,
                conf if isinstance(conf, int) else None,
            )
    return None, False, None


def _inline_feedback_context(
    body: str, *, resolved: bool, command: str
) -> InlineFeedbackContext:
    """Compute an `InlineFeedbackContext` for an INLINE finding's
    feedback-store entry.

    Shared by `dismiss_by_finding_id`'s INLINE branch (top-level comment
    naming an inline F<n>) and `dismiss_inline_reply` (reply on the inline
    thread itself) -- both had near-identical logic here before this was
    extracted. `file` isn't returned: it's a trivial `target_thread.get(
    "path")` each caller already has in hand and reads directly.

    Eligible whenever the thread actually resolved and the command is a real
    verdict (never `fixed` -- not a maintainer verdict on validity), even if
    the header fails to parse a source tag -- `file` alone is still useful
    context to the caller, matching `context_from_parent_comment`'s same
    fallback.

    `finding_id` comes from the `**[F<n>]**` token this bot embeds in every
    inline comment it posts (issue #769's dedup-key fix: without a real id
    here, two DIFFERENT findings dismissed within the feedback store's dedup
    window would collide on the same key and the second would be silently
    dropped -- see `feedback/store.py`'s `_dedup_key`).

    `judge_verdict`/`corroborated`/`confidence` (judge-verdict instrumentation):
    read from the comment's own metadata marker via
    `ai_pr_review.vcs.marker.extract_inline_meta`, the same marker
    `classified`/`finding_id` above are recovered from -- no extra API call.
    All three fall back to `None`/`False`/`None` when the marker is absent,
    predates this feature, or the finding never went through the judge pass.
    """
    if not (resolved and command != "fixed"):
        return InlineFeedbackContext(
            eligible=False, source="", rule_id="", finding_id=None,
            judge_verdict=None, corroborated=False, confidence=None,
        )
    classified = parse_inline_comment_header(body)
    finding_id_match = _ID_RE.search(body)
    finding_id = int(finding_id_match.group(1)) if finding_id_match is not None else None
    meta = extract_inline_meta(body)
    judge_verdict = meta.judge_verdict if meta is not None else None
    corroborated = meta.corroborated if meta is not None else False
    confidence = meta.confidence if meta is not None else None
    return InlineFeedbackContext(
        eligible=True,
        source=classified.source,
        rule_id=classified.rule_id,
        finding_id=finding_id,
        judge_verdict=judge_verdict,
        corroborated=corroborated,
        confidence=confidence,
    )


_UNSAVED_VERDICT_NOTE = (
    " The verdict could not be saved (see the run log), so the finding may still block approval."
)


@dataclass
class _VerdictCtx:
    """Carries the author exception from `_verdict_refusal` up to the public entry point."""

    author_exception: str = ""
    # The author waiver this command records, when the finding blocks (High or Critical).
    waiver: Waiver | None = None


_AUTHOR_EXCEPTION_NOTE = (
    "\n\n_The pull request author ran this under the `author-verdict-role` setting ({setting}). "
    "A High or Critical finding is recorded as an author waiver, not as a verdict, so the review "
    "check can pass but the bot will not approve this pull request. Another user with write "
    "access can clear it with a verdict._"
)

_UNSAVED_WAIVER_NOTE = (
    " The waiver could not be saved, so the finding still blocks. See the run log and try again."
)
_AUTHOR_NO_BLOCK_NOTE = (
    " This finding does not block the review, so no waiver was needed and nothing was recorded."
)


def _check_author_fix(
    provider: GitHubProvider, finding_id: int, *, actor: str, commit_sha: str, errors_before: int
) -> tuple[str, DismissResult | None]:
    """Verify an author's `fixed <sha>` against the pull request. Returns `(full_sha, refusal)`.

    The bot never checked the SHA for other users. For the author it must name a commit of this
    pull request, pushed after the last review that listed the finding, that changes the
    finding's file. Runs before anything changes.
    """
    from ai_pr_review.vcs._canonical import fingerprint_location

    def refuse(why: str) -> tuple[str, DismissResult]:
        return "", DismissResult(
            reply=f"@{actor} the pull request author's `fixed` {why}. Nothing was changed.",
            verdict_refused=True,
            errors=tuple(provider._errors[errors_before:]),
        )

    mark = len(provider._errors)
    reviews = provider.list_bot_reviews()
    if len(provider._errors) != mark:
        return refuse("could not be checked, the earlier reviews could not be read")
    bodies = [str(r.get("body") or "") for r in reviews]
    fp = fingerprint_for_finding_id(bodies, finding_id)
    if not fp:
        return refuse("could not be checked, the finding was not found in the earlier reviews")
    path = fingerprint_location(fp)[0]
    reported = None
    if fp:
        for r in sorted(reviews, key=lambda r: int(r["id"]) if isinstance(r.get("id"), int) else 0, reverse=True):
            if fp in str(r.get("body") or "") and isinstance(r.get("commit_id"), str):
                reported = r["commit_id"]
                break
    full, why = provider.verify_fix_commit(commit_sha, path=path, reported_commit=reported)
    return (full, None) if not why else refuse(why)


def _plan_author_waiver(
    provider: GitHubProvider,
    finding_id: int,
    *,
    actor: str,
    command: str,
    reason: str,
    commit_sha: str,
    errors_before: int,
) -> tuple[Waiver | None, DismissResult | None]:
    """The waiver an author command records, or a refusal. Runs before anything changes.

    Only a finding that blocks (High or Critical, no clearing verdict) needs a waiver. A High or
    Critical waiver needs a written reason, and for `fixed` the full commit SHA (decision 6).
    Any read failure refuses, so a command never half-applies.
    """
    mark = len(provider._errors)
    try:
        reviews = provider.list_bot_reviews()
        threads = provider.fetch_review_threads()
        failed = len(provider._errors) != mark
        blockers = () if failed else provider._prior_blockers_from(reviews, threads)
    except Exception as exc:  # noqa: BLE001 -- fail closed
        _log.warning("dismiss: could not read earlier findings for a waiver: %s", exc, exc_info=True)
        failed, blockers = True, ()
    if failed:
        return None, DismissResult(
            reply=(
                f"@{actor} could not read the earlier findings right now, so nothing was changed. "
                "Run the command again."
            ),
            verdict_refused=True,
            errors=tuple(provider._errors[errors_before:]),
        )
    blocker = next((b for b in blockers if b.finding_id == finding_id), None)
    if blocker is None:
        return None, None
    cleaned = clean_reason(html.unescape(reason))
    problem = reason_problem(blocker.severity, command, cleaned, commit_sha)
    if not problem and not blocker.fingerprint:
        problem = "this finding has no stable fingerprint, so a waiver cannot be recorded"
    if problem:
        return None, DismissResult(
            reply=f"@{actor} {problem}. Nothing was changed.",
            verdict_refused=True,
            errors=tuple(provider._errors[errors_before:]),
        )
    waiver = Waiver(
        fingerprint=str(blocker.fingerprint), actor=actor, command=command,
        severity=blocker.severity, reason=cleaned,
        sha=commit_sha if command == "fixed" else "", finding_id=finding_id,
    )
    return waiver, None


def _record_waiver(provider: GitHubProvider, waiver: Waiver) -> bool:
    """Best-effort: patch the canonical review's waivers marker. `False` when it was not saved."""
    from ai_pr_review.vcs._canonical import select_canonical

    try:
        reviews = provider.list_bot_reviews()
        canonical = select_canonical(reviews)
        if canonical is None:
            _warn_verdict_failure("skipping waiver: no canonical review with a non-empty body")
            return False
        waivers = merge_waivers(reviews)
        waivers[waiver.fingerprint] = waiver
        ok, status, snippet = provider.update_review_body(
            canonical.review_id, upsert_waivers_marker(canonical.body, waivers)
        )
    except httpx.HTTPError as exc:
        _warn_verdict_failure(f"failed to record the waiver: {exc!r}")
        return False
    if not ok:
        _warn_verdict_failure(f"failed to record the waiver: HTTP {status}: {snippet}")
    return ok


def _verdict_refusal(
    provider: GitHubProvider,
    actor: str,
    errors_before: int,
    author_verdict_role: str = "none",
    ctx: _VerdictCtx | None = None,
) -> DismissResult | None:
    """A refusal result when the actor may not write a verdict, else `None`.

    A verdict in the review marker clears a blocking finding on every later run
    (`CLEARING_VERDICTS`), and the marker keeps no actor, so the check runs before
    the command changes anything. The pull request author cannot clear a finding on
    their own pull request, and an unreadable author fails closed. Nothing changes:
    no thread is resolved, no review is dismissed, no verdict and no feedback entry
    is written.

    Opt-in exception: when `author_verdict_role` is `maintain` or `admin` and the author's
    repository role meets it (the collaborator API `role_name`, see `vcs/_permission.py`),
    the command may go on. The role is read fresh. A custom role, an unreadable role and
    any API error all refuse. The exception never reaches the approve step, which has its
    own author check.
    """
    author = provider.get_pr_author()
    if author is not None and actor.casefold() != author.casefold():
        return None
    setting = normalize_author_verdict_role(author_verdict_role)
    if author is None:
        reply = (
            f"@{actor} could not read the pull request author right now, so nothing was "
            "changed. Run the command again."
        )
    elif setting != "none":
        permission, role_name = provider.get_collaborator_role(actor)
        if author_verdict_role_allows(setting, permission, role_name):
            if ctx is not None:
                ctx.author_exception = setting
            return None
        reply = (
            f"@{actor} the pull request author cannot clear a finding on their own pull "
            f"request unless their repository role meets the `author-verdict-role` setting "
            f"({setting}). Your role is `{role_name or permission or 'unknown'}`, so nothing "
            "was changed. Another user with write access must run this command."
        )
    else:
        reply = (
            f"@{actor} the pull request author cannot clear a finding on their own pull "
            "request, so nothing was changed. Another user with write access must run this command."
        )
    return DismissResult(
        reply=reply, verdict_refused=True, errors=tuple(provider._errors[errors_before:])
    )


def _with_author_exception(result: DismissResult, ctx: _VerdictCtx) -> DismissResult:
    """Mark a result that went through the author exception, and say so in the reply.

    The author exception never writes a verdict and never writes a feedback entry. A
    verdict in the marker clears a blocker on every later run, and a clean later run
    would then approve the author's own pull request. Without a verdict the finding
    stays an earlier blocker, as for a thread that someone resolved by hand.
    """
    if not ctx.author_exception or result.verdict_refused:
        return result
    return replace(
        result,
        reply=result.reply + _AUTHOR_EXCEPTION_NOTE.format(setting=ctx.author_exception),
        author_exception=ctx.author_exception,
        feedback_eligible=False,
    )


def _record_verdict(
    provider: GitHubProvider,
    reviews: Sequence[dict[str, Any]],
    fingerprint: str | None,
    verdict: str,
    *,
    resolved_comment_id: int | None = None,
) -> bool:
    """Best-effort: patch the canonical review's verdict marker.

    Returns `True` only when the verdict was written. `False` means it was
    skipped or the write failed (logged), and the caller tells the actor.

    `resolved_comment_id`, when given, is the databaseId of the inline
    comment whose thread was just resolved by this same call — if the
    canonical body's "Still open from earlier reviews" section still names
    it (via `github.strip_carried_forward_entry`), that bullet is removed in
    the same PUT so the visible text doesn't contradict the verdict marker
    it sits next to (#811: a resolved thread's own review kept reading
    "Still open" until the next full review run). `None` for a body-level
    finding, which was never rendered there in the first place.

    "Canonical" = the most recently posted bot review (highest `id`) with a
    non-empty body among `reviews`, regardless of its current state (a
    dismissed review is still fully visible and still the last thing this
    bot posted, dismissal doesn't delete or hide it). A review with an
    empty body is skipped: GitHub auto-creates one of these whenever the
    bot replies to an inline comment, and rejects any attempt to `PUT` a
    body onto it.

    Deliberately swallows every failure into a log line (and a GitHub
    Actions `::warning::` annotation when running in CI), never raising and
    never surfacing into the caller's `DismissResult.errors`. This is a new,
    additive side-channel layered onto an already-working resolve/dismiss/
    approve flow (Epic 13); a verdict-recording failure must never change
    whether a thread is reported as resolved, since it changes nothing about
    the primary outcome. The only downstream effect of a swallowed failure
    is that a future review cycle's cross-run classification (per the
    PR-comment-clutter design) won't see this verdict -- degrading to
    "treat as unmatched" for that one finding, not a correctness break.

    The `except httpx.HTTPError` below is load-bearing, not decorative:
    `provider.update_review_body` routes through `RecordingClient.request` ->
    `retry_transient`, which *raises* `RetryExhaustedError` (an `httpx.
    HTTPError` subclass) on retry exhaustion or re-raises the underlying
    transport exception outright -- it does not always hand back a tidy
    `(ok, status, snippet)` tuple the way a plain non-2xx response does. Only
    catching that tuple's `ok is False` case (as an earlier version of this
    function did) leaves a network blip free to propagate all the way out of
    `dismiss_by_finding_id`/`dismiss_inline_reply` and crash the CLI command
    -- after the thread has already been resolved on GitHub -- which is
    exactly the outcome this function's docstring promises never happens.

    Seeds the verdicts map from `merge_verdicts(reviews)` -- the union
    across every prior bot review body -- rather than only the canonical
    body's own `extract_verdicts`. Reading just the canonical body would
    silently drop every earlier verdict whenever a marker-less review (e.g.
    `GitHubProvider.submit_approval`'s human-facing "auto-approved" message,
    issue #590) becomes canonical between one verdict write and the next.
    `select_canonical` centralizes the "highest id with a non-empty body,
    any state" rule so this function and the read side
    (`ai_pr_review.vcs._canonical`, which consumes these verdicts during
    `post_findings` classification) can never disagree about which review
    is canonical.
    """
    from ai_pr_review.vcs._canonical import merge_verdicts, select_canonical

    # The reply tells the actor to see the run log, so each skip logs a cause.
    if fingerprint is None:
        _warn_verdict_failure(
            f"skipping '{verdict}' verdict: the finding has no fingerprint in the review bodies"
        )
        return False
    if not reviews:
        _warn_verdict_failure(f"skipping '{verdict}' verdict: no bot review to write it to")
        return False
    canonical = select_canonical(reviews)
    if canonical is None:
        # Every review's body is empty (e.g. the bot has only ever posted
        # reply-created reviews on this PR so far). Warn rather than
        # returning silently: this function's own docstring promises every
        # failure surfaces as a log line, and a caller regressing the
        # invariant that a non-None fingerprint implies at least one
        # non-empty review body would otherwise drop a verdict with zero
        # trace anywhere, reproducing the exact bug class this side channel
        # exists to prevent.
        _warn_verdict_failure(
            f"skipping '{verdict}' verdict: no canonical review with a "
            f"non-empty body among {len(reviews)} review(s)"
        )
        return False
    canonical_id = canonical.review_id
    verdicts = merge_verdicts(reviews)
    verdicts[fingerprint] = verdict
    new_body = upsert_verdicts_marker(canonical.body, verdicts)
    from ai_pr_review.vcs.github import (
        adjust_headline_after_dismissal,
        carried_forward_entry_severity,
        recompute_headline_after_dismissal,
        strip_carried_forward_entry,
    )
    from ai_pr_review.vcs.marker import extract_headline_map

    # #1049: the headline counts the finding, so it must follow it. With a
    # headline-map marker the headline is recomputed exactly (a no-op when
    # the fingerprint is not in the map). Without one (a review posted
    # before the marker existed, or one too large to carry it) the
    # carried-forward bullet gives a plain decrement. The two never mix, so
    # a stale map cannot undo a decrement on the next dismissal.
    has_headline_map = extract_headline_map(new_body) is not None
    new_body = recompute_headline_after_dismissal(new_body, fingerprint)
    if resolved_comment_id is not None:
        dismissed_severity = carried_forward_entry_severity(
            new_body, resolved_comment_id
        )
        new_body = strip_carried_forward_entry(new_body, resolved_comment_id)
        if dismissed_severity is not None and not has_headline_map:
            new_body = adjust_headline_after_dismissal(new_body, dismissed_severity)
    try:
        ok, status, snippet = provider.update_review_body(canonical_id, new_body)
    except httpx.HTTPError as exc:
        _warn_verdict_failure(
            f"failed to record '{verdict}' verdict on review {canonical_id}: {exc!r}"
        )
        return False
    if ok:
        return True
    _warn_verdict_failure(
        f"failed to record '{verdict}' verdict on review {canonical_id}: "
        f"HTTP {status}: {snippet}"
    )
    return False


def _warn_verdict_failure(message: str) -> None:
    """Emit the verdict-recording-failure annotation to stderr, never stdout.

    `dismiss`/`dismiss-inline` (ai_pr_review/cli.py) print the human-facing
    reply to stdout, which the calling workflow captures verbatim
    (`reply=$(ai-pr-review ...)`, `.github/workflows/slash-commands.yml`)
    and posts as the PR comment. A `print()` to stdout here would land this
    `::warning::` annotation inside that posted comment instead of the
    Actions log — confirmed live: an early version of this function did
    exactly that, and a user's `/ai-pr-review dismiss F<n>` reply arrived
    with a raw HTTP-422 warning line glued onto the front of it. Every other
    `::warning::`/`::notice::` annotation in cli.py already goes to stderr
    via `click.echo(..., err=True)`; this matches that contract.
    """
    if _os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning::ai-pr-review: {message}", file=_sys.stderr, flush=True)
    _log.warning("dismiss: %s", message)


def _dismiss_if_all_resolved(
    provider: GitHubProvider,
    threads: Sequence[dict[str, Any]],
    target_review_id: int,
    *,
    dismiss_message: str,
    threads_failed: bool,
) -> tuple[bool, list[str]]:
    """Dismiss target_review_id iff none of its own threads remain unresolved
    AND the review is currently `CHANGES_REQUESTED`.

    `threads_failed` is True when the thread fetch stopped part way, so `threads`
    can miss an unresolved thread on a later page. The review is then not
    dismissed: a dismissed `CHANGES_REQUESTED` review no longer blocks a merge.
    The fetch already logged its error in `provider._errors`, which the callers
    report, so this returns no error of its own.

    The state check (issue #562) matches the earlier inline workflow job's
    `if review_state != CHANGES_REQUESTED: skip` guard, ported here rather
    than at either call site so both `dismiss_by_finding_id` (story 13-2) and
    `dismiss_inline_reply` (story 13-3) get the fix from one place. Without
    it, resolving the last unresolved thread on an already-`DISMISSED` (or
    `APPROVED`/`COMMENTED`) review attempts a dismiss PUT GitHub correctly
    rejects — not silently swallowed since story 13-3 (`DismissResult.errors`
    surfaces it), but still a wasted API call for a case that should be a
    clean no-op. A state-fetch failure fails closed: skip the dismiss and
    surface an error, rather than guessing and risking a wrongful dismiss
    attempt on unverifiable state.

    Count scope is always per-review (databaseId == target_review_id), never
    PR-wide, per the canonical semantics chosen in Epic 13's design (the 4
    earlier inline workflow copies disagreed on this).

    Deliberately passes `bot_login=None` to `is_owned_by_us` (author-login
    check skipped, marker is the sole gate) for GraphQL-sourced author logins
    specifically. This differs from `resolve_stale`/`_dismiss_stale_reviews`/
    `_load_prior_state`'s `parse_prior_thread` call, which pass
    `graphql_bot_login(self.config.bot_login)` — the REST-style
    "github-actions[bot]" constant with the "[bot]" suffix stripped — against
    the same GraphQL-sourced author field (issue #717, confirmed live: the
    format difference between GraphQL's and REST's bot-login string is a
    settled fact, not a hypothesis — see `graphql_bot_login()`'s own
    docstring in `_stale.py`). Choosing `None` here is still correct given
    that: unlike those three call sites, this function does not need the
    extra defense-in-depth signal to be safe, because a spoofed thread
    carries the attacker's own `pullRequestReview.databaseId`, so at most it
    could trigger dismissal of the attacker's own review, not ours. This is a
    genuine, intentional inconsistency between the two groups of call sites
    (not a bug in either), and `test_dismiss_inline_reply_graphql_style_author_still_owned`
    (`tests/python/vcs/test_github_orchestration_http.py`) pins it: it fails on purpose
    if `None` is ever swapped for a real `bot_login` here without that
    tradeoff being re-examined first.
    """
    errors: list[str] = []
    if threads_failed:
        return False, errors
    counts = count_unresolved_owned_threads(threads, bot_login=None)
    if counts.get(target_review_id, 0) > 0:
        return False, errors

    state = provider.get_review_state(target_review_id)
    if state is None:
        errors.append(f"get_review_state {target_review_id}: could not verify review state, skipping dismiss")
        return False, errors
    if state != "CHANGES_REQUESTED":
        # Not an error: the review is already dismissed/approved/commented,
        # so there is nothing to do. Silent, matching the earlier inline workflow guard this
        # ports — a skip here is the correct, expected outcome.
        return False, errors

    # GHSA-r6qw-75pj-xmjm: no unresolved thread does not mean no open blocker.
    # The PR author can resolve a Critical's thread in the GitHub UI, and a
    # verdict on some other finding would then dismiss the review with that
    # Critical uncleared. Read the same blockers the approve step reads and
    # leave the review as it is while any is open. An unreadable list leaves
    # it too, so a dismissed review never hides an open blocker. The review
    # stays CHANGES_REQUESTED, which is the safe state.
    list_errors_before = len(provider._errors)
    reviews = provider.list_bot_reviews()
    blocker_note = _open_blockers_note(
        provider, reviews, threads,
        list_failed=len(provider._errors) != list_errors_before, threads_failed=False,
        waivers_count=True,
    )
    if blocker_note:
        _log.warning("dismiss: review %s left as it is:%s", target_review_id, blocker_note)
        return False, errors

    ok, status, body_snippet = provider.dismiss_review(target_review_id, dismiss_message)
    if not ok:
        errors.append(f"dismiss review {target_review_id}: HTTP {status}: {body_snippet}")
        return False, errors
    # No blocker is open PR-wide, so an earlier review that kept CHANGES_REQUESTED
    # only because another finding was open is clear now. Leaving it would keep a
    # merge block with nothing behind it.
    errors.extend(
        _dismiss_other_clear_reviews(
            provider, reviews, threads, skip_id=target_review_id, dismiss_message=dismiss_message
        )
    )
    return True, errors


def _dismiss_other_clear_reviews(
    provider: GitHubProvider,
    reviews: Sequence[dict[str, Any]],
    threads: Sequence[dict[str, Any]],
    *,
    skip_id: int | None,
    dismiss_message: str,
) -> list[str]:
    """Dismiss every bot `CHANGES_REQUESTED` review that has no unresolved thread.

    The caller has already checked that no High or Critical finding is open
    PR-wide. The state of each review is read again right before its dismissal,
    so a review that a concurrent run already changed is left alone. A failure
    is returned as an error and stops the sweep.
    """
    errors: list[str] = []
    unresolved = count_unresolved_owned_threads(threads, bot_login=None)
    for r in reviews:
        rid = r.get("id")
        if rid is None or r.get("state") != "CHANGES_REQUESTED":
            continue
        rid = int(rid)
        if rid == skip_id or unresolved.get(rid, 0) > 0:
            continue
        state = provider.get_review_state(rid)
        if state is None:
            errors.append(f"get_review_state {rid}: could not verify review state, skipping dismiss")
            return errors
        if state != "CHANGES_REQUESTED":
            continue
        ok, status, body_snippet = provider.dismiss_review(rid, dismiss_message)
        if not ok:
            errors.append(f"dismiss review {rid}: HTTP {status}: {body_snippet}")
            return errors
    return errors


def _dismiss_all_clear_reviews(
    provider: GitHubProvider,
    *,
    dismiss_message: str,
) -> list[str]:
    """Dismiss every clear bot review once no blocker is open PR-wide.

    Used after a verdict on a finding that has no thread (a body-level finding),
    where no review is the target. With no `CHANGES_REQUESTED` bot review there
    is nothing to do and no thread is read. A failed thread read or an open
    blocker leaves every review as it is.
    """
    list_errors_before = len(provider._errors)
    reviews = provider.list_bot_reviews()
    list_failed = len(provider._errors) != list_errors_before
    if not any(r.get("state") == "CHANGES_REQUESTED" for r in reviews):
        return []
    mark = len(provider._errors)
    threads = provider.fetch_review_threads()
    if len(provider._errors) != mark:
        return []
    blocker_note = _open_blockers_note(
        provider, reviews, threads, list_failed=list_failed, threads_failed=False,
        waivers_count=True,
    )
    if blocker_note:
        _log.warning("dismiss: reviews left as they are:%s", blocker_note)
        return []
    return _dismiss_other_clear_reviews(
        provider, reviews, threads, skip_id=None, dismiss_message=dismiss_message
    )


_SELF_APPROVE_NOTE = (
    " The pull request author cannot approve their own pull request, so the PR was not approved."
)
_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")
_HEAD_MOVED_NOTE = (
    " The pull request changed after the last review, so the PR was not approved."
    " Run a new review first."
)
_UNREVIEWED_FILES_NOTE = (
    " The last review did not read some changed text files, so the PR was not approved."
    " Run a new review first."
)
_BLOCKERS_UNREADABLE_NOTE = (
    " The earlier findings could not be read, so the PR was not approved."
)


def _open_blockers_note(
    provider: GitHubProvider,
    reviews: Sequence[dict[str, Any]],
    threads: Sequence[dict[str, Any]],
    *,
    list_failed: bool,
    threads_failed: bool,
    waivers_count: bool = False,
) -> str:
    """A reply note when an earlier High or Critical finding still blocks
    approval, else "". Fails closed: a failed or partial review list or thread
    fetch, or any error while reading the blockers, returns the unreadable note.
    Both fetches keep what they read before an error, so a failure can hide a
    blocker."""
    if list_failed or threads_failed:
        return _BLOCKERS_UNREADABLE_NOTE
    try:
        # `waivers_count` is for the steps that only dismiss a stale CHANGES_REQUESTED review. The
        # approve step never sets it, so an author waiver keeps blocking APPROVE.
        blockers = provider._prior_blockers_from(
            reviews, threads,
            waivers=provider._honored_waivers(reviews) if waivers_count else None,
            waived_out=[] if waivers_count else None,
        )
    except Exception as exc:  # noqa: BLE001 -- fail closed on any error
        _log.warning("dismiss: could not read earlier findings, so approve is refused: %s", exc)
        return _BLOCKERS_UNREADABLE_NOTE
    if not blockers:
        return ""
    labels = ", ".join(f"{b.label} ({b.severity})" for b in blockers)
    return (
        f" Earlier High or Critical findings are still open ({labels}), "
        "so the PR was not approved. Only a verdict clears one."
    )


def _unreviewed_files_note(reviews: Sequence[dict[str, Any]]) -> str:
    """A reply note when the newest bot review says the run did not read some
    changed text files (or whose body was truncated, so the notice may be
    gone), else "". A verdict command must not approve over unread files
    (GHSA-7qgj-qpm8-2hfc).
    The reviews come from `list_bot_reviews`, so only bot-written text counts."""
    from ai_pr_review.vcs._blockers import UNREVIEWED_NOTICE_MARK, UNREVIEWED_NOTICE_PREFIX
    from ai_pr_review.vcs._body import TRUNCATION_MARKER

    with_body = [
        r for r in reviews
        if isinstance(r.get("id"), int) and isinstance(r.get("body"), str) and r["body"].strip()
    ]
    if not with_body:
        return ""
    newest = max(with_body, key=lambda r: r["id"])["body"]
    # GitHub truncates a long body at the end, and the notice sits near the end.
    # A truncated body cannot show that the notice was absent, so it refuses too.
    if TRUNCATION_MARKER in newest:
        return _UNREVIEWED_FILES_NOTE
    for line in newest.splitlines():
        if line.startswith(UNREVIEWED_NOTICE_PREFIX) and UNREVIEWED_NOTICE_MARK in line:
            return _UNREVIEWED_FILES_NOTE
    return ""


def _reviewed_commit(reviews: Sequence[dict[str, Any]]) -> str | None:
    """The commit the bot reviewed last: the `commit_id` of the newest bot
    review (highest id) with a non-empty body. `None` when that review has no
    full commit id, so the caller refuses to approve."""
    with_body = [
        r for r in reviews
        if isinstance(r.get("id"), int) and isinstance(r.get("body"), str) and r["body"].strip()
    ]
    if not with_body:
        return None
    commit = max(with_body, key=lambda r: r["id"]).get("commit_id")
    if isinstance(commit, str) and _FULL_SHA_RE.fullmatch(commit):
        return commit
    return None


def _approve_if_pr_fully_resolved(
    provider: GitHubProvider,
    threads: Sequence[dict[str, Any]],
    *,
    approve_allowed: bool,
    actor: str,
    dismiss_message: str,
    approve_message: str,
    threads_failed: bool,
) -> tuple[bool, list[str], str]:
    """Approve the PR iff EVERY active bot-authored `CHANGES_REQUESTED` review
    has zero unresolved findings left — not just the review whose thread the
    caller just resolved (issue #590).

    This is deliberately PR-wide, diverging from `_dismiss_if_all_resolved`'s
    per-review scope: mirrors `resolve_stale`/`_dismiss_stale_reviews`'s
    existing PR-wide semantics for stale-review cleanup, applied here to the
    "should we now approve" question. A single dismiss/false-positive/wont-fix
    call only clears one thread (and, via `_dismiss_if_all_resolved`, at most
    one review) — this function separately re-checks the *entire* PR's bot
    review set before deciding to approve, so a PR with several outstanding
    CHANGES_REQUESTED reviews from successive review cycles is only approved
    once all of them are clear, not the moment any single one empties out.

    `approve_allowed` gates the entire operation: callers pass the
    trust-boundary decision (issue #590's tighter bar for the auto-approve
    escalation: organization membership plus write access, stricter than plain
    dismiss, which needs write access only) in from outside, so this function
    stays free of any membership or permission lookup. When False, this is a cheap no-op
    (`(False, [], "")`) — no extra API calls are made for actors who cannot
    trigger this behavior.

    A configured `AI_APPROVAL_CEILING` (#858) is folded into `approve_allowed`
    by the same discipline, caller-side in `cli.py`'s `dismiss`/
    `dismiss_inline` commands: a non-`approve` ceiling forces `approve_allowed`
    to `False` before it ever reaches here, rather than this function reading
    the config knob itself. This choke point is deliberately upstream of the
    `dismiss_review` loop below — an in-function check here would fire only
    after several `CHANGES_REQUESTED` reviews had already been irreversibly
    dismissed, producing the "dismissed but not approved" inconsistent state
    this function's error handling elsewhere is designed to avoid.

    Race safety: re-fetches `list_bot_reviews()` immediately before deciding,
    the same "verify state right before acting" pattern
    `_dismiss_if_all_resolved` uses via `get_review_state` — a concurrent push
    landing a new finding between the caller's thread-resolve and this check
    will show up as a new CHANGES_REQUESTED review (or new unresolved threads
    on an existing one) and abort the approve.

    GHSA-w78g-2cr2-mhpm adds two checks, both before any review is dismissed.
    The PR author can never approve their own PR: when `actor` is the PR
    author, the approve step is refused and the caller falls back to the
    plain dismiss. When the author cannot be read, the step is refused too.
    The APPROVE is pinned to the reviewed commit: the `commit_id` of the
    newest bot review with a body. A review list with no usable `commit_id`
    refuses the step.

    Returns `(approved, errors, refusal)`. `refusal` is a short reply note
    when one of the checks above refused the step, else "". Never dismisses
    or approves if any bot review fetch/list call fails (fails closed,
    matching `_dismiss_if_all_resolved`'s get_review_state failure handling).

    GHSA-r6qw-75pj-xmjm: "fully resolved" is no longer measured by unresolved
    inline thread count alone. After that count, the step reads the earlier
    High and Critical findings (`GitHubProvider._prior_blockers_from`, from the
    reviews and threads already fetched) and refuses while any has no clearing
    verdict. That covers a body-level finding (no thread), a thread resolved
    without a verdict, and a verdict that failed to save. The refusal reply
    names the open findings, or says they could not be read. `threads_failed`
    is set by the caller when `fetch_review_threads` logged an error, because it
    returns the pages it read before the error.
    """
    if not approve_allowed:
        return False, [], ""

    errors: list[str] = []

    # Count unresolved, marker-owned threads per owning review, PR-wide (not
    # filtered to a single target_review_id, unlike _dismiss_if_all_resolved).
    unresolved_by_review = count_unresolved_owned_threads(threads, bot_login=None)

    list_errors_before = len(provider._errors)
    reviews = provider.list_bot_reviews()
    list_failed = len(provider._errors) != list_errors_before
    cr_review_ids = [
        rid
        for r in reviews
        if r.get("state") == "CHANGES_REQUESTED" and (rid := r.get("id")) is not None
    ]
    if not cr_review_ids:
        # Nothing to approve over: either there was never a CHANGES_REQUESTED
        # review (e.g. this call is racing a state we don't own) or it was
        # already cleared by a prior call. Silent no-op, matching
        # _dismiss_if_all_resolved's "already not CHANGES_REQUESTED" skip.
        return False, errors, ""

    for rid in cr_review_ids:
        if unresolved_by_review.get(int(rid), 0) > 0:
            # At least one CHANGES_REQUESTED review still has our own
            # unresolved findings -- not all-clear PR-wide yet.
            return False, errors, ""

    # GHSA-r6qw-75pj-xmjm: a resolved thread does not clear a High or Critical
    # finding, only a verdict does. The thread count above misses a body-level
    # finding, a thread resolved without a verdict, and a verdict that failed
    # to save. Read the same blockers a review run reads, from the reviews and
    # threads already fetched, and refuse the approve step while any is open.
    # An unreadable list or a read error refuses too. It runs before the first
    # dismissal, so a refusal leaves every review as it was.
    blocker_note = _open_blockers_note(
        provider, reviews, threads, list_failed=list_failed, threads_failed=threads_failed
    )
    if blocker_note:
        return False, errors, blocker_note

    # GHSA-7qgj-qpm8-2hfc: the run that wrote the newest review withheld its own
    # APPROVE because changed text files showed no hunks. A verdict command does
    # not change that, so refuse here too, before any review is dismissed.
    unreviewed_note = _unreviewed_files_note(reviews)
    if unreviewed_note:
        return False, errors, unreviewed_note

    # GHSA-w78g-2cr2-mhpm: both checks run before the first dismissal, so a
    # refusal leaves every review as it was.
    pr_author = provider.get_pr_author()
    if pr_author is None:
        # get_pr_author already put the cause in provider._errors, which the caller drains.
        return False, errors, ""
    if actor.casefold() == pr_author.casefold():
        return False, errors, _SELF_APPROVE_NOTE
    reviewed_sha = _reviewed_commit(reviews)
    if reviewed_sha is None:
        errors.append("no bot review names a full reviewed commit id, skipping approve")
        return False, errors, ""

    # An approval pinned to the reviewed commit says nothing about a newer head
    # that nobody reviewed. Compare the two before any review is dismissed. An
    # unreadable head refuses too, and its cause is already in provider._errors.
    head_sha = provider.get_pr_head_sha()
    if head_sha is None:
        return False, errors, ""
    if head_sha != reviewed_sha:
        return False, errors, _HEAD_MOVED_NOTE

    dismissed_ids: list[int] = []
    for rid in cr_review_ids:
        # Re-verify state immediately before dismissing each review -- the
        # same race guard _dismiss_if_all_resolved applies per-review,
        # repeated here per-review across the whole PR-wide set so a
        # concurrent push that flips one of several reviews out of
        # CHANGES_REQUESTED between the list above and this loop is not
        # dismissed a second time.
        state = provider.get_review_state(int(rid))
        if state is None:
            errors.append(f"get_review_state {rid}: could not verify review state, skipping approve")
            return False, errors, ""
        if state != "CHANGES_REQUESTED":
            continue
        ok, status, body_snippet = provider.dismiss_review(int(rid), dismiss_message)
        if not ok:
            errors.append(f"dismiss review {rid}: HTTP {status}: {body_snippet}")
            return False, errors, ""
        dismissed_ids.append(int(rid))

    if not dismissed_ids:
        # Every CR review flipped state under us between the list and the
        # per-review re-check (e.g. dismissed by a concurrent run) -- nothing
        # left for us to approve over.
        return False, errors, ""

    ok, status, body_snippet = provider.submit_approval(approve_message, commit_id=reviewed_sha)
    if not ok:
        # dismissed_ids were already committed via real dismiss_review() API
        # calls above and cannot be rolled back -- name them so the caller's
        # reply/log surfaces the inconsistent state (dismissed but not
        # approved) instead of only reporting the submit_approval failure.
        errors.append(
            f"submit_approval: HTTP {status}: {body_snippet} "
            f"(reviews already dismissed without a completed approval: {dismissed_ids})"
        )
        return False, errors, ""
    return True, errors, ""


def dismiss_by_finding_id(
    provider: GitHubProvider,
    finding_id: int,
    *,
    actor: str,
    command: str,
    approve_allowed: bool = False,
    commit_sha: str = "",
    author_verdict_role: str = "none",
    reason: str = "",
) -> DismissResult:
    """`_dismiss_by_finding_id` plus the opt-in author exception (see `_verdict_refusal`)."""
    ctx = _VerdictCtx()
    provider.config = replace(
        provider.config, author_verdict_role=normalize_author_verdict_role(author_verdict_role)
    )
    result = _dismiss_by_finding_id(
        provider,
        finding_id,
        actor=actor,
        command=command,
        approve_allowed=approve_allowed,
        commit_sha=commit_sha,
        author_verdict_role=author_verdict_role,
        reason=reason,
        ctx=ctx,
    )
    return _with_author_exception(result, ctx)


def _dismiss_by_finding_id(
    provider: GitHubProvider,
    finding_id: int,
    *,
    actor: str,
    command: str,
    approve_allowed: bool = False,
    commit_sha: str = "",
    author_verdict_role: str = "none",
    reason: str = "",
    ctx: _VerdictCtx | None = None,
) -> DismissResult:
    """Handle `/ai-pr-review dismiss|false-positive|wont-fix|fixed F<n>` from
    a top-level PR comment (no parent review comment to reply to).

    BODY findings: no thread to resolve or review to dismiss (there is no
    single GraphQL thread backing a body-level finding). For
    dismiss/false-positive/wont-fix, the caller is expected to record a
    feedback-store entry so the finding is suppressed on the next re-run; for
    `fixed` the caller must NOT do this (see SlashCommand.is_feedback_command)
    and the reply below says so honestly rather than claiming suppression.

    INLINE findings: resolve the thread carrying `**[F<n>]**` gated by our own
    inline marker (never touch another bot's or human's thread), then dismiss
    that thread's owning review if all of its own threads are now resolved.
    When `approve_allowed` (issue #590's tighter trust gate, decided by the
    caller from the organization-membership and write-access checks of the
    workflow's `authorize` job), also checks whether this
    resolution cleared the *last* active finding PR-wide across all bot
    CHANGES_REQUESTED reviews, and if so submits a fresh APPROVE review. The
    caller must pass `approve_allowed=False` unconditionally for `command=
    "fixed"` -- a fix claim is not a maintainer verdict and should not trigger
    auto-approval; see cli.py's `dismiss`/`dismiss-inline` commands, which
    enforce this override regardless of the actor's association.

    `commit_sha` (only meaningful for `command="fixed"`) is echoed bare in
    the reply so GitHub auto-links it to the commit; it is never validated
    against the repo and plays no role in resolution or dismissal.

    UNKNOWN: no action, reply says so.
    """
    # Snapshot before any sub-call writes to provider._errors (e.g. an HTTP
    # error or a GraphQL-200-with-errors body — the #555 failure class); all
    # new entries are drained via provider._errors[errors_before:] below so
    # they cannot be silently lost the way the earlier inline `gh api --jq` call lost
    # them.
    errors_before = len(provider._errors)
    errors: list[str] = []

    reviews = provider.list_bot_reviews()
    bodies = bodies_newest_first(reviews)
    classified = classify_finding(bodies, finding_id)

    if classified.location is FindingLocation.UNKNOWN:
        errors.extend(provider._errors[errors_before:])
        return DismissResult(
            reply=_not_found_reply(actor, finding_id, had_errors=bool(errors)),
            errors=tuple(errors),
        )

    refusal = _verdict_refusal(provider, actor, errors_before, author_verdict_role, ctx)
    if refusal is not None:
        return refusal
    # The author exception records a waiver, never a verdict, and never approves
    # (see `_with_author_exception`).
    author_mode = bool(ctx and ctx.author_exception)
    if author_mode:
        approve_allowed = False
        assert ctx is not None
        if command == "fixed":
            commit_sha, fix_refusal = _check_author_fix(
                provider, finding_id, actor=actor, commit_sha=commit_sha, errors_before=errors_before
            )
            if fix_refusal is not None:
                ctx.author_exception = ""
                return fix_refusal
        ctx.waiver, plan_refusal = _plan_author_waiver(
            provider, finding_id, actor=actor, command=command, reason=reason,
            commit_sha=commit_sha, errors_before=errors_before,
        )
        if plan_refusal is not None:
            ctx.author_exception = ""
            return plan_refusal

    if classified.location is FindingLocation.BODY:
        errors.extend(provider._errors[errors_before:])
        if author_mode:
            assert ctx is not None
            note = ""
            if ctx.waiver is not None:
                saved = _record_waiver(provider, ctx.waiver)
                note = "" if saved else _UNSAVED_WAIVER_NOTE
                if saved:
                    errors.extend(
                        _dismiss_all_clear_reviews(
                            provider,
                            dismiss_message="Superseded: all findings resolved via slash command.",
                        )
                    )
            else:
                note = _AUTHOR_NO_BLOCK_NOTE
            return DismissResult(
                reply=f"@{actor} marked **F{finding_id}** as `{command}` (author waiver).{note}",
                acted=True,
                active_body_ids=tuple(list_active_body_ids(bodies)),
                errors=tuple(errors),
            )
        fingerprint = fingerprint_for_finding_id(bodies, finding_id)
        if command == "fixed":
            # No thread exists for a body-level finding, and "fixed" must
            # never write a feedback-store entry (it isn't a verdict on
            # whether the finding was valid) -- so there's nothing to resolve
            # or dismiss. It IS recorded, though: the verdict marker is what
            # makes "it will be re-evaluated on the next review run" true --
            # a recurring exact-fingerprint match gets re-surfaced rather
            # than silently treated as brand new. feedback_source/file/
            # rule_id are deliberately left empty so cli.py's is_body_finding
            # check doesn't route this into the feedback-store persistence
            # path.
            recorded = _record_verdict(provider, reviews, fingerprint, "fixed")
            return DismissResult(
                reply=(
                    f"@{actor} marked **F{finding_id}** as `fixed`"
                    f"{_sha_citation(commit_sha)}. There is no review thread for a "
                    "body-level finding to resolve; it will be re-evaluated on the "
                    "next review run."
                    + ("" if recorded else _UNSAVED_VERDICT_NOTE)
                ),
                acted=True,
                active_body_ids=tuple(list_active_body_ids(bodies)),
                errors=tuple(errors),
            )
        recorded = _record_verdict(provider, reviews, fingerprint, "dismissed")
        if recorded:
            reply = (
                f"@{actor} marked **F{finding_id}** as `{command}`. "
                "This finding will be suppressed on future review runs."
            )
        else:
            reply = f"@{actor} marked **F{finding_id}** as `{command}`.{_UNSAVED_VERDICT_NOTE}"
        # A body-level finding has no thread, so clearing it can be what makes the PR
        # fully resolved. The PR-wide check runs the same gates as the inline path: it
        # refuses while any High or Critical finding has no verdict. A verdict that
        # was not saved cannot clear anything, so there is nothing to check then.
        pr_approved = False
        if recorded and approve_allowed:
            mark = len(provider._errors)
            threads = provider.fetch_review_threads()
            threads_failed = len(provider._errors) != mark
            pr_approved, approve_errors, approve_refusal = _approve_if_pr_fully_resolved(
                provider,
                threads,
                approve_allowed=approve_allowed,
                actor=actor,
                dismiss_message="Superseded: all findings resolved via slash command.",
                approve_message=f"@{actor} cleared the last active finding via `/ai-pr-review {command}`.",
                threads_failed=threads_failed,
            )
            errors.extend(approve_errors)
            errors.extend(provider._errors[mark:])
            if pr_approved:
                reply += " All findings are now resolved, so the PR has been approved."
            else:
                reply += approve_refusal
        if recorded and not pr_approved:
            # Clearing this finding can leave an earlier review with nothing open.
            mark = len(provider._errors)
            errors.extend(
                _dismiss_all_clear_reviews(
                    provider, dismiss_message="Superseded: all findings resolved via slash command."
                )
            )
            errors.extend(provider._errors[mark:])
        if is_analyzer_source(classified.source):
            reply += _ANALYZER_SUPPRESSION_HINT
        judge_verdict, corroborated, confidence = _judge_data_for_finding_id(
            bodies, finding_id
        )
        return DismissResult(
            reply=reply,
            review_dismissed=pr_approved,
            pr_approved=pr_approved,
            feedback_source=classified.source,
            feedback_file=classified.file,
            feedback_rule_id=classified.rule_id,
            feedback_finding_id=finding_id,
            feedback_eligible=True,
            feedback_judge_verdict=judge_verdict,
            feedback_corroborated=corroborated,
            feedback_confidence=confidence,
            acted=True,
            active_body_ids=tuple(list_active_body_ids(bodies)),
            errors=tuple(errors),
        )

    # INLINE: find the thread carrying this finding, gated by our own inline
    # marker (never touch another bot's or human's thread).
    #
    # F-ids are assigned fresh per review run, not globally unique (#787): a
    # thread resolved without a verdict (#779) can recur as a brand-new
    # duplicate thread on a later rescan, and both may independently render
    # as `[F1]` in their own review's numbering even though they're separate
    # GitHub threads. Matching on that visible label alone can silently
    # resolve a stale duplicate while leaving the genuinely open thread
    # untouched. So candidates are matched by fingerprint first (decoded
    # from each thread's own metadata marker via `extract_inline_meta`,
    # checking `prior_fps` too for #720 drift) and only fall back to the
    # `[F<n>]` substring for a legacy/markerless comment that predates the
    # marker or when `target_fp` itself couldn't be resolved. Among
    # candidates, an unresolved thread is preferred over an already-resolved
    # one -- picking a resolved match instead would repeat exactly the #787
    # bug this exists to fix.
    threads_errors_before = len(provider._errors)
    threads = provider.fetch_review_threads()
    threads_failed = len(provider._errors) != threads_errors_before
    target_fp = fingerprint_for_finding_id(bodies, finding_id)
    candidates: list[dict[str, Any]] = []
    for t in threads:
        body = _first_comment_body(t)
        author = _first_comment_author_login(t) or None
        if not is_owned_by_us(body, author, None, kind="inline"):
            continue
        meta = extract_inline_meta(body)
        if target_fp is not None and meta is not None:
            if meta.fp != target_fp and target_fp not in meta.prior_fps:
                continue
        elif f"[F{finding_id}]" not in body:
            continue
        candidates.append(t)

    target_thread = next((t for t in candidates if not t.get("isResolved")), None)
    if target_thread is None and candidates:
        target_thread = candidates[0]

    if target_thread is None:
        errors.extend(provider._errors[errors_before:])
        return DismissResult(
            reply=_not_found_reply(actor, finding_id, had_errors=bool(errors)),
            errors=tuple(errors),
        )

    thread_id = target_thread.get("id")
    resolved = False
    if not target_thread.get("isResolved") and isinstance(thread_id, str):
        ok, status, body_snippet = provider.resolve_thread(thread_id)
        if ok:
            resolved = True
            # Update the snapshot in place (target_thread is a live reference
            # into `threads`) so `_dismiss_if_all_resolved` sees this thread as
            # resolved without a second GraphQL fetch. A re-fetch would be a
            # new #555 surface: a GraphQL-200-with-errors response there would
            # read as "zero unresolved threads" and cause an erroneous dismiss.
            target_thread["isResolved"] = True
        else:
            errors.append(f"resolve thread {thread_id}: HTTP {status}: {body_snippet}")
    else:
        resolved = bool(target_thread.get("isResolved"))

    review_dismissed = False
    pr_approved = False
    approve_refusal = ""
    verdict_note = ""
    review_id = _thread_review_id(target_thread)
    if resolved:
        if (
            author_mode and ctx is not None and ctx.waiver is not None
            and not _record_waiver(provider, ctx.waiver)
        ):
            verdict_note = _UNSAVED_WAIVER_NOTE
        if not author_mode and not _record_verdict(
            provider,
            reviews,
            target_fp,
            "fixed" if command == "fixed" else "dismissed",
            resolved_comment_id=_first_comment_id(target_thread),
        ):
            verdict_note = _UNSAVED_VERDICT_NOTE
        # Try the PR-wide approve path FIRST: it is the sole dismisser for
        # the reviews it clears (it dismisses each CHANGES_REQUESTED review
        # itself before submitting the APPROVE). Running
        # `_dismiss_if_all_resolved` beforehand would dismiss review_id ahead
        # of the PR-wide check, so by the time `_approve_if_pr_fully_resolved`
        # re-lists reviews via `list_bot_reviews()`, that review would already
        # read back as DISMISSED — `cr_review_ids` would be empty and the
        # approve would never fire even in the common single-review case. When
        # `approve_allowed` is False, or the PR-wide check finds it isn't
        # fully clear yet (or races and dismisses nothing), this is a cheap
        # no-op and falls through to the existing per-review dismiss so the
        # normal (non-approving) dismiss behavior is unaffected.
        if approve_allowed:
            pr_approved, approve_errors, approve_refusal = _approve_if_pr_fully_resolved(
                provider,
                threads,
                approve_allowed=approve_allowed,
                actor=actor,
                dismiss_message="Superseded: all findings resolved via slash command.",
                approve_message=f"@{actor} cleared the last active finding via `/ai-pr-review {command}`.",
                threads_failed=threads_failed,
            )
            errors.extend(approve_errors)

        if pr_approved:
            review_dismissed = True
        elif review_id is not None:
            # Not PR-wide clear (or the approve attempt raced and dismissed
            # nothing) — fall back to dismissing just this review.
            # `_dismiss_if_all_resolved`'s own `get_review_state` guard makes
            # this a safe no-op if `_approve_if_pr_fully_resolved` already
            # dismissed review_id as part of a PR-wide set that didn't end up
            # fully clear (state will read back as something other than
            # CHANGES_REQUESTED).
            review_dismissed, dismiss_errors = _dismiss_if_all_resolved(
                provider,
                threads,
                review_id,
                dismiss_message="Superseded: all findings resolved via slash command.",
                threads_failed=threads_failed,
            )
            errors.extend(dismiss_errors)

    errors.extend(provider._errors[errors_before:])

    # Full-context feedback entry for an INLINE finding named on a top-level
    # comment (issue #769): the thread carries its own source/rule_id/file
    # with no extra API call, since `target_thread` is already in hand -- see
    # `_inline_feedback_context`'s docstring. Computed before the reply text
    # below so a static-analyzer source (issue #775) can append the durable-
    # suppression hint to that same reply; `inline_ctx.eligible` already
    # encodes "thread actually resolved and command is a real verdict", which
    # is exactly the gate the hint needs too.
    inline_ctx = _inline_feedback_context(
        _first_comment_body(target_thread), resolved=resolved, command=command
    )

    sha_citation = _sha_citation(commit_sha) if command == "fixed" else ""
    if resolved and pr_approved:
        reply = (
            f"@{actor} marked **F{finding_id}** as `{command}`{sha_citation} and resolved "
            "the thread; all findings are now resolved, so the PR has been approved."
        )
    elif resolved:
        reply = (
            f"@{actor} marked **F{finding_id}** as `{command}`{sha_citation} "
            "and resolved the thread."
        )
        reply += approve_refusal
        if command == "fixed":
            reply += _FIXED_NO_APPROVE_NOTE
    else:
        reply = (
            f"@{actor} marked **F{finding_id}** as `{command}`{sha_citation}, "
            "but could not resolve the thread; see errors."
        )
    reply += verdict_note
    if inline_ctx.eligible and is_analyzer_source(inline_ctx.source):
        reply += _ANALYZER_SUPPRESSION_HINT

    return DismissResult(
        reply=reply,
        thread_resolved=resolved,
        review_dismissed=review_dismissed,
        pr_approved=pr_approved,
        feedback_source=inline_ctx.source,
        feedback_file=str(target_thread.get("path") or "") if inline_ctx.eligible else "",
        feedback_rule_id=inline_ctx.rule_id,
        feedback_finding_id=inline_ctx.finding_id,
        feedback_eligible=inline_ctx.eligible,
        feedback_judge_verdict=inline_ctx.judge_verdict,
        feedback_corroborated=inline_ctx.corroborated,
        feedback_confidence=inline_ctx.confidence,
        acted=bool(resolved or review_dismissed or pr_approved),
        errors=tuple(errors),
    )


def context_from_parent_comment(provider: GitHubProvider, parent_comment_id: int) -> FeedbackContext:
    """Look up FeedbackEntry context from the parent comment of a
    `pull_request_review_comment`-event slash command (the AI finding being
    replied to).

    Ports `feedback-command`'s "Extract finding context from parent
    comment" workflow step: fetch the comment, validate its author is our bot,
    then parse `source`/`rule_id` from the rendered header via
    `parse_inline_comment_header`. `file` comes from the comment's own
    `path` field (not header parsing) — the header carries no file/line
    location for the inline case (only the body-bullet render does).
    """
    if not parent_comment_id:
        return FeedbackContext(
            missing_reason="review-thread reply has no parent comment (in_reply_to_id is empty)"
        )

    comment = provider.fetch_review_comment(parent_comment_id)
    if comment is None:
        return FeedbackContext(
            missing_reason=f"could not fetch parent comment {parent_comment_id} from GitHub API"
        )

    if comment["login"] != _BOT_LOGIN:
        return FeedbackContext(
            missing_reason=f"parent comment is not from the AI reviewer (author: {comment['login']})"
        )

    parsed = parse_inline_comment_header(comment["body"])
    if not parsed.source:
        # Path is still useful even when the header didn't parse — matches
        # the earlier inline workflow step, which exports file= before exiting on
        # this path.
        return FeedbackContext(
            file=comment["path"],
            missing_reason="could not parse source tag from parent comment header",
        )

    return FeedbackContext(source=parsed.source, file=comment["path"], rule_id=parsed.rule_id)


def resolve_only(
    provider: GitHubProvider,
    parent_comment_id: int,
) -> tuple[bool, tuple[str, ...]]:
    """Resolve the review thread owning `parent_comment_id`, without dismissing
    the owning review under any circumstances.

    Used by `feedback-command`'s "resolve on success" step: `ai-pr-review
    slash` has already persisted the FeedbackEntry and posted a reply by the
    time this runs, so this is a pure best-effort side effect — no reply text,
    no ownership gate (the earlier inline workflow step it replaces resolves the thread
    containing `parent_comment_id` unconditionally, since the slash command
    itself was already validated as posted in reply to one of our comments
    upstream in the workflow's "Validate parent comment is from the bot" gate).

    Returns `(resolved, errors)`. Never raises; every failure mode (transport,
    GraphQL-200-with-errors, thread not found, resolve failure) surfaces as an
    error string for the caller to log, with `resolved=False`.
    """
    errors_before = len(provider._errors)
    threads = provider.fetch_review_threads()
    target_thread = _thread_by_comment_id(threads, parent_comment_id)

    if target_thread is None:
        errors = list(provider._errors[errors_before:])
        errors.append(f"could not locate review thread for parent comment {parent_comment_id}")
        return False, tuple(errors)

    if target_thread.get("isResolved"):
        return True, tuple(provider._errors[errors_before:])

    thread_id = target_thread.get("id")
    if not isinstance(thread_id, str):
        errors = list(provider._errors[errors_before:])
        errors.append(f"review thread for parent comment {parent_comment_id} has no thread id")
        return False, tuple(errors)

    ok, status, body_snippet = provider.resolve_thread(thread_id)
    errors = list(provider._errors[errors_before:])
    if not ok:
        errors.append(f"resolve thread {thread_id}: HTTP {status}: {body_snippet}")
        return False, tuple(errors)
    return True, tuple(errors)


def dismiss_inline_reply(
    provider: GitHubProvider,
    parent_comment_id: int,
    review_id: int | None,
    *,
    actor: str,
    command: str,
    approve_allowed: bool = False,
    commit_sha: str = "",
    author_verdict_role: str = "none",
    reason: str = "",
) -> DismissResult:
    """`_dismiss_inline_reply` plus the opt-in author exception (see `_verdict_refusal`)."""
    ctx = _VerdictCtx()
    provider.config = replace(
        provider.config, author_verdict_role=normalize_author_verdict_role(author_verdict_role)
    )
    result = _dismiss_inline_reply(
        provider,
        parent_comment_id,
        review_id,
        actor=actor,
        command=command,
        approve_allowed=approve_allowed,
        commit_sha=commit_sha,
        author_verdict_role=author_verdict_role,
        reason=reason,
        ctx=ctx,
    )
    return _with_author_exception(result, ctx)


def _dismiss_inline_reply(
    provider: GitHubProvider,
    parent_comment_id: int,
    review_id: int | None,
    *,
    actor: str,
    command: str,
    approve_allowed: bool = False,
    commit_sha: str = "",
    author_verdict_role: str = "none",
    reason: str = "",
    ctx: _VerdictCtx | None = None,
) -> DismissResult:
    """Handle `/ai-pr-review dismiss|false-positive|wont-fix|fixed` posted as
    a reply to an inline review comment (`pull_request_review_comment` event).

    The review targeted for dismissal is the one owning the resolved thread
    (`pullRequestReview.databaseId` of that thread's first comment) — this
    matches the more precise of the two disagreeing earlier inline workflow copies rather than
    scoping PR-wide.

    `approve_allowed` (issue #590's tighter trust gate, decided by the caller
    from the organization-membership and write-access checks of the
    workflow's `authorize` job) separately triggers a PR-wide check:
    if this resolution cleared the last active finding across every bot
    CHANGES_REQUESTED review on the PR, a fresh APPROVE review is submitted
    after dismissing the now-clear review(s). This scope is intentionally
    wider than the per-review dismiss above — see `_approve_if_pr_fully_resolved`.
    The caller must pass `approve_allowed=False` unconditionally for
    `command="fixed"` — a fix claim is not a maintainer verdict; see cli.py's
    `dismiss-inline` command, which enforces this override.

    `commit_sha` (only meaningful for `command="fixed"`) is echoed bare in
    the reply so GitHub auto-links it to the commit; it is never validated
    against the repo and plays no role in resolution or dismissal.
    """
    errors_before = len(provider._errors)
    errors: list[str] = []
    threads = provider.fetch_review_threads()
    threads_failed = len(provider._errors) != errors_before
    target_thread = _thread_by_comment_id(threads, parent_comment_id)

    if target_thread is None:
        errors.extend(provider._errors[errors_before:])
        if errors:
            reply = (
                f"@{actor} could not complete the lookup for this comment's "
                "review thread due to an API error; see errors."
            )
        else:
            reply = f"@{actor} could not find the review thread for this comment."
        return DismissResult(reply=reply, errors=tuple(errors))

    body = _first_comment_body(target_thread)
    author = _first_comment_author_login(target_thread) or None
    if not is_owned_by_us(body, author, None, kind="inline"):
        errors.extend(provider._errors[errors_before:])
        return DismissResult(
            reply=f"@{actor} this comment was not posted by this bot; ignoring.",
            errors=tuple(errors),
        )

    refusal = _verdict_refusal(provider, actor, errors_before, author_verdict_role, ctx)
    if refusal is not None:
        return refusal
    # The author exception records a waiver, never a verdict, and never approves.
    author_mode = bool(ctx and ctx.author_exception)
    if author_mode:
        approve_allowed = False
        assert ctx is not None
        id_in_body = _ID_RE.search(body)
        if command == "fixed":
            commit_sha, fix_refusal = _check_author_fix(
                provider, int(id_in_body.group(1)) if id_in_body else -1,
                actor=actor, commit_sha=commit_sha, errors_before=errors_before,
            )
            if fix_refusal is not None:
                ctx.author_exception = ""
                return fix_refusal
        if id_in_body is not None:
            ctx.waiver, plan_refusal = _plan_author_waiver(
                provider, int(id_in_body.group(1)), actor=actor, command=command,
                reason=reason, commit_sha=commit_sha, errors_before=errors_before,
            )
            if plan_refusal is not None:
                ctx.author_exception = ""
                return plan_refusal

    thread_id = target_thread.get("id")
    resolved = False
    if not target_thread.get("isResolved") and isinstance(thread_id, str):
        ok, status, body_snippet = provider.resolve_thread(thread_id)
        if ok:
            resolved = True
            # See dismiss_by_finding_id: update in place, no second fetch.
            target_thread["isResolved"] = True
        else:
            errors.append(f"resolve thread {thread_id}: HTTP {status}: {body_snippet}")
    else:
        resolved = bool(target_thread.get("isResolved"))

    review_dismissed = False
    pr_approved = False
    approve_refusal = ""
    verdict_note = ""
    target_review_id = review_id if review_id is not None else _thread_review_id(target_thread)
    if resolved:
        if (
            author_mode and ctx is not None and ctx.waiver is not None
            and not _record_waiver(provider, ctx.waiver)
        ):
            verdict_note = _UNSAVED_WAIVER_NOTE
        # Verdict recording (best-effort, see _record_verdict): this function
        # doesn't otherwise need the full review list/bodies (dismiss_by_
        # finding_id already fetches them for its own classification, but a
        # thread reply identifies the finding directly). Every inline comment
        # this bot posts embeds its own **[F<n>]** token (assigned to inline
        # and body findings alike), so it's extracted from the comment's own
        # text -- cheaply, with no API call -- rather than needing a separate
        # lookup. Only fetch the review list (needed to locate the canonical
        # review and reverse-lookup the fingerprint) when there's actually an
        # F-id to look up; skipping it otherwise avoids an unnecessary extra
        # API call in the same spirit as the approve_allowed short-circuit
        # right below.
        id_match = _ID_RE.search(body)
        if id_match is not None:
            # Truncate away whatever list_bot_reviews() appends to
            # provider._errors on failure -- this lookup is purely for the
            # best-effort verdict write below and must not surface as a
            # resolve/dismiss error for a concern it has nothing to do with.
            # The truncated entries are still logged (not just discarded) so
            # a genuine access/permission problem with the bot's token isn't
            # invisible to anyone debugging "verdicts never get recorded."
            _verdict_errors_before = len(provider._errors)
            try:
                reviews_for_verdict = provider.list_bot_reviews()
            except httpx.HTTPError as exc:
                # See _record_verdict's docstring: list_bot_reviews() routes
                # through the same retry_transient() that can raise instead
                # of returning a tidy failed response.
                _warn_verdict_failure(f"verdict lookup failed listing reviews: {exc!r}")
                reviews_for_verdict = []
            _truncated_verdict_errors = provider._errors[_verdict_errors_before:]
            del provider._errors[_verdict_errors_before:]
            if _truncated_verdict_errors:
                _warn_verdict_failure(
                    "verdict lookup list_bot_reviews failed (not surfaced as a "
                    "resolve/dismiss error): " + "; ".join(_truncated_verdict_errors)
                )
            bodies_for_verdict = [r.get("body") or "" for r in reviews_for_verdict]
            fingerprint = fingerprint_for_finding_id(
                bodies_for_verdict, int(id_match.group(1))
            )
            if not author_mode and not _record_verdict(
                provider,
                reviews_for_verdict,
                fingerprint,
                "fixed" if command == "fixed" else "dismissed",
                resolved_comment_id=_first_comment_id(target_thread),
            ):
                verdict_note = _UNSAVED_VERDICT_NOTE
        # Try the PR-wide approve path FIRST — see dismiss_by_finding_id's
        # identical ordering comment: _approve_if_pr_fully_resolved must run
        # before _dismiss_if_all_resolved, not after, or the per-review
        # dismiss below would already have flipped target_review_id away from
        # CHANGES_REQUESTED by the time the PR-wide check re-lists reviews,
        # making cr_review_ids empty and the approve never fire even in the
        # common single-outstanding-review case.
        if approve_allowed:
            pr_approved, approve_errors, approve_refusal = _approve_if_pr_fully_resolved(
                provider,
                threads,
                approve_allowed=approve_allowed,
                actor=actor,
                dismiss_message="Superseded: all findings resolved via slash command.",
                approve_message=f"@{actor} cleared the last active finding via `/ai-pr-review {command}`.",
                threads_failed=threads_failed,
            )
            errors.extend(approve_errors)

        if pr_approved:
            review_dismissed = True
        elif target_review_id is not None:
            # Not PR-wide clear (or approve_allowed was False, or the approve
            # attempt raced and dismissed nothing) — fall back to dismissing
            # just this review, the pre-#590 behavior.
            review_dismissed, dismiss_errors = _dismiss_if_all_resolved(
                provider,
                threads,
                target_review_id,
                dismiss_message="Superseded: all findings resolved via slash command.",
                threads_failed=threads_failed,
            )
            errors.extend(dismiss_errors)

    errors.extend(provider._errors[errors_before:])

    # Full-context feedback entry (issue #769): this function already has the
    # thread's first-comment body and its `path` in hand -- no extra API call
    # needed, unlike `context_from_parent_comment`'s separate
    # fetch_review_comment. See `_inline_feedback_context`'s docstring.
    # Computed before the reply text below so a static-analyzer source
    # (issue #775) can append the durable-suppression hint to that same
    # reply; `inline_ctx.eligible` already encodes "thread actually
    # resolved and command is a real verdict", the same gate the hint needs.
    inline_ctx = _inline_feedback_context(body, resolved=resolved, command=command)

    sha_citation = _sha_citation(commit_sha) if command == "fixed" else ""
    if resolved and pr_approved:
        reply = (
            f"@{actor} marked as `{command}`{sha_citation} and resolved the thread; "
            "all findings are now resolved, so the PR has been approved."
        )
    elif resolved:
        reply = f"@{actor} marked as `{command}`{sha_citation} and resolved the thread."
        reply += approve_refusal
        if command == "fixed":
            reply += _FIXED_NO_APPROVE_NOTE
    else:
        reply = (
            f"@{actor} marked as `{command}`{sha_citation}, "
            "but could not resolve the thread; see errors."
        )
    reply += verdict_note
    if inline_ctx.eligible and is_analyzer_source(inline_ctx.source):
        reply += _ANALYZER_SUPPRESSION_HINT

    return DismissResult(
        reply=reply,
        thread_resolved=resolved,
        review_dismissed=review_dismissed,
        pr_approved=pr_approved,
        feedback_source=inline_ctx.source,
        feedback_file=str(target_thread.get("path") or "") if inline_ctx.eligible else "",
        feedback_rule_id=inline_ctx.rule_id,
        feedback_finding_id=inline_ctx.finding_id,
        feedback_eligible=inline_ctx.eligible,
        feedback_judge_verdict=inline_ctx.judge_verdict,
        feedback_corroborated=inline_ctx.corroborated,
        feedback_confidence=inline_ctx.confidence,
        acted=bool(resolved or review_dismissed or pr_approved),
        errors=tuple(errors),
    )


def persist_verdict(
    result: DismissResult,
    *,
    actor: str,
    command_name: str,
    finding_id: int | None,
    comment_body: str,
    parsed_command: SlashCommand | None,
    enable_feedback_loop: bool,
    feedback_write_allowed: bool,
) -> str:
    """Persist a feedback-store entry for a dismiss/false-positive/wont-fix
    verdict and return the reply text to echo.

    Shared by `dismiss` (top-level, BODY and INLINE F-ids) and `dismiss-inline`
    (issue #769 -- previously the only writer for any inline verdict was the
    now-removed `feedback-command` workflow job's `slash` invocation; this
    makes the dismiss commands the sole owner of both the reply and the store
    write for the whole verdict family, on both event paths).

    `result.feedback_eligible` gates whether there's anything to persist at
    all (False for `fixed` and for UNKNOWN/not-found -- see DismissResult's
    docstring). Two independent knobs then gate the write itself:
    `enable_feedback_loop` (AI_FEEDBACK_LOOP -- the feature is on at all) and
    `feedback_write_allowed` (SLASH_FEEDBACK_WRITE_ALLOWED -- the actor is
    trusted per docs/learning-loop.md's bar (organization member with write access), mirroring the
    existing SLASH_APPROVE_ALLOWED precedent). Three distinct replies so none
    of them lies about what happened.
    """
    if not result.feedback_eligible:
        return result.reply

    if not enable_feedback_loop:
        return f"{result.reply} (feedback loop disabled — not persisted to learning store)"

    if not feedback_write_allowed:
        return (
            f"{result.reply} (not persisted to learning store — recording feedback "
            "requires organization membership and write access)"
        )

    from ai_pr_review.feedback.store import make_store
    from ai_pr_review.slash.handlers import build_entry
    from ai_pr_review.slash.parser import SlashCommand as _SlashCommand

    command_for_entry = parsed_command or _SlashCommand(
        name=command_name, reason="", raw_body=comment_body, finding_id=finding_id
    )

    class _DismissConfig:
        """Minimal `make_store()` shape for the dismiss/dismiss-inline path.

        Issue #906 follow-up: this used to hard-code the store defaults
        (`ai-pr-review-bot`, 500, 365) regardless of what the workflow's
        `AI_FEEDBACK_BRANCH`/`AI_FEEDBACK_RETENTION_*` env vars said, since
        `make_store()`'s `getattr(config, ..., default)` calls silently fell
        back whenever the attribute was missing. Reuses `config._int_env`
        (the same parsing/warning behavior `ReviewConfig.from_env()` uses)
        rather than re-deriving int parsing here.
        """

        vcs_provider = "github"
        feedback_branch = _os.environ.get("AI_FEEDBACK_BRANCH", "ai-pr-review-bot")
        feedback_retention_count = _int_env("AI_FEEDBACK_RETENTION_COUNT", 500)
        feedback_retention_age_days = _int_env("AI_FEEDBACK_RETENTION_AGE_DAYS", 365)

    entry = build_entry(
        command_for_entry,
        source=result.feedback_source,
        file=result.feedback_file,
        rule_id=result.feedback_rule_id,
        judge_verdict=result.feedback_judge_verdict,
        corroborated=result.feedback_corroborated,
        confidence=result.feedback_confidence,
    )
    stored = make_store(_DismissConfig()).append(entry)
    if stored:
        return result.reply

    _log.warning(
        "dismiss: feedback store failed to persist entry for F%s (command=%r)",
        finding_id,
        command_name,
    )
    finding_ref = f"F{finding_id}" if finding_id is not None else "this finding"
    return (
        f"@{actor} marked **{finding_ref}** as `{command_name}`, but the feedback store "
        "could not persist it (network error or unsupported VCS). "
        "Please retry later or check the workflow logs for details."
    )


def resolve_feedback_context(
    provider: GitHubProvider | None,
    *,
    is_review_comment: bool,
    parent_comment_id: int,
    comment_body: str,
) -> FeedbackContext:
    """Look up source/file/rule_id context for a `feedback-command`
    FeedbackEntry, backing `ai_pr_review.cli`'s `feedback-context` command.

    Two paths, matching the two earlier inline workflow steps this replaces: `is_review_comment`
    looks up context from the parent inline comment being replied to;
    otherwise an F<n> token (accepting the bracketed `[F<n>]` form -- issue
    #735) is extracted from the third whitespace-separated token of the
    comment body's first line (`/ai-pr-review <command> F<n> ...`) and
    resolved against prior review bodies.

    Returns a default (empty) `FeedbackContext` whenever `provider` is
    `None` (provider construction already failed and was reported by the
    caller) or no `F<n>` token is found in the non-review-comment path --
    both silent "not found" cases, matching the two earlier inline workflow steps' own
    `not_found)` branch, which emitted nothing at all.
    """
    if provider is None:
        return FeedbackContext()
    if is_review_comment:
        return context_from_parent_comment(provider, parent_comment_id)

    first_line = comment_body.splitlines()[0] if comment_body else ""
    tokens = first_line.split()
    fid_token = tokens[2] if len(tokens) > 2 else ""
    # Accept the bracketed form ("[F1]") shown in review bodies, same as
    # ai_pr_review.slash.parser._FID_RE (issue #735).
    match = re.fullmatch(r"\[?[Ff](\d{1,6})\]?", fid_token)
    if not match:
        return FeedbackContext()
    bodies = bodies_newest_first(provider.list_bot_reviews())
    return context_from_body_finding_id(bodies, int(match.group(1)))
