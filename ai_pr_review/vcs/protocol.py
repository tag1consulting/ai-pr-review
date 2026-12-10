"""VCS provider protocol and shared result dataclasses.

Every concrete provider (GitHub, GitLab, Bitbucket) implements this Protocol.
Tests supply fakes without inheritance ceremony.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

from ai_pr_review.findings.models import Finding
from ai_pr_review.vcs._blockers import PriorBlockers, StaleScope

PostEvent = Literal["APPROVE", "COMMENT", "REQUEST_CHANGES"]


@dataclass(frozen=True)
class DiffContext:
    """Minimal diff information a provider needs to validate inline anchors."""

    diff_text: str
    head_sha: str
    # Changed text files the diff shows with no hunks (GHSA-7qgj-qpm8-2hfc).
    # The orchestrator never approves when this is not empty.
    unreviewed_text_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class SummaryResult:
    """Outcome of `post_summary`."""

    comment_id: int | None
    created: bool
    updated: bool
    error: str | None = None

    def __post_init__(self) -> None:
        """Auto-populate error when the API returned no ID after a create/update.

        Invariant: if created or updated is True, comment_id must be non-None.
        When a provider constructs SummaryResult(comment_id=None, created=True, ...)
        it means the POST/PATCH call succeeded at the HTTP level but returned no
        usable ID (e.g. id=0).  Callers get a programmatic signal via error rather
        than the ambiguous ok=False/error=None state.

        Providers that know the HTTP status or response body can pass a richer
        error string directly; this sentinel fires only when error is still None.
        """
        if (
            self.error is None
            and self.comment_id is None
            and (self.created or self.updated)
        ):
            object.__setattr__(
                self, "error", "API returned no comment ID after create/update"
            )

    @property
    def ok(self) -> bool:
        # ok if no error AND either we have a real comment ID (post succeeded)
        # or nothing was posted (no-op / skip path where id=0 is acceptable).
        return self.error is None and (
            self.comment_id is not None or (not self.created and not self.updated)
        )


@dataclass(frozen=True)
class FindingsResult:
    """Outcome of `post_findings`."""

    review_id: int | None
    inline_posted: int
    body_findings: int
    event: PostEvent
    degraded_to_comment: bool = False
    error: str | None = None
    # Canonical-review-reuse / cross-run-dedup counters. GitHub populates all
    # four (full reuse: suppress/recur/update/escalate against a verdict
    # system). GitLab populates `inline_updated`/`replies_posted` (#710: its
    # fuzzy-match dedup only ever reaches `update`/`escalate`, never
    # `suppressed`/`reused_review`, since it has no verdict system or
    # canonical-review concept). Bitbucket (#839/#873) populates
    # `inline_posted` (Code Insights annotations actually posted this run)
    # and `suppressed` (a "dismissed"-verdict match, since it has no
    # threads for classify() to fuzzy-match against either -- only
    # new/recurred/suppressed are ever reachable there). `inline_updated`
    # and `replies_posted` always stay 0/False: there is no comment thread
    # to PATCH in place or reply on, since annotations are rebuilt from
    # scratch every run and aren't repliable. `reused_review` always stays
    # False: there is no separate review object to reuse, only the single
    # summary comment `post_summary` already upserts.
    # inline_updated: comments/notes PATCHed in place for an update/escalate
    # classification. suppressed: findings matching a durable "dismissed"
    # verdict, never reposted. replies_posted: escalation/recurrence
    # notification replies posted on existing threads. reused_review: True
    # when this call PUT the canonical review's body instead of POSTing a
    # new review object.
    inline_updated: int = 0
    suppressed: int = 0
    replies_posted: int = 0
    reused_review: bool = False
    # True when reused_review is True but no write actually happened -- the
    # PR's head had already advanced past this run's diff, so a newer run
    # already owns the canonical review. Callers must not advance the SHA
    # watermark or run stale-thread cleanup keyed on this result: doing so
    # with a stale diff.head_sha could regress the incremental-diff baseline
    # backward past what the newer, actually-successful run already set.
    skipped: bool = False

    def __post_init__(self) -> None:
        """`skipped=True` only ever means "the PUT of the canonical review
        was abandoned" -- it is meaningless, and never set, on any other
        outcome. Enforcing that here (rather than trusting every future
        construction site to remember it) turns a future caller mistake
        (constructing `skipped=True` alongside a fresh POST, which would
        wrongly tell orchestrate.py's watermark/stale-cleanup logic to skip
        work that a real post actually requires) into an immediate error
        instead of a silent, hard-to-trace behavioral bug.
        """
        if self.skipped and not self.reused_review:
            raise ValueError("FindingsResult.skipped=True requires reused_review=True")

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass(frozen=True)
class StaleResult:
    """Outcome of `resolve_stale`."""

    threads_resolved: int = 0
    reviews_dismissed: int = 0
    threads_skipped_no_marker: int = 0
    errors: tuple[str, ...] = field(default_factory=tuple)


@runtime_checkable
class VcsProvider(Protocol):
    """Contract every VCS provider satisfies.

    Implementations are *synchronous* for now — posting is not on the hot path
    and a sync API keeps tests and call ordering simple. Revisit if profiling
    shows serial posting dominates.
    """

    def get_last_reviewed_sha(self) -> str | None:
        """Return the SHA embedded in the previous summary marker, or None."""
        ...

    def get_summary_body(self) -> str | None:
        """Return the current body of the summary comment, or None if not yet posted."""
        ...

    def get_pr_description(self) -> tuple[str, str] | None:
        """Return `(title, body)` for the PR/MR itself, or None on any failure.

        Fetched once per run (`review/runtime.py`) and folded into the
        shared context block every finding agent except blind-hunter
        receives (#813/#177) -- a stated intent ("this is a deliberate
        behavior change, not a regression") in the description can change
        whether an observation is a real bug. Implementations must be
        fail-soft: any HTTP/parse error appends to the provider's own error
        log (where one exists) and returns None, exactly like
        `get_summary_body`, rather than raising -- a missing description is
        a degraded run, not a failed one.
        """
        ...

    def post_summary(self, summary_body: str, head_sha: str) -> SummaryResult:
        """Upsert the one-per-PR summary comment, keyed by SUMMARY_MARKER_PREFIX."""
        ...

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
        summary_comment_id: int | None = None,
    ) -> FindingsResult:
        """Post findings as a PR review with inline comments where possible.

        ``usage_block`` (#758) is the mode-independent-marker-prefixed
        token-usage payload (the full ``<details>`` table under
        ``token-usage-display: full``, the compact one-line summary under
        ``compact``, or just the bare marker under ``off``) — see
        ``review.reporting`` and ``vcs.marker.build_usage_block``.
        ``usage_warning`` is a separate segment of warnings and notices, never
        combined into ``usage_block`` itself. It carries the optional
        high-usage warning and, since #977, the "Cost ceiling not enforced"
        notice, which is shown whatever the display mode. Providers should
        treat it as content a user needs to see, not as optional decoration (a warning embedded
        inside a collapsed ``<details>`` block would be invisible, and
        concatenating it would break Bitbucket's accordion-stripping regex).
        ``summary_comment_id`` (#930) is the id the same run's own
        ``post_summary`` call already resolved for the summary comment it
        just created or updated, threaded through by ``orchestrate.py`` so a
        provider whose summary-comment lookup is a list-and-filter query
        (Bitbucket) can fall back to a direct id-based fetch when that list
        hasn't caught up yet with a comment this exact run just created.
        Optional and unused by providers (GitHub, GitLab) whose own
        creation path doesn't exhibit that lag.
        """
        ...

    def resolve_stale(
        self, current_review_id: int | None = None, *, scope: StaleScope | None = None
    ) -> StaleResult:
        """Resolve/dismiss stale threads or reviews — marker-gated.

        current_review_id: the review ID posted by the current run, or None if the
        current run posted no review (e.g. degraded path). When provided and the
        review is a CHANGES_REQUESTED review, it is protected from dismissal. When
        None, all CHANGES_REQUESTED reviews are left intact as a safety guard.

        scope (GHSA-r6qw-75pj-xmjm): what this run re-evaluated. In an
        incremental scope, only a thread on a line the diff changed is
        resolved. ``None`` keeps the earlier behavior (every stale thread),
        so ``orchestrate.py`` always passes a scope.
        """
        ...

    def prior_blocking_findings(self) -> PriorBlockers:
        """Return the earlier High/Critical bot findings still open on the PR.

        GHSA-r6qw-75pj-xmjm. Called before the outcome is decided. Must not
        raise and must fail closed: when the earlier state cannot be read,
        return ``PriorBlockers.unknown()`` and log a warning. Never return
        an empty known result in that case.
        """
        ...

    def advance_sha_watermark(self, new_sha: str) -> bool:
        """Patch the sha= field in the existing summary marker without changing the body.

        Returns True if the comment was found and patched, False otherwise.
        """
        ...

    def post_skip_comment(
        self, reason: str, *, findings: Sequence[Finding] = ()
    ) -> SummaryResult:
        """Post a no-op PR comment on skip paths (marker-bearing).

        ``findings`` (#896) are analyzer/SARIF findings computed before a
        cost-ceiling skip — already suppressed and diff-scoped by the
        caller, same as a normal run's kept findings. When non-empty,
        rendered as a body-level list inside this same comment. No F-IDs
        are assigned to them (this bypasses ``post_findings`` entirely, so
        there is no id-map/canonical-review machinery here), and slash
        commands cannot target them.
        """
        ...
