"""End-to-end review orchestrator: dispatch agents, merge findings, post.

All inputs are pre-built by the caller (build_review_runtime). Designed to
be unit-testable: callers inject the LLM call, the diff text, the agent
roster, and a VcsProvider.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from ai_pr_review.agents.dispatch import (
    AgentResult,
    DispatchContext,
    FailedAgent,
    LLMCall,
    run_tier,
)
from ai_pr_review.agents.roster import AgentSpec
from ai_pr_review.findings.extract import Extraction, extract_with_status, is_unreadable
from ai_pr_review.findings.merge import merge_findings
from ai_pr_review.findings.models import Finding
from ai_pr_review.findings.scope import is_analyzer_source
from ai_pr_review.findings.suppress import SuppressionRule, apply_suppressions
from ai_pr_review.llm.client import EXIT_PROMPT_TOO_LONG
from ai_pr_review.review.outcome import (
    ApprovalCeiling,
    ReviewMode,
    ReviewOutcome,
    cap_review_outcome,
    classify_review_outcome,
)
from ai_pr_review.vcs._blockers import (
    PriorBlockers,
    StaleScope,
    drop_rereviewed,
    render_notice,
)
from ai_pr_review.vcs._finding_ids import fingerprint, split_fingerprint
from ai_pr_review.vcs._waivers import Waiver, render_waived_notice
from ai_pr_review.vcs.http import RetryExhaustedError
from ai_pr_review.vcs.protocol import (
    DiffContext,
    FindingsResult,
    StaleResult,
    SummaryResult,
    VcsProvider,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TokenReport:
    """A run's judge-pass token usage, as one value object (#802).

    Built once in ``run_review``'s Phase 2.75 (judge pass) and threaded
    through Phase 3.5's renderer calls and the final ``ReviewResult``,
    replacing four separate ints + a model string that were previously
    tracked as individual local variables and passed as separate positional
    arguments end to end.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0
    model: str = ""


@dataclass(frozen=True)
class ReviewResult:
    """Aggregate outcome of a single end-to-end review run."""

    findings: list[Finding]
    outcome: ReviewOutcome
    failed_agents: list[FailedAgent]
    summary: SummaryResult | None
    findings_post: FindingsResult | None
    stale: StaleResult | None
    agent_results: list[AgentResult] = field(default_factory=list)
    agent_yield: dict[str, dict[str, object]] = field(default_factory=dict)
    """Per finding agent: what its output held and how many findings it gave
    (#1088). Keys: ``status`` and ``emitted`` (see ``extract.Extraction``),
    ``parsed`` (findings read from the output), ``below_threshold`` (parsed
    findings under the confidence floor, so merge drops them) and
    ``output_tokens``. ``emitted`` above ``parsed`` means items were dropped
    while reading the output. Analyzer and SARIF findings are never counted
    here. A skipped run has no entries, and neither does a failed agent."""
    skipped: bool = False
    skip_reason: str = ""
    context_window_rejected: bool = False
    """True when the skip came from a provider "prompt too long" rejection at
    run time (#1056). cli.py reads it next to `SkipPlan.is_context_window_skip`
    so `AI_FAIL_ON_CONTEXT_WINDOW` gives exit code 2 for both."""
    sarif_elapsed_s: float | None = None
    judge_input_tokens: int = 0
    judge_output_tokens: int = 0
    judge_cache_creation_tokens: int = 0
    judge_cache_read_tokens: int = 0
    judge_model: str = ""

    @property
    def ok(self) -> bool:
        if self.skipped:
            return True
        if self.summary is not None and not self.summary.ok:
            return False
        return not (self.findings_post is not None and not self.findings_post.ok)


@dataclass(frozen=True)
class OrchestrationConfig:
    """Knobs the orchestrator needs in addition to provider + agents."""

    mode: ReviewMode = "full"
    # #858: caps classify_review_outcome's event to at most what this
    # permits, applied via cap_review_outcome at both call sites below.
    # "approve" (the default) is the identity transform -- no behavior
    # change from before this feature existed.
    approval_ceiling: ApprovalCeiling = "approve"
    confidence_threshold: int = 75
    max_inline: int = 25
    enable_suggestions: bool = True
    semaphore_size: int = 4
    suppression_rules: tuple[SuppressionRule, ...] = ()
    # Pre-computed findings to inject alongside LLM findings (e.g. from
    # native static analyzers and SARIF, assembled by the caller).
    extra_findings: tuple[Finding, ...] = ()
    # Controls how out-of-diff native-analyzer findings are handled.
    # Mirrors ReviewConfig.analyzer_diff_scope ("cap" / "drop" / "off").
    analyzer_diff_scope: str = "cap"
    # Judge pass: one cheap-model LLM call after Phase 2.5 to down-rank weak
    # single-source findings. On by default (Story 7-3, #360 remainder).
    enable_judge_pass: bool = True
    judge_model: str = ""
    judge_prompt_path: Path | None = None
    # Show an evidence label and score beside each finding (findings/badge.py).
    # Display only. Mirrors ReviewConfig.finding_badges.
    finding_badges: bool = False
    # GHSA-r6qw-75pj-xmjm: an incremental run resolves only the bot threads
    # on lines its diff changed. Defaults to True, the safe value.
    is_incremental: bool = True


def _load_prior_blockers(provider: VcsProvider) -> PriorBlockers:
    """Read the earlier open High/Critical findings (GHSA-r6qw-75pj-xmjm).

    Fails closed: a provider without the method, an exception, or a result
    of the wrong type all give `PriorBlockers.unknown()`, which blocks
    APPROVE.
    """
    method = getattr(provider, "prior_blocking_findings", None)
    if method is None:
        logger.warning("provider has no prior_blocking_findings; APPROVE is blocked this run")
        return PriorBlockers.unknown()
    try:
        prior = method()
    except Exception as exc:  # noqa: BLE001 -- fail closed on any error
        logger.warning("prior_blocking_findings failed, APPROVE is blocked this run: %s", exc)
        return PriorBlockers.unknown()
    if not isinstance(prior, PriorBlockers):
        logger.warning("prior_blocking_findings returned %r; APPROVE is blocked this run", prior)
        return PriorBlockers.unknown()
    if prior.blocks_approval:
        logger.warning(
            "PRIOR_BLOCKERS known=%s open=%s",
            prior.known, ",".join(b.label for b in prior.blockers) or "-",
        )
    return prior


_WAIVER_LINE_DRIFT = 3


def _matching_waiver(f: Finding, waivers: Mapping[str, Waiver]) -> Waiver | None:
    """The waiver that covers *f*: the exact fingerprint, else the same finding text from the same
    source in the same file, a few lines away. The text must be identical (same text hash), so a
    waiver follows a finding that a push moved but never a different finding that sits nearby.
    """
    exact = waivers.get(fingerprint(f))
    if exact is not None:
        return exact
    # An analyzer writes the same text for every instance of a rule, so the text does not say
    # which instance a waiver was for. Analyzer findings match only on the exact fingerprint.
    if is_analyzer_source(f.source):
        return None
    text_hash = fingerprint(f).rsplit("|", 1)[-1]
    best: tuple[int, Waiver] | None = None
    for fp, waiver in waivers.items():
        try:
            source, path, line, waived_hash = split_fingerprint(fp)
            drift = abs(int(line) - int(f.line or 0))
        except ValueError:
            continue
        close = (
            source == f.source and path == f.file and waived_hash == text_hash
            and bool(f.line) and drift <= _WAIVER_LINE_DRIFT
        )
        if close and (best is None or drift < best[0]):
            best = (drift, waiver)
    return best[1] if best else None


def _apply_waivers(
    prior: PriorBlockers,
    kept: list[Finding],
    raw_findings: Sequence[Finding],
    provider: object | None = None,
) -> tuple[PriorBlockers, list[Finding]]:
    """Honor the author waivers for this run (`AI_AUTHOR_VERDICT_ROLE`).

    A `fixed` waiver whose finding is reported again unchanged stops counting. A finding
    under a waiver in force is dropped from `kept`, so it neither drives REQUEST_CHANGES
    nor gets posted again. The waiver never lets the bot approve, see `classify_review_outcome`.
    """
    if not prior.honored_waivers:
        return prior, kept
    try:
        # `kept` has been through the roll-up and merge steps, so its fingerprints can differ from
        # the raw ones. A recurrence in either set lapses a `fixed` waiver.
        seen = {fingerprint(f) for f in (*raw_findings, *kept)}
        for f in (*raw_findings, *kept):
            near = _matching_waiver(f, prior.honored_waivers)
            if near is not None:
                seen.add(near.fingerprint)
        before = set(prior.honored_waivers)
        prior = prior.without_recurred_fixed(seen)
        lapsed = before - set(prior.honored_waivers)
        if lapsed and hasattr(provider, "lapsed_waiver_fps"):
            # The provider writes a tombstone for each, so the lapse holds on later runs.
            provider.lapsed_waiver_fps = set(lapsed)
        rank = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}
        waivers = prior.honored_waivers

        used: set[str] = set()

        def _covered(f: Finding) -> bool:
            waiver = _matching_waiver(f, waivers)
            # A waiver covers one finding, at the severity it was recorded at. A worse finding, or
            # a second finding for the same waiver, needs a new decision.
            if waiver is None or waiver.fingerprint in used:
                return False
            if rank.get(f.severity, -1) < rank.get(waiver.severity, -1):
                return False
            used.add(waiver.fingerprint)
            return True

        return prior, [f for f in kept if not _covered(f)]
    except Exception as exc:  # noqa: BLE001 -- fail closed: keep every finding
        logger.warning(
            "waiver filtering failed, every waiver is dropped and the findings stay: %s",
            exc,
            exc_info=True,
        )
        # Fail closed: a waiver the run could not check must not keep the gate green.
        return prior.without_waivers(), kept


TokenRenderer = Callable[
    [Sequence[AgentResult], float | None, int, int, int, int, str], str
]
# Shared shape (#802; previously TokenTableRenderer and UsageWarningRenderer
# were two separately-declared aliases with an identical signature) for both
# run_review's token_table_renderer and usage_warning_renderer parameters.
# Kept as two distinct *parameters* -- not folded into a single renderer
# returning one payload -- since the two payloads must never be concatenated
# into one string; see protocol.py's post_findings docstring for why (a
# warning inside a collapsed <details> block is invisible, and combining
# them would break Bitbucket's accordion-stripping regex).


_PROMPT_TOO_LONG_NOTE = "prompt too long for the model"
_UNREADABLE_NOTE = "unparseable output"
# Exit code for an agent that ran but gave no readable findings list. It is
# not EXIT_PROMPT_TOO_LONG (4), so the prompt-too-long skip path ignores it.
EXIT_UNREADABLE_OUTPUT = 5


def _agent_yield(
    result: AgentResult, extraction: Extraction, confidence_threshold: int
) -> dict[str, object]:
    """Count what one agent gave before merge (#1088). See ``ReviewResult.agent_yield``."""
    parsed = extraction.findings
    return {
        "status": extraction.status,
        "emitted": extraction.emitted,
        "parsed": len(parsed),
        "below_threshold": sum(1 for f in parsed if f.confidence < confidence_threshold),
        "output_tokens": result.token_log.output if result.token_log is not None else 0,
    }


def _log_agent_yield(agent_yield: dict[str, dict[str, object]], confidence_threshold: int) -> None:
    """Write one always-on ``AGENT_YIELD`` line per agent, like ``COST_ESTIMATE``.

    Without it, "the agent found nothing", "the agent's answer was unreadable"
    and "the confidence floor dropped its findings" all look the same in the log.
    """
    for name, y in agent_yield.items():
        logger.warning(
            "AGENT_YIELD agent=%s status=%s emitted=%s parsed=%s below_threshold=%s "
            "threshold=%d output_tokens=%s",
            name, y["status"], y["emitted"], y["parsed"], y["below_threshold"],
            confidence_threshold, y["output_tokens"],
        )


_UNREVIEWED_NOTICE_FILES = 5


def _unreviewed_files_notice(files: Sequence[str]) -> str:
    """The review-body line that says why an APPROVE became a COMMENT.

    The names come from the PR, so each one goes through ``sanitize_bullet_text``
    with backticks swapped out, and the list stops at a few names. Without this
    line the author only sees that the review did not approve (GHSA-7qgj-qpm8-2hfc).
    """
    from ai_pr_review.vcs._blockers import UNREVIEWED_NOTICE_MARK, UNREVIEWED_NOTICE_PREFIX
    from ai_pr_review.vcs._body import sanitize_bullet_text

    if not files:
        return ""
    shown = ", ".join(
        f"`{sanitize_bullet_text(f.replace('`', chr(39)))}`" for f in files[:_UNREVIEWED_NOTICE_FILES]
    )
    more = len(files) - _UNREVIEWED_NOTICE_FILES
    if more > 0:
        shown += f" and {more} more"
    return (
        f"{UNREVIEWED_NOTICE_PREFIX}{len(files)} {UNREVIEWED_NOTICE_MARK}, "
        f"so no agent read them: {shown}."
    )


def _with_suppression_notice(usage_warning: str, count: int, rule_ids: Sequence[str]) -> str:
    """Append the "N findings hidden by suppression rules" line to the warnings segment."""
    from ai_pr_review.vcs._body import suppression_notice

    notice = suppression_notice(count, rule_ids)
    if not notice:
        return usage_warning
    return f"{usage_warning}\n\n{notice}" if usage_warning else notice


def _failed_agent_label(failure: FailedAgent) -> str:
    """Name for the failed-agent note in the review body.

    A provider "prompt too long" rejection gets its cause appended, so the
    reader can tell it from a crash or a transient outage (#1056).
    """
    if failure.exit_code == EXIT_PROMPT_TOO_LONG:
        return f"{failure.name} ({_PROMPT_TOO_LONG_NOTE})"
    if failure.exit_code == EXIT_UNREADABLE_OUTPUT:
        return f"{failure.name} ({_UNREADABLE_NOTE})"
    return failure.name


def _prompt_too_long_skip_reason(failures: Sequence[FailedAgent]) -> str:
    """Skip-comment text for a run where the provider rejected every prompt.

    This is a rejection at run time and not an estimate, so the text says that
    the provider refused the prompt after the call was made. The text does not
    use the word "pre-flight", which names the other skip.
    """
    first = failures[0]
    model = f" ({first.model})" if first.model else ""
    names = ", ".join(f.name for f in failures)
    return (
        "The provider rejected the prompt as too long for the model context window. "
        f"The {first.name} agent{model} received this error. "
        f"Agents that failed this way: {names}. "
        "The token estimate made before the run did not predict this rejection. "
        "Exclude generated files with AI_EXCLUDE_PATTERNS or review a smaller diff."
    )


def _post_skip(
    *,
    diff: DiffContext,
    cfg: OrchestrationConfig,
    provider: VcsProvider,
    skip_reason: str,
    failed_agents: list[FailedAgent] | None = None,
    context_window_rejected: bool = False,
) -> ReviewResult:
    """Post the one skip comment and return the skipped `ReviewResult`.

    Shared by the pre-flight skips (`skip_reason` set by the caller) and the
    runtime "provider rejected the prompt as too long" skip (#1056).
    """
    failed_agents = failed_agents or []
    kept = list(cfg.extra_findings)
    if kept:
        kept = merge_findings(kept, confidence_threshold=cfg.confidence_threshold)
        kept, _ = apply_suppressions(kept, list(cfg.suppression_rules))
        if cfg.analyzer_diff_scope != "off":
            from ai_pr_review.findings.scope import (
                apply_diff_scope,
                rollup_repeated_findings,
            )
            try:
                kept = apply_diff_scope(kept, diff.diff_text, mode=cfg.analyzer_diff_scope)
            except Exception as exc:
                logger.warning(
                    "skip path: apply_diff_scope failed (head_sha=%s); "
                    "proceeding with unscoped findings: %s",
                    diff.head_sha, exc, exc_info=True,
                )
            try:
                kept = rollup_repeated_findings(kept)
            except Exception as exc:
                logger.warning(
                    "skip path: rollup_repeated_findings failed "
                    "(head_sha=%s); proceeding without rollup: %s",
                    diff.head_sha, exc, exc_info=True,
                )
    skip_prior, kept = _apply_waivers(_load_prior_blockers(provider), kept, cfg.extra_findings, provider)
    outcome = cap_review_outcome(
        classify_review_outcome(
            [_AsFindingLike(f) for f in kept], [f.name for f in failed_agents], cfg.mode,
            prior_blockers=skip_prior.labels(),
            prior_waived=skip_prior.waiver_labels(),
        ),
        cfg.approval_ceiling,
    )
    # GHSA-7qgj-qpm8-2hfc: a skip posts no review, but `may_approve` still feeds
    # `AI_FAIL_ON_FINDINGS`, so the same hidden-file veto applies here.
    outcome = _block_approval_on_unreviewed_files(outcome, diff)
    skip_result = provider.post_skip_comment(skip_reason, findings=kept)
    return ReviewResult(
        findings=kept,
        outcome=outcome,
        failed_agents=failed_agents,
        summary=skip_result,
        findings_post=None,
        stale=None,
        skipped=True,
        skip_reason=skip_reason,
        context_window_rejected=context_window_rejected,
    )


def _block_approval_on_unreviewed_files(
    outcome: ReviewOutcome, diff: DiffContext
) -> ReviewOutcome:
    """Turn an APPROVE into COMMENT when a changed text file showed no hunks.

    The reviewers did not see the content of such a file (GHSA-7qgj-qpm8-2hfc),
    so the review is incomplete, the same as when an agent fails: the event
    becomes COMMENT and ``may_approve`` becomes False. REQUEST_CHANGES is kept.
    """
    if not diff.unreviewed_text_files or not (outcome.may_approve or outcome.event == "APPROVE"):
        return outcome
    logger.warning(
        "Not approving: %d changed text file(s) have no hunks in the reviewed diff.",
        len(diff.unreviewed_text_files),
    )
    event = "COMMENT" if outcome.event == "APPROVE" else outcome.event
    return replace(outcome, event=event, may_approve=False, incomplete=True)


async def run_review(
    *,
    diff: DiffContext,
    summary_text: str,
    agents: Sequence[AgentSpec],
    llm_call: LLMCall,
    dispatch_context: DispatchContext,
    provider: VcsProvider,
    config: OrchestrationConfig | None = None,
    skip_reason: str = "",
    token_table_renderer: TokenRenderer | None = None,
    usage_warning_renderer: TokenRenderer | None = None,
) -> ReviewResult:
    """End-to-end review: compute is upstream; this runs dispatch + post.

    Pre-conditions (caller-enforced):
    - diff.diff_text is the unified diff for the review window
    - diff.head_sha is a valid hex SHA
    - summary_text is the pr-summarizer output (may be empty)
    - agents is the gated/filtered roster (mode-filtered, then gate-filtered by build_review_runtime)
    - llm_call is bound to the configured provider/model

    Steps:
    1. If skip_reason set, post skip comment and return.
    2. Run agent tier; collect AgentResult + FailedAgent.
    3. Extract findings from each agent's output, then merge + suppress.
    4. Classify the outcome.
    5. Post summary, then post findings, then resolve stale (in that order).
    """
    cfg = config or OrchestrationConfig()

    # Reset the per-run symbol-lookup cache. In a long-lived process
    # (container reuse, future server mode) the cache would otherwise
    # accumulate state across reviews.
    if dispatch_context.enable_context_enrichment:
        from ai_pr_review.context.symbols import _reset_cache
        _reset_cache()

    if skip_reason:
        # #896: a cost-ceiling skip can carry analyzer/SARIF findings
        # computed before the skip (#848 already made them run regardless
        # of the ceiling outcome). Run the same pure suppress/diff-scope
        # pipeline a normal run uses (Phase 2/2.5 below), but deliberately
        # skip agent dispatch, the judge pass, and post_findings/
        # advance_sha_watermark/resolve_stale entirely -- everything here
        # goes into the one skip comment instead. This keeps the blast
        # radius of a skip small: no watermark advance (so nothing this run
        # never actually reviewed with an LLM gets marked as reviewed), no
        # stale-thread resolution, no formal APPROVE/REQUEST_CHANGES event,
        # and no dependency on a prior summary comment existing (Bitbucket's
        # post_findings requires one; post_skip_comment does not).
        return _post_skip(
            diff=diff, cfg=cfg, provider=provider, skip_reason=skip_reason,
        )

    # Note: feedback addendum is wired by the caller via
    # DispatchContext.feedback_addendum (see review/runtime.py).
    # The orchestrator does not duplicate that injection.

    # Phase 1: dispatch agents
    successes: list[AgentResult]
    failures: list[FailedAgent]
    if agents:
        successes, failures = await run_tier(
            list(agents), llm_call, dispatch_context, cfg.semaphore_size
        )
    else:
        successes, failures = [], []

    # #1056: when the provider rejects the prompt of every agent as too long,
    # no LLM agent produced output. Post the skip comment, as the pre-flight
    # context-window skip does, and return before the summary, findings,
    # watermark and stale-thread steps. A run where only some agents were
    # rejected goes on, and `_failed_agent_label` names the cause in the note.
    if (
        agents
        and not successes
        and failures
        and all(f.exit_code == EXIT_PROMPT_TOO_LONG for f in failures)
    ):
        return _post_skip(
            diff=diff,
            cfg=cfg,
            provider=provider,
            skip_reason=_prompt_too_long_skip_reason(failures),
            failed_agents=failures,
            context_window_rejected=True,
        )

    # Phase 1.5: inject pre-computed findings (SARIF, native analyzers) assembled by caller.
    raw_findings: list[Finding] = []
    sarif_elapsed_s: float | None = None
    if cfg.extra_findings:
        raw_findings.extend(cfg.extra_findings)
        logger.info("analyzers: injected %d pre-computed finding(s)", len(cfg.extra_findings))

    # Phase 2: extract + merge + suppress
    agent_yield: dict[str, dict[str, object]] = {}
    for s in successes:
        extraction = extract_with_status(s.output, agent_name=s.name, truncated=s.truncated)
        agent_yield[s.name] = _agent_yield(s, extraction, cfg.confidence_threshold)
        if is_unreadable(extraction.status):
            # An unreadable answer must not count as "no findings" (CAP-5). The
            # agent stays in `successes` for the token table and agent_yield,
            # and also joins `failures` so the outcome is COMMENT, incomplete.
            failures.append(
                FailedAgent(
                    name=s.name,
                    reason=f"unreadable agent output ({extraction.status})",
                    exit_code=EXIT_UNREADABLE_OUTPUT,
                    elapsed_ms=s.elapsed_ms,
                    model=s.token_log.model if s.token_log else "",
                )
            )
        raw_findings.extend(extraction.findings)
    _log_agent_yield(agent_yield, cfg.confidence_threshold)
    merged = merge_findings(raw_findings, confidence_threshold=cfg.confidence_threshold)
    suppressed_ids: list[str] = []
    kept, suppressed_count = apply_suppressions(
        merged, list(cfg.suppression_rules), matched_rule_ids=suppressed_ids
    )

    # Phase 2.5: diff-scope and rollup for native-analyzer findings.
    # Out-of-diff analyzer findings are capped to Low (or dropped) so that
    # whole-file linting on a small diff can never dominate the review or
    # trigger CHANGES_REQUESTED.  Repeated-rule rollup prevents the same
    # analyzer rule from producing dozens of identical body entries.
    if cfg.analyzer_diff_scope != "off":
        from ai_pr_review.findings.scope import apply_diff_scope, rollup_repeated_findings
        try:
            kept = apply_diff_scope(kept, diff.diff_text, mode=cfg.analyzer_diff_scope)
        except Exception as exc:
            logger.warning(
                "apply_diff_scope failed (head_sha=%s); proceeding with unscoped findings: %s",
                diff.head_sha, exc, exc_info=True,
            )
        try:
            kept = rollup_repeated_findings(kept)
        except Exception as exc:
            logger.warning(
                "rollup_repeated_findings failed (head_sha=%s); proceeding without rollup: %s",
                diff.head_sha, exc, exc_info=True,
            )

    # Phase 2.75: judge pass — down-rank weak single-source findings.
    # Runs after merge/suppress/scope/rollup; before outcome classification.
    # The judge uses a cheap model and sends only the candidate list (no diff).
    # Fail-soft: any error returns kept unchanged. Corroborated findings exempt.
    judge_tokens = TokenReport()
    if cfg.enable_judge_pass and kept and cfg.judge_model and cfg.judge_prompt_path:
        from ai_pr_review.findings.judge import judge_findings
        try:
            judge_result = await judge_findings(
                kept,
                llm_call=llm_call,
                model=cfg.judge_model,
                prompt_path=cfg.judge_prompt_path,
            )
            kept = judge_result.findings
            judge_tokens = TokenReport(
                input_tokens=judge_result.input_tokens,
                output_tokens=judge_result.output_tokens,
                cache_creation_tokens=judge_result.cache_creation_tokens,
                cache_read_tokens=judge_result.cache_read_tokens,
                model=cfg.judge_model,
            )
        except Exception as exc:
            logger.warning(
                "judge pass raised unexpectedly (fail-soft): %s", exc, exc_info=True
            )

    # Phase 2.8: evidence labels. Display text only. Runs after the judge so the
    # label can use the judge verdict, and before outcome classification, which
    # never reads it.
    if cfg.finding_badges and kept:
        kept = [f.model_copy(update={"show_badge": True}) for f in kept]

    # Phase 3: outcome classification.
    # classify_review_outcome's Protocol declares severity: str; Finding's
    # Literal["Critical", ...] is technically a subtype but Protocol attrs
    # are invariant under mypy. Wrap to satisfy the type checker.
    # GHSA-r6qw-75pj-xmjm: earlier open High/Critical findings also block
    # APPROVE, so a clean incremental run cannot approve over them.
    # A blocker clears on re-review only when every agent gave readable output.
    # Re-reports come from the findings before the confidence, suppression and
    # judge steps, so a weak or suppressed re-report still keeps the blocker.
    prior_blockers = _load_prior_blockers(provider)
    if not failures:
        prior_blockers = drop_rereviewed(
            prior_blockers,
            StaleScope.from_diff(diff.diff_text, full=not cfg.is_incremental),
            # A finding with no line number still keeps a blocker on its file.
            [(f.file, f.line or 0) for f in raw_findings if f.file],
        )
    prior_blockers, kept = _apply_waivers(prior_blockers, kept, raw_findings, provider)
    outcome = cap_review_outcome(
        classify_review_outcome(
            [_AsFindingLike(f) for f in kept],
            [f.name for f in failures],
            cfg.mode,
            prior_blockers=prior_blockers.labels(),
            prior_waived=prior_blockers.waiver_labels(),
        ),
        cfg.approval_ceiling,
    )
    outcome = _block_approval_on_unreviewed_files(outcome, diff)

    # Phase 3.5: render the token-usage block and (separately) its optional
    # high-usage warning line (#758; both fail-soft, "" disables insertion).
    usage_block = ""
    if token_table_renderer is not None:
        try:
            usage_block = token_table_renderer(
                successes, sarif_elapsed_s,
                judge_tokens.input_tokens, judge_tokens.output_tokens,
                judge_tokens.cache_creation_tokens, judge_tokens.cache_read_tokens,
                judge_tokens.model,
            )
        except Exception as exc:
            logger.warning(
                "token table renderer raised (head_sha=%s): %s",
                diff.head_sha, exc, exc_info=True,
            )

    usage_warning = ""
    if usage_warning_renderer is not None:
        try:
            usage_warning = usage_warning_renderer(
                successes, sarif_elapsed_s,
                judge_tokens.input_tokens, judge_tokens.output_tokens,
                judge_tokens.cache_creation_tokens, judge_tokens.cache_read_tokens,
                judge_tokens.model,
            )
        except Exception as exc:
            logger.warning(
                "usage warning renderer raised (head_sha=%s): %s",
                diff.head_sha, exc, exc_info=True,
            )
    # The notice names the open earlier blockers. It also keeps them readable
    # by the next run after this body replaces the one that listed them.
    blocker_notice = render_notice(prior_blockers)
    if blocker_notice:
        usage_warning = blocker_notice + ("\n\n" + usage_warning if usage_warning else "")
    # The waived list is visible to the reviewers, and the waivers marker carries the
    # records themselves, so the next run still honors them.
    waived_notice = render_waived_notice(prior_blockers.honored_waivers.values())
    if waived_notice:
        usage_warning = waived_notice + ("\n\n" + usage_warning if usage_warning else "")

    # GHSA-2p82-w46c-x48v: say in the review body how many findings suppression
    # rules hid, and which rules. It joins the warnings segment, so no provider changes.
    usage_warning = _with_suppression_notice(usage_warning, suppressed_count, suppressed_ids)
    # The notice goes in whatever the review event is. A run that ends in
    # REQUEST_CHANGES has no APPROVE to downgrade, but a later slash verdict
    # that clears every finding must still not approve over the unread files.
    if diff.unreviewed_text_files:
        veto_notice = _unreviewed_files_notice(diff.unreviewed_text_files)
        usage_warning = f"{usage_warning}\n\n{veto_notice}" if usage_warning else veto_notice

    # Phase 4: post summary then findings (AC5 ordering).
    #
    # When summary_text is empty (incremental run — summarizer was skipped),
    # advance the SHA watermark in the existing summary comment rather than
    # overwriting its body with the fallback "## AI Review" placeholder.
    # On the first review (no existing comment) summary_text will always be
    # non-empty, so advance_sha_watermark is never called when there is nothing
    # to advance.
    # On incremental runs (summary_text empty) we do NOT advance the watermark
    # here. If we did, and post_findings then failed, the durable summary
    # comment's sha= marker would have moved forward while the findings for
    # the in-flight commits were never posted — the next incremental run would
    # silently skip those commits. Defer the advance to after post_findings.ok
    # so the run is all-or-nothing, mirroring the resolve_stale gating at
    # Phase 5 (#493).
    try:
        if not summary_text:
            # Incremental run — don't overwrite the existing summary body.
            # Treat as a successful no-op so findings can still be posted.
            summary_result = SummaryResult(
                comment_id=None, created=False, updated=False
            )
        else:
            summary_result = provider.post_summary(
                summary_text, diff.head_sha
            )
    except RetryExhaustedError as exc:
        err = f"post_summary retry exhausted: {exc}"
        logger.error(err)
        summary_result = SummaryResult(
            comment_id=None, created=False, updated=False, error=err
        )
    findings_result: FindingsResult | None = None
    if summary_result.ok:
        try:
            findings_result = provider.post_findings(
                kept,
                diff,
                event=outcome.event,
                failed_agents=[_failed_agent_label(f) for f in failures],
                usage_block=usage_block,
                usage_warning=usage_warning,
                max_inline=cfg.max_inline,
                enable_suggestions=cfg.enable_suggestions,
                summary_comment_id=summary_result.comment_id,
            )
        except RetryExhaustedError as exc:
            err = f"post_findings retry exhausted: {exc}"
            logger.error(err)
            findings_result = FindingsResult(
                review_id=None,
                inline_posted=0,
                body_findings=len(kept),
                event=outcome.event,
                error=err,
            )
    else:
        logger.error(
            "post_summary failed (%s); skipping findings post", summary_result.error
        )
        findings_result = FindingsResult(
            review_id=None,
            inline_posted=0,
            body_findings=len(kept),
            event=outcome.event,
            error=f"skipped: summary post failed ({summary_result.error})",
        )

    # Incremental-run watermark advance (#493): only after post_findings
    # succeeded end-to-end. On failure, the watermark stays at the prior SHA
    # so the next run re-diffs from the right baseline and re-attempts the
    # missed findings. `skipped` (GitHub canonical-review reuse only) means
    # this run made no write at all because a newer run's push already
    # advanced the PR's head past this run's diff -- advancing the watermark
    # to this run's now-stale diff.head_sha here could regress the
    # incremental-diff baseline backward past what that newer run already set.
    if (
        not summary_text
        and findings_result is not None
        and findings_result.ok
        and not findings_result.skipped
    ):
        try:
            advanced = provider.advance_sha_watermark(diff.head_sha)
            if not advanced:
                logger.warning(
                    "orchestrate: advance_sha_watermark returned False "
                    "(no existing summary comment or no-op replacement) for head_sha=%s; "
                    "next incremental run may re-diff from an older baseline",
                    diff.head_sha,
                )
        except RetryExhaustedError as exc:
            logger.error(
                "advance_sha_watermark retry exhausted: %s; "
                "next incremental run will re-diff from the prior baseline", exc,
            )

    # Phase 5: stale cleanup runs only after a successful post.
    stale_result: StaleResult | None = None
    findings_failed = findings_result is not None and not findings_result.ok
    if summary_result.ok and not findings_failed:
        try:
            posted_review_id = findings_result.review_id if findings_result is not None else None
            stale_result = provider.resolve_stale(
                current_review_id=posted_review_id,
                scope=StaleScope.from_diff(diff.diff_text, full=not cfg.is_incremental),
            )
        except RetryExhaustedError as exc:
            # Partial progress (threads resolved before the error) is lost here
            # because providers raise before returning a partial StaleResult.
            # Callers see the error in StaleResult.errors; the review itself
            # is still considered successful (summary + findings were posted).
            stale_result = StaleResult(errors=(str(exc),))
    elif findings_failed:
        assert findings_result is not None
        logger.warning(
            "post_findings failed (%s); skipping stale cleanup", findings_result.error
        )

    return ReviewResult(
        findings=kept,
        outcome=outcome,
        failed_agents=failures,
        summary=summary_result,
        findings_post=findings_result,
        stale=stale_result,
        agent_results=successes,
        agent_yield=agent_yield,
        sarif_elapsed_s=sarif_elapsed_s,
        judge_input_tokens=judge_tokens.input_tokens,
        judge_output_tokens=judge_tokens.output_tokens,
        judge_cache_creation_tokens=judge_tokens.cache_creation_tokens,
        judge_cache_read_tokens=judge_tokens.cache_read_tokens,
        judge_model=judge_tokens.model,
    )


class _AsFindingLike:
    """Adapter so a `Finding` can be passed to outcome's `_FindingLike` Protocol.

    Outcome's Protocol declares `severity: str`; Finding's
    `Literal["Critical","High","Medium","Low"]` is a subtype but mypy treats
    Protocol attrs as invariant. This adapter is a one-line bridge.

    #802 asked to delete this alongside the (unrelated) extra_findings
    circular-import cleanup. Kept deliberately: outcome.py's `severity: str`
    is intentionally loose, not an oversight -- `tests/python/review/
    test_outcome.py` relies on it accepting arbitrary non-canonical severity
    strings (e.g. "info", "warning") via its own local fixture class, so
    narrowing the Protocol to Finding's `Literal` to allow passing `Finding`
    directly would either break that test's typing or require touching
    outcome.py's public contract -- both outside this issue's dispatch/
    orchestration/token-reporting scope. Verified removing this class
    outright fails mypy (`list[Finding]` vs `Sequence[_FindingLike]`).
    """

    __slots__ = ("severity",)

    def __init__(self, f: Finding) -> None:
        self.severity: str = f.severity
