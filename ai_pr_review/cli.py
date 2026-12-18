"""CLI entry point for the AI PR Review Python engine.

Subcommands:
- `compute`: run the compute phase only, writing a JSON payload to
  AI_PR_REVIEW_COMPUTE_OUTPUT. Retained for backwards compatibility.
- `review`: end-to-end pipeline (compute -> dispatch agents ->
  extract findings -> outcome -> post via VcsProvider).
- `slash`: handle one ``/ai-pr-review`` comment command.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
import click
from pydantic import ValidationError

from ai_pr_review.config import ConfigError, ReviewConfig
from ai_pr_review.logging import generate_correlation_id, setup_logging
from ai_pr_review.orchestrate import ReviewResult
from ai_pr_review.review.compute import run_compute
from ai_pr_review.review.preflight import FORK_SUMMARY_NOTICE
from ai_pr_review.review.preflight import run_issue_linker as _run_issue_linker
from ai_pr_review.review.preflight import run_summarizer as _run_summarizer
from ai_pr_review.review.reporting import (
    build_cost_ceiling_notice as _build_cost_ceiling_notice,
)
from ai_pr_review.review.reporting import (
    build_full_token_table as _build_full_token_table,
)
from ai_pr_review.review.reporting import (
    build_high_usage_warning as _build_high_usage_warning,
)
from ai_pr_review.review.reporting import (
    build_token_table_accordion as _build_token_table_accordion,
)
from ai_pr_review.review.reporting import ci_run_url as _ci_run_url
from ai_pr_review.review.reporting import (
    compute_token_totals as _compute_token_totals,
)
from ai_pr_review.review.reporting import (
    emit_post_failure_annotation as _emit_post_failure_annotation,
)
from ai_pr_review.review.reporting import emit_review_result as _emit_review_result
from ai_pr_review.review.reporting import (
    render_token_usage_block as _render_token_usage_block,
)
from ai_pr_review.review.reporting import write_step_summary as _write_step_summary
from ai_pr_review.vcs import ProviderConfigError

if TYPE_CHECKING:
    from ai_pr_review.agents.dispatch import AgentResult as _AgentResult
    from ai_pr_review.llm.base import LLMRequest, LLMResponse
    from ai_pr_review.review.runtime import ReviewRuntime, SkipPlan
    from ai_pr_review.vcs import GitHubProvider

logger = logging.getLogger(__name__)


def _secret_set(config: ReviewConfig) -> frozenset[str]:
    """Return non-empty credential values from config for Layer 3 secret masking."""
    return frozenset(
        v for v in (
            config.anthropic_api_key,
            config.openai_api_key,
            config.google_api_key,
            config.bedrock_api_key,
            config.gh_token,
            config.gitlab_token,
            config.bitbucket_api_token,
            config.ci_job_token,
        )
        if v
    )


@click.group()
def cli() -> None:
    """AI PR Review — Python compute engine."""


@cli.command()
@click.option(
    "--output",
    envvar="AI_PR_REVIEW_COMPUTE_OUTPUT",
    default="",
    help="Path to write compute output JSON (defaults to AI_PR_REVIEW_COMPUTE_OUTPUT env var).",
)
def compute(output: str) -> None:
    """Run the compute phase (diff, manifest, findings) and write handoff JSON."""
    try:
        config = ReviewConfig.from_env()
    except (ConfigError, ValidationError) as exc:
        click.echo(f"Configuration error: {exc}", err=True)
        sys.exit(1)

    correlation_id = os.environ.get("AI_PR_REVIEW_CORRELATION_ID") or generate_correlation_id()
    os.environ["AI_PR_REVIEW_CORRELATION_ID"] = correlation_id
    setup_logging(config.log_format, config.log_level, correlation_id, secrets=_secret_set(config))

    payload = run_compute(config)

    if not output:
        # No output file configured — print to stdout for debugging.
        click.echo(json.dumps(payload, indent=2))
        return

    try:
        with open(output, "w") as fh:
            json.dump(payload, fh, indent=2)
        click.echo(f"Compute output written to {output}", err=True)
    except OSError as exc:
        click.echo(f"ERROR: could not write compute output: {exc}", err=True)
        sys.exit(1)


def _post_policy_gate_check_run(runtime: ReviewRuntime) -> None:
    """Post the ``ai-pr-review/policy-gate`` check run for the matched
    policy.yml route's ``require`` field (see docs/policy.md). No-op when
    no route requirement applies to this PR, or when the provider isn't
    GitHub (GitHub-only for v1 — no check-run equivalent is wired for
    GitLab/Bitbucket). Fail-soft: a posting failure is logged and must
    never affect the review's own exit code.

    Each invocation posts its own check run for the current head_sha, and
    the newest run for the name wins in the Checks tab. Runs do not finish
    in the order they started (#979: a slow automatic quick review can
    finish after `/ai-pr-review review-full` already posted `success`), so
    a run that would post `action_required` first looks for an existing
    `success` on the same head_sha and re-posts that instead, then re-checks
    once after posting to close the window where `review-full` lands
    between the lookup and the post. Both lookups are fail-soft: if they
    error, the run posts what it computed, as it did before #979.
    """
    if runtime.policy_gate_required is None:
        return
    from ai_pr_review.vcs import GitHubProvider  # noqa: PLC0415

    if not isinstance(runtime.provider, GitHubProvider):
        logger.info(
            "policy-gate: 'require: %s' set but provider is not GitHub; "
            "skipping check run (GitHub-only, see docs/policy.md)",
            runtime.policy_gate_required,
        )
        return
    gate_name = "ai-pr-review/policy-gate"
    required = runtime.policy_gate_required
    provider = runtime.provider

    def _post_success(summary: str) -> bool:
        return provider.post_check_run(
            head_sha=runtime.head_sha,
            name=gate_name,
            conclusion="success",
            title=f"'{required}' review tier satisfied",
            summary=summary,
        )

    def _already_satisfied() -> bool:
        # Fail-soft in depth: the provider method already returns None
        # instead of raising, so this only guards against a provider that
        # breaks that contract. A failed lookup means "unknown", which is
        # treated as not satisfied so the gate is still posted.
        try:
            conclusions = provider.list_check_run_conclusions(runtime.head_sha, gate_name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("policy-gate: prior-run lookup raised: %s", exc)
            return False
        return "success" in (conclusions or [])

    carried_over = (
        "A successful `ai-pr-review/policy-gate` check already exists for this "
        "commit (for example from `/ai-pr-review review-full`), so this run "
        "leaves the gate satisfied."
    )
    try:
        if runtime.policy_gate_satisfied:
            ok = _post_success(
                f"This run satisfies the '{required}' review tier "
                "required by the matched .github/ai-pr-review/policy.yml route."
            )
        elif _already_satisfied():
            ok = _post_success(carried_over)
        else:
            ok = provider.post_check_run(
                head_sha=runtime.head_sha,
                name=gate_name,
                conclusion="action_required",
                title=f"'{required}' review tier required",
                summary=(
                    f"The matched .github/ai-pr-review/policy.yml route requires the "
                    f"'{required}' review tier before merge, and this "
                    "run did not run at that tier. Comment `/ai-pr-review review-full` on "
                    "this PR (or add the `ai-review-full` label) to satisfy it."
                ),
            )
            # A satisfied run may have posted between the lookup above and
            # this post. Re-check once and, if so, put `success` back on top.
            if ok and _already_satisfied():
                ok = _post_success(carried_over)
    except Exception as exc:  # noqa: BLE001
        # post_check_run goes through the retrying client, which raises on
        # persistent 429/5xx and on transport errors. The caller runs this
        # before the telemetry emit, so nothing here may propagate.
        logger.warning("policy-gate: posting the check run raised: %s", exc)
        return
    if not ok:
        logger.warning("policy-gate: failed to post check run (see provider errors)")


@cli.command()
def review() -> None:
    """Run the end-to-end review pipeline.

    Builds the VCS provider, runs compute -> dispatch -> post in one process.
    Reads configuration from environment variables (PR_NUMBER, BASE_REF,
    HEAD_SHA, GITHUB_REPOSITORY, etc.) and VCS_PROVIDER for selecting the
    posting target.

    Exit codes:
      0 — review posted successfully (or skipped cleanly, including a
          pre-flight cost-ceiling skip when AI_FAIL_ON_COST_CEILING is unset)
      1 — configuration / posting error
      2 — review posted but outcome is REQUEST_CHANGES or COMMENT (when
          AI_FAIL_ON_FINDINGS=true); or a pre-flight cost estimate exceeded
          AI_MAX_COST_USD (when AI_FAIL_ON_COST_CEILING=true) — see #24
    """
    try:
        config = ReviewConfig.from_env()
    except (ConfigError, ValidationError) as exc:
        click.echo(f"Configuration error: {exc}", err=True)
        sys.exit(1)

    correlation_id = os.environ.get("AI_PR_REVIEW_CORRELATION_ID") or generate_correlation_id()
    os.environ["AI_PR_REVIEW_CORRELATION_ID"] = correlation_id
    setup_logging(config.log_format, config.log_level, correlation_id, secrets=_secret_set(config))
    logger.info("review started")

    try:
        exit_code = anyio.run(_run_review_async, config)
    except ProviderConfigError as exc:
        logger.error("Provider configuration error: %s", exc)
        logger.debug("Provider configuration error detail", exc_info=True)
        click.echo(f"Provider configuration error: {exc}", err=True)
        sys.exit(1)
    except Exception as exc:  # noqa: BLE001 — top-level catch for clean exit
        import traceback
        logger.error("Unexpected error in review pipeline", exc_info=True)
        click.echo(f"ERROR: {exc!r}", err=True)
        click.echo(traceback.format_exc(), err=True)
        sys.exit(1)
    sys.exit(exit_code)


def _preflight_agent_results(
    usage: Sequence[tuple[str, str, int, LLMResponse]],
) -> list[_AgentResult]:
    """Turn recorded pr-summarizer and issue-linker calls into agent rows (#1055).

    The two preflight agents return only text, so their usage never reached
    ``result.agent_results``. These rows put them in the token table, the
    compact usage line, the high-usage warning, and ``COST_RECONCILE``, so
    every report counts the same agents as the pre-flight estimate.
    Each entry is ``(agent_name, model_id, max_tokens, response)``.
    """
    from ai_pr_review.agents.dispatch import AgentResult, TokenUsage

    return [
        AgentResult(
            name=name,
            output="",
            token_log=TokenUsage(
                input=resp.input_tokens,
                output=resp.output_tokens,
                cache_creation=resp.cache_creation_tokens,
                cache_read=resp.cache_read_tokens,
                model=model_id,
                thinking_tokens=resp.thinking_tokens,
            ),
            truncated=resp.stop_reason in ("max_tokens", "length", "MAX_TOKENS"),
            effective_max_tokens=max_tokens,
        )
        for name, model_id, max_tokens, resp in usage
    ]


def _settle_fork_budget(runtime: ReviewRuntime, totals: Any, incomplete: bool = False) -> None:
    """Settle the fork run's ledger entries (per-PR, story 17-6, and daily, story 17-7). Fail-soft:
    the run is over, so a failure leaves the reserved estimate charged, which is the safe direction.
    With no totals, a model that has no price, or an incomplete run (a failed agent or a refusal
    fallback, whose spend the totals may miss), the estimate stays. Each entry settles on its own."""
    budget, reservation = runtime.fork_budget, runtime.fork_reservation
    spend, spend_reservation = runtime.fork_spend, runtime.fork_spend_reservation
    if (budget is None or reservation is None) and (spend is None or spend_reservation is None):
        return
    if totals is None or totals.any_unknown:
        logger.warning(
            "fork budget: no priced totals (a model without a price, or no usage data), so the ledger "
            "entries keep the full estimate and may overcharge the PR and the daily pool"
        )
        return
    if incomplete:
        logger.warning(
            "fork budget: an agent failed or fell back to another model, so the totals may miss "
            "billed calls. The ledger entries keep the full estimate"
        )
        return
    from ai_pr_review.output_clamp import clamp_suspended
    from ai_pr_review.review.fork_budget import LedgerError, cents_from_units

    actual = cents_from_units(totals.cost_units)
    # The ledger entries are engine data, not review text. Written inside the output clamp they
    # would get the banner and the strict pass (``<!--`` becomes ``&lt;!--``), the entry would
    # no longer parse, and every later fork run would pause. Write them outside the clamp.
    with clamp_suspended():
        if budget is not None and reservation is not None:
            try:
                budget.settle(reservation, actual)
            except LedgerError as exc:
                logger.warning("fork budget: %s. The entry keeps the estimate.", exc)
        if spend is not None and spend_reservation is not None:
            try:
                spend.settle(spend_reservation, actual)
            except LedgerError as exc:
                logger.warning("fork spend: %s. The entry keeps the estimate.", exc)


async def _run_review_async(config: ReviewConfig) -> int:
    """Execute the review pipeline; return CLI exit code."""
    from ai_pr_review.output_clamp import output_clamp
    from ai_pr_review.review.runtime import SkipPlan, build_review_runtime

    runtime = await build_review_runtime(config)
    # A fork run posts inside the output clamp (story 17-11): the banner, the strict text pass and
    # the COMMENT cap apply to everything it posts or writes to the step summary.
    clamped = runtime.fork_output_clamp if isinstance(runtime, SkipPlan) else runtime.fork_profile is not None
    with output_clamp(clamped, repo=config.github_repository):
        return await _run_review_with_runtime(config, runtime)


async def _run_review_with_runtime(config: ReviewConfig, runtime: ReviewRuntime | SkipPlan) -> int:
    """Post the review (or the skip comment) for a prepared runtime; return CLI exit code."""
    from ai_pr_review.llm.client import call_llm
    from ai_pr_review.orchestrate import run_review
    from ai_pr_review.review.runtime import SkipPlan

    if isinstance(runtime, SkipPlan):
        click.echo(f"Skipping review: {runtime.reason}", err=True)
        try:
            resolved_cfg = config.resolve_models()
        except Exception:
            resolved_cfg = config

        # review_mode=="" is a valid sentinel on ReviewConfig meaning "not
        # explicitly set" (see config.py's _validate_review_mode docstring):
        # normally resolved to policy.yml's route or "quick" inside
        # build_review_runtime before a ReviewRuntime is returned. A SkipPlan
        # short-circuits before that resolution ever runs (issue #927), so
        # resolved_cfg.review_mode can still be "" here. No agents dispatch
        # on the skip path either way, so a plain "quick" default (skipping
        # policy.yml route matching, which needs a diff to route on -- one a
        # skip never has) is enough to satisfy classify_review_outcome's
        # mode validation without changing anything the skip path does.
        if not resolved_cfg.review_mode:
            resolved_cfg = resolved_cfg.model_copy(update={"review_mode": "quick"})

        # Honour AI_DRY_RUN on the skip path too (#896) -- previously ignored
        # here, so a dry-run invocation still posted a real skip comment
        # (with real findings, once #896 landed) despite the whole point of
        # dry-run being "assemble but don't post."
        if resolved_cfg.dry_run:
            click.echo("[dry-run] skip path — VCS posting suppressed", err=True)
            click.echo(f"[dry-run] skip reason: {runtime.reason}")
            click.echo(f"[dry-run] extra findings: {len(runtime.extra_findings)}")
            if resolved_cfg.telemetry_enabled:
                try:
                    await _emit_telemetry(
                        None, resolved_cfg, outcome_override="dry_run",
                        is_incremental=runtime.is_incremental,
                    )
                except Exception as _tel_exc:
                    logger.warning("[ai-pr-review] dry-run telemetry failed: %s", _tel_exc)
            return 0

        result = await _orchestrate_skip(runtime, config=resolved_cfg)
        _emit_post_failure_annotation(result)
        # #24: a pre-flight cost-ceiling skip always aborts before any LLM
        # call, but only becomes a CI failure (exit 2, mirroring
        # fail_on_findings' own opt-in exit code) when the operator has
        # explicitly opted in via AI_FAIL_ON_COST_CEILING -- otherwise one
        # unusually large PR shouldn't break a required status check.
        cost_ceiling_failed = (
            runtime.is_cost_ceiling_skip and resolved_cfg.fail_on_cost_ceiling and result.ok
        )
        # #1056: a context-window skip has its own opt-in, because it is
        # not about cost.
        context_window_failed = (
            runtime.is_context_window_skip and resolved_cfg.fail_on_context_window and result.ok
        )
        # A fork-gate pause has its own opt-in, so a required check can refuse an unapproved fork.
        fork_gate_failed = runtime.is_fork_gate_skip and resolved_cfg.fail_on_fork_gate and result.ok
        # #896: a skip can now carry real findings (analyzer/SARIF, computed
        # before the ceiling check). AI_FAIL_ON_FINDINGS applies to them the
        # same way it does on a normal run -- reads the classifier's
        # may_approve verdict, same as the non-skip path below, not the
        # posted event (which a configured approval_ceiling can already
        # change independently).
        fail_on_findings_failed = resolved_cfg.fail_on_findings and not result.outcome.may_approve
        if config.telemetry_enabled:
            # #848 follow-up: previously always "skipped" regardless of exit
            # code, so a consumer querying telemetry could not distinguish a
            # cost-ceiling skip that will fail CI (exit 2) from the ordinary
            # exit-0 skip path -- both reported the identical outcome string.
            if cost_ceiling_failed:
                outcome_override = "skipped_cost_ceiling_failed"
            elif context_window_failed:
                outcome_override = "skipped_context_window_failed"
            elif fork_gate_failed:
                outcome_override = "skipped_fork_gate_failed"
            elif fail_on_findings_failed:
                outcome_override = "skipped_fail_on_findings_failed"
            else:
                outcome_override = "skipped"
            await _emit_telemetry(result, resolved_cfg, 0, outcome_override=outcome_override)
        if cost_ceiling_failed or context_window_failed or fork_gate_failed or fail_on_findings_failed:
            return 2
        return 0 if result.ok else 1

    # Use the post-resolve_models() config stored on the runtime for all downstream use.
    rc = runtime.config

    # Bind LLM call to the configured provider.
    async def _llm_call(req: LLMRequest) -> LLMResponse:
        return await call_llm(req, rc.provider)

    from ai_pr_review.review.preflight import should_run_issue_linker, should_run_summarizer

    # #1055: the pr-summarizer and issue-linker return only text, so their
    # token usage never reached result.agent_results. Record it here and add
    # it back as agent rows, so the token table, the usage line, the
    # high-usage warning and COST_RECONCILE count the same agents as the
    # pre-flight estimate.
    _preflight_usage: list[tuple[str, str, int, LLMResponse]] = []

    def _preflight_recorder(agent_name: str) -> Callable[[LLMRequest], Awaitable[LLMResponse]]:
        async def _call(req: LLMRequest) -> LLMResponse:
            resp = await _llm_call(req)
            _preflight_usage.append((agent_name, req.model_id, req.max_tokens, resp))
            return resp

        return _call

    def _with_preflight(results: Sequence[_AgentResult]) -> list[_AgentResult]:
        return [*results, *_preflight_agent_results(_preflight_usage)]

    # Run pr-summarizer on first review (fail-soft; skip on incremental runs).
    # Also skip if the consumer has excluded it via the agents denylist or allowlist.
    # should_run_summarizer (#848) is the single source of this gate, shared
    # with review/runtime.py's pre-flight cost estimate so the two can never
    # silently disagree about whether this agent will actually run.
    summary_text = runtime.summary_prefix
    # A fork run (a fork profile is present) runs neither agent: their input is the commit log,
    # the branch name and the open-issue titles, which the fork author controls (story 17-10).
    fork_run = runtime.fork_profile is not None
    if fork_run and not runtime.is_incremental:
        # Keep the summary comment non-empty. An empty one reads as an incremental run and
        # leaves the SHA watermark with no comment to live in.
        summary_text += FORK_SUMMARY_NOTICE
    if should_run_summarizer(
        is_incremental=runtime.is_incremental, agents=rc.agents, exclude_agents=rc.exclude_agents,
        fork_run=fork_run,
    ):
        summary_text += await _run_summarizer(
            diff_text=runtime.diff.diff_text,
            manifest_text=runtime.manifest_text,
            base_ref=runtime.base_ref,
            script_dir=runtime.script_dir,
            model=rc.model_standard,
            temperature=rc.temperature,
            # Bitbucket Cloud renders no HTML at all (issue #703), so the
            # walkthrough must stay a flat table there.
            collapse_walkthrough=rc.vcs_provider != "bitbucket",
            suppress_walkthrough=rc.suppress_walkthrough,
            llm_call=_preflight_recorder("pr-summarizer"),
        )

    # Run issue-linker on first review in full mode when the VCS provider is GitHub.
    # rc.vcs_provider is the VCS provider (github/bitbucket/gitlab); rc.provider is
    # the AI provider (anthropic/openai/bedrock/etc). The guard here avoids a wasted
    # LLM call on non-GitHub repos because the prompt checks for "github" and returns
    # NONE immediately otherwise.
    # Also skip if the consumer has excluded it via the agents denylist or allowlist.
    # Fail-soft: if it returns NONE or errors, summary_text is unchanged.
    if should_run_issue_linker(
        is_incremental=runtime.is_incremental,
        review_mode=rc.review_mode,
        vcs_provider=rc.vcs_provider,
        agents=rc.agents,
        exclude_agents=rc.exclude_agents,
        fork_run=fork_run,
    ):
        issue_linker_md = await _run_issue_linker(
            manifest_text=runtime.manifest_text,
            base_ref=runtime.base_ref,
            script_dir=runtime.script_dir,
            provider=rc.vcs_provider,
            github_repository=rc.github_repository,
            model=rc.model_standard,
            temperature=rc.temperature,
            llm_call=_preflight_recorder("issue-linker"),
        )
        if issue_linker_md:
            summary_text += "\n\n" + issue_linker_md

    def _token_renderer(
        successes: Sequence[_AgentResult],
        _sarif_elapsed_unused: float | None,
        judge_input_tokens: int,
        judge_output_tokens: int,
        judge_cache_creation_tokens: int,
        judge_cache_read_tokens: int,
        judge_model: str,
    ) -> str:
        """Bare usage_block payload for the review comment (#758), per
        rc.token_usage_display -- the mode-independent USAGE_MARKER wrapping
        is applied per-provider, not here (each provider decides its own
        marker form and where it belongs relative to any provider-specific
        transform, e.g. Bitbucket's accordion-stripping).

        Delegates the actual per-mode branching to
        reporting.render_token_usage_block (#802), which consolidates what
        used to be duplicated inline here.
        """
        return _render_token_usage_block(
            _with_preflight(successes), runtime.sarif_elapsed_s, runtime.script_dir,
            mode=rc.token_usage_display,
            effective_max_tokens=runtime.dispatch_context.max_tokens_per_agent,
            judge_input_tokens=judge_input_tokens,
            judge_output_tokens=judge_output_tokens,
            judge_cache_creation_tokens=judge_cache_creation_tokens,
            judge_cache_read_tokens=judge_cache_read_tokens,
            judge_model=judge_model,
            run_url=_ci_run_url(),
        )

    def _usage_warning_renderer(
        successes: Sequence[_AgentResult],
        _sarif_elapsed_unused: float | None,
        judge_input_tokens: int,
        judge_output_tokens: int,
        judge_cache_creation_tokens: int,
        judge_cache_read_tokens: int,
        judge_model: str,
    ) -> str:
        """Warning segment appended after the usage payload, independent of
        _token_renderer's payload -- see protocol.py's post_findings
        docstring for why the two are never combined into one string.

        Two warnings share this slot. The high-usage warning (#758) is
        silent under token-usage-display: off, matching "no token-usage
        content in the comment at all." The cost-ceiling-not-enforced
        notice (#977) is not: it reports a safety setting that is not doing
        its job, so it is shown in every display mode.
        """
        parts = [
            (
                f"> **policy.yml ignored:** {runtime.policy_ignored_reason}. "
                "This review used the default settings."
                if runtime.policy_ignored_reason
                else ""
            ),
            _build_cost_ceiling_notice(
                runtime.cost_ceiling_unenforced_models,
                pricing_missing=runtime.cost_ceiling_pricing_missing,
                ceiling_usd=rc.max_cost_usd,
                check_failed=runtime.cost_ceiling_check_failed,
            ),
            runtime.not_reviewed_notice,
        ]
        if rc.token_usage_display != "off":
            # The high-usage warning is optional. If computing it raises, the
            # safety notice built above must still be returned.
            try:
                totals = _compute_token_totals(
                    _with_preflight(successes), runtime.script_dir,
                    effective_max_tokens=runtime.dispatch_context.max_tokens_per_agent,
                    judge_input_tokens=judge_input_tokens,
                    judge_output_tokens=judge_output_tokens,
                    judge_cache_creation_tokens=judge_cache_creation_tokens,
                    judge_cache_read_tokens=judge_cache_read_tokens,
                    judge_model=judge_model,
                )
                parts.append(_build_high_usage_warning(totals, rc.token_usage_warn_usd))
            except Exception as exc:
                logger.warning("high-usage warning could not be computed: %s", exc)
        return "\n\n".join(p for p in parts if p)

    # Honour AI_DRY_RUN — assemble is complete but skip VCS posting.
    if rc.dry_run:
        click.echo("[dry-run] review complete — VCS posting suppressed", err=True)
        click.echo(
            f"[dry-run] diff: {len(runtime.diff.diff_text.splitlines())} lines, "
            f"{len(runtime.agents)} agents selected"
        )
        click.echo(f"[dry-run] summary_text length: {len(summary_text)} chars")
        if rc.telemetry_enabled:
            try:
                await _emit_telemetry(None, rc, outcome_override="dry_run",
                                      is_incremental=runtime.is_incremental)
            except Exception as _tel_exc:
                logger.warning("[ai-pr-review] dry-run telemetry failed: %s", _tel_exc)
        return 0

    result = await run_review(
        diff=runtime.diff,
        summary_text=summary_text,
        agents=runtime.agents,
        llm_call=_llm_call,
        dispatch_context=runtime.dispatch_context,
        provider=runtime.provider,
        config=runtime.orch_config,
        token_table_renderer=_token_renderer,
        usage_warning_renderer=_usage_warning_renderer,
    )

    # #848: estimate-vs-actual cost reconciliation. The pre-flight
    # COST_ESTIMATE (runtime.py) was previously never compared against what
    # the run actually cost, so there was no way to tell whether the
    # estimate's known bias (full output-token caps assumed, no prompt
    # caching modeled) was drifting the estimate systematically high or low
    # in practice. Logged only when a pre-flight estimate was actually
    # computed (it can be None on fail-soft estimation failure); actual
    # totals reuse the same compute_token_totals() the token table itself
    # renders from, so this can never disagree with what a reader of the
    # table sees.
    _actual_totals = None
    if runtime.pre_flight_cost_estimate_units is not None:
        _actual_totals = _compute_token_totals(
            _with_preflight(result.agent_results), runtime.script_dir,
            effective_max_tokens=runtime.dispatch_context.max_tokens_per_agent,
            judge_input_tokens=result.judge_input_tokens,
            judge_output_tokens=result.judge_output_tokens,
            judge_cache_creation_tokens=result.judge_cache_creation_tokens,
            judge_cache_read_tokens=result.judge_cache_read_tokens,
            judge_model=result.judge_model,
        )
        if _actual_totals is not None:
            from ai_pr_review.pricing import format_cost as _format_cost

            logger.warning(
                "COST_RECONCILE estimate=%s actual=%s delta=%s",
                _format_cost(runtime.pre_flight_cost_estimate_units),
                _format_cost(_actual_totals.cost_units),
                _format_cost(_actual_totals.cost_units - runtime.pre_flight_cost_estimate_units),
            )

    # Story 17-6: replace the fork run's reserved estimate with the actual cost.
    _settle_fork_budget(
        runtime,
        _actual_totals,
        incomplete=bool(result.failed_agents)
        or any(r.fallback_from_model for r in result.agent_results),
    )

    # Full per-agent breakdown, always echoed to the CI job log regardless of
    # provider (#758) -- GitLab and Bitbucket have no GITHUB_STEP_SUMMARY
    # equivalent, so this is the only durable place their operators can
    # reach it once the default review-comment display is the compact line
    # rather than the full table. Skipped under token-usage-display: off,
    # matching "no token-usage content" for that mode.
    token_table_full = (
        _build_full_token_table(
            _with_preflight(result.agent_results), runtime.sarif_elapsed_s, runtime.script_dir,
            effective_max_tokens=runtime.dispatch_context.max_tokens_per_agent,
            judge_input_tokens=result.judge_input_tokens,
            judge_output_tokens=result.judge_output_tokens,
            judge_cache_creation_tokens=result.judge_cache_creation_tokens,
            judge_cache_read_tokens=result.judge_cache_read_tokens,
            judge_model=result.judge_model,
        )
        if rc.token_usage_display != "off" else ""
    )
    _emit_review_result(
        result, base_ref=runtime.base_ref, head=runtime.head_sha,
        token_table_full=token_table_full,
    )
    _write_step_summary(
        result, runtime, summary_text,
        token_table_md=_build_token_table_accordion(
            result.agent_results, runtime.sarif_elapsed_s, runtime.script_dir,
            effective_max_tokens=runtime.dispatch_context.max_tokens_per_agent,
            judge_input_tokens=result.judge_input_tokens,
            judge_output_tokens=result.judge_output_tokens,
            judge_cache_creation_tokens=result.judge_cache_creation_tokens,
            judge_cache_read_tokens=result.judge_cache_read_tokens,
            judge_model=result.judge_model,
        ),
    )
    _emit_post_failure_annotation(result)

    # #1056: a run that posted only the "prompt too long" skip comment did not
    # review the PR, so it must not satisfy the policy gate. The pre-flight
    # skip returns before this point for the same reason.
    if result.ok and result.context_window_rejected is not True:
        _post_policy_gate_check_run(runtime)

    if rc.telemetry_enabled:
        # Same outcome names as the pre-flight context-window skip above.
        rejected_outcome = ""
        if result.context_window_rejected is True:
            if rc.fail_on_context_window:
                rejected_outcome = "skipped_context_window_failed"
            elif rc.fail_on_findings and not result.outcome.may_approve:
                # Analyzer findings on the skip can fail CI the same way, and
                # the pre-flight skip reports it with this outcome name.
                rejected_outcome = "skipped_fail_on_findings_failed"
            else:
                rejected_outcome = "skipped"
        await _emit_telemetry(result, rc, runtime.feedback_entries_count, runtime.sarif_elapsed_s,
                              is_incremental=runtime.is_incremental,
                              outcome_override=rejected_outcome)

    if not result.ok:
        return 1
    # #1056: the provider rejected every prompt as too long. The skip comment is
    # posted by now. Same opt-in as the pre-flight context-window skip, so
    # AI_FAIL_ON_CONTEXT_WINDOW gives exit 2 and the default stays exit 0
    # unless AI_FAIL_ON_FINDINGS is set, which exits 2 on the incomplete outcome.
    if result.context_window_rejected is True and rc.fail_on_context_window:
        return 2
    # #858: reads may_approve (the classifier's severity verdict), not
    # event (what actually got posted), so a configured approval_ceiling
    # never changes this exit code -- see ReviewOutcome.may_approve's
    # docstring. Provably equivalent to the old `event in (...)` check for
    # every outcome reachable with the default ceiling.
    if rc.fail_on_findings and not result.outcome.may_approve:
        return 2
    return 0


async def _emit_telemetry(
    result: ReviewResult | None,
    config: ReviewConfig,
    feedback_entries_count: int = 0,
    sarif_elapsed_s: float | None = None,
    *,
    is_incremental: bool = False,
    outcome_override: str = "",
) -> None:
    """Assemble and emit a telemetry event (fail-soft on any error).

    When ``result`` is None (skip or dry-run paths), all agent-dependent fields
    default to zero/empty so a single call site covers all three paths.
    """
    import datetime
    from collections import Counter

    from ai_pr_review.agents.dispatch import AgentResult as _AgentResult
    from ai_pr_review.agents.dispatch import FailedAgent as _FailedAgent
    from ai_pr_review.telemetry import TelemetryEvent, emit_telemetry

    try:
        token_usage_by_agent: dict[str, dict[str, object]] = {}
        agent_results = result.agent_results if result is not None else []
        failed_agents = result.failed_agents if result is not None else []
        findings = result.findings if result is not None else []
        # isinstance guard: a skip or dry-run has no result, and a test double
        # may not carry the field. The event must still serialize.
        raw_yield = getattr(result, "agent_yield", None)
        agent_yield = dict(raw_yield) if isinstance(raw_yield, dict) else {}
        if result is not None and not isinstance(raw_yield, dict):
            logger.warning(
                "[ai-pr-review] telemetry: agent_yield is %s, not a dict; sending none",
                type(raw_yield).__name__,
            )

        for ar in agent_results:
            if isinstance(ar, _AgentResult) and ar.token_log is not None:
                tl = ar.token_log
                token_usage_by_agent[ar.name] = {
                    "input": tl.input,
                    "output": tl.output,
                    "cache_creation": tl.cache_creation,
                    "cache_read": tl.cache_read,
                    "model": tl.model,
                    "thinking_tokens": tl.thinking_tokens,
                    "stop_reason": ar.stop_reason,
                }

        findings_by_severity: dict[str, int] = dict(Counter(f.severity for f in findings))
        outcome = outcome_override or (result.outcome.event if result is not None else "")

        telemetry_event = TelemetryEvent(
            correlation_id=os.environ.get("AI_PR_REVIEW_CORRELATION_ID", ""),
            timestamp=datetime.datetime.now(datetime.UTC).isoformat(),
            repository=config.github_repository,
            pr_number=str(config.pr_number),
            outcome=outcome,
            findings_count=len(findings),
            findings_by_severity=findings_by_severity,
            failed_agents=[f.name for f in failed_agents],
            token_usage_by_agent=token_usage_by_agent,
            agent_latency_ms={ar.name: ar.elapsed_ms for ar in agent_results},
            sarif_elapsed_s=sarif_elapsed_s,
            learning_store_entries_loaded=feedback_entries_count,
            telemetry_schema_version="4",
            provider=config.provider,
            model_standard=config.model_standard,
            model_premium=config.model_premium,
            review_mode=config.review_mode,
            is_incremental=is_incremental,
            failed_agent_latency_ms={
                f.name: f.elapsed_ms
                for f in failed_agents
                if isinstance(f, _FailedAgent)
            },
            agent_yield=agent_yield,
        )
    except Exception as exc:
        logger.warning("[ai-pr-review] telemetry assembly failed: %s", exc, exc_info=True)
        return
    try:
        await anyio.to_thread.run_sync(
            lambda: emit_telemetry(telemetry_event, sink=config.telemetry_sink)
        )
    except Exception as exc:
        logger.warning("[ai-pr-review] telemetry emission failed: %s", exc, exc_info=True)


async def _orchestrate_skip(
    plan: SkipPlan, *, config: ReviewConfig
) -> ReviewResult:
    """Convenience wrapper to call run_review() with only a skip path.

    #896: `plan` carries whatever `build_review_runtime` computed before the
    skip fired -- on a plain compute-phase skip (no changes / diff too
    large) that's nothing (empty defaults), but on a cost-ceiling skip it's
    the analyzer/SARIF findings, the real diff, and the suppression rules,
    all already in scope there. Building the OrchestrationConfig from those
    fields is what lets orchestrate.py's skip branch suppress/scope and post
    them instead of discarding them.
    """
    from ai_pr_review.agents.dispatch import DispatchContext
    from ai_pr_review.orchestrate import OrchestrationConfig, run_review
    from ai_pr_review.vcs.protocol import DiffContext

    diff_path = Path("/tmp/ai-review-skip-diff.txt")
    diff_path.write_text(plan.diff_text, encoding="utf-8")
    ctx = DispatchContext(
        script_dir=Path("."),
        mode=config.review_mode,
        diff_path=diff_path,
        provider=config.provider,
        standard_model=config.model_standard,
        premium_model=config.model_premium,
    )

    async def _no_llm(_req: object) -> object:
        raise RuntimeError("LLM call should not be invoked on skip path")

    return await run_review(
        diff=DiffContext(
            diff_text=plan.diff_text,
            head_sha=plan.head_sha or "0000000",
            unreviewed_text_files=plan.unreviewed_text_files,
        ),
        summary_text="",
        agents=[],
        llm_call=_no_llm,  # type: ignore[arg-type]
        dispatch_context=ctx,
        provider=plan.provider,
        config=OrchestrationConfig(
            mode=config.review_mode,  # type: ignore[arg-type]
            approval_ceiling="comment" if plan.fork_output_clamp else config.approval_ceiling,  # type: ignore[arg-type]
            suppression_rules=plan.suppression_rules,
            extra_findings=plan.extra_findings,
            analyzer_diff_scope=plan.analyzer_diff_scope,
            # The judge pass makes its own LLM call; never reachable here.
            enable_judge_pass=False,
        ),
        skip_reason=plan.reason,
    )



@cli.command()
@click.option(
    "--body",
    envvar="SLASH_COMMENT_BODY",
    default="",
    help="Raw comment body (defaults to SLASH_COMMENT_BODY env var).",
)
@click.option(
    "--source",
    envvar="SLASH_SOURCE",
    default="",
    help="Finding source tag (e.g. 'code-reviewer', 'sarif:bandit').",
)
@click.option(
    "--file",
    "file_path",
    envvar="SLASH_FILE",
    default="",
    help="File path the finding was on (may be empty).",
)
@click.option(
    "--rule-id",
    envvar="SLASH_RULE_ID",
    default="",
    help="Rule ID from the original finding (may be empty).",
)
@click.option(
    "--context-missing-reason",
    envvar="SLASH_CONTEXT_MISSING_REASON",
    default="",
    help="Why finding context could not be extracted (forwarded from GHA workflow output).",
)
def slash(body: str, source: str, file_path: str, rule_id: str, context_missing_reason: str) -> None:
    """Handle one /ai-pr-review comment command.

    Parses the comment body, dispatches to the appropriate handler, and
    prints the reply message to stdout.  The GitHub Actions step in
    slash-commands.yml captures stdout and posts it as a reply comment.

    Exit codes:
      0 — handled (or no-op / not a slash command)
      2 — parse error (unknown command / malformed)

    On a parse error, a short user-facing message (naming the unrecognized
    token and pointing at the documented grammar) is printed to stdout in
    addition to the technical message on stderr, so the calling workflow
    step can post it back as a reply instead of discarding the failure
    silently (issue #772). The technical stderr message is unchanged and
    still intended for the job log, not the PR comment.
    """
    from ai_pr_review.slash.handlers import parse_error_reply, run_slash_command
    from ai_pr_review.slash.parser import ParseError, parse_command

    if not body:
        # Nothing to do — not an error
        return

    result = parse_command(body)

    if result is None:
        # Not a slash command — silently ignore
        return

    if isinstance(result, ParseError):
        click.echo(f"slash: {result.message}", err=True)
        click.echo(parse_error_reply(result))
        sys.exit(2)

    try:
        config = ReviewConfig.from_env()
    except (ConfigError, ValidationError) as exc:
        click.echo(f"Configuration error: {exc}", err=True)
        sys.exit(1)

    correlation_id = os.environ.get("AI_PR_REVIEW_CORRELATION_ID") or generate_correlation_id()
    os.environ["AI_PR_REVIEW_CORRELATION_ID"] = correlation_id
    setup_logging(config.log_format, config.log_level, correlation_id, secrets=_secret_set(config))

    from ai_pr_review.feedback.store import make_store

    store = make_store(config)

    reply = run_slash_command(
        result,
        store,
        source=source,
        file=file_path,
        rule_id=rule_id,
        context_missing_reason=context_missing_reason,
    )
    if reply:
        click.echo(reply)


@cli.command("list-commands")
@click.option(
    "--comment-body",
    envvar="SLASH_COMMENT_BODY",
    default="",
    help="Raw comment body to scan for commands (defaults to SLASH_COMMENT_BODY env var).",
)
@click.option(
    "--families",
    required=True,
    help="Comma-separated canonical command names to include, e.g. "
    "'false-positive,wont-fix,fixed'. A command's canonical name normalizes "
    "the 'dismiss' alias to 'false-positive' (see SlashCommand.canonical_name), "
    "so 'false-positive' also matches lines typed as 'dismiss'.",
)
def list_commands(comment_body: str, families: str) -> None:
    """List every command line in a comment body matching one of --families.

    Prints a single JSON array to stdout: ``[{"command": "...", "finding_id":
    N_or_null, "line": "..."}, ...]`` -- one entry per qualifying line, in the
    order they appear. ``command`` is the literal token the user typed (e.g.
    "dismiss", not its canonical "false-positive"), suitable for passing
    straight back as `--command` to the `dismiss` subcommand. ``line`` is
    that single source line verbatim, suitable for passing as `--comment-body`
    so a re-parse of just that line extracts the right reason/finding-id/sha.

    Lines that don't start with the `/ai-pr-review` prefix, that fail to
    parse, or whose canonical command isn't in --families are silently
    omitted -- one malformed or unrelated line must never block its siblings
    (issue #733: a single comment can carry several independent commands).
    Never exits non-zero; an empty or absent body prints `[]`.
    """
    from ai_pr_review.slash.handlers import list_matching_commands

    click.echo(json.dumps(list_matching_commands(comment_body, families)))


@cli.command("parse-command")
@click.option(
    "--comment-body",
    envvar="SLASH_COMMENT_BODY",
    default="",
    help="Raw comment body; only the first line is inspected (defaults to "
    "SLASH_COMMENT_BODY env var).",
)
def parse_command_gate(comment_body: str) -> None:
    """Job-routing parse for slash-commands.yml (issue #821).

    Replaces three previously-independent shell `case`/`awk` "Parse command"
    steps (`handle-command`, `dismiss-finding`, `feedback-command`) with one
    shared entry point built on `ai_pr_review.slash.parser`'s
    `KNOWN_COMMANDS`/`parse_command` -- the same grammar the `slash`,
    `list-commands`, `dismiss`, and `dismiss-inline` subcommands already use.
    This is a job-routing classification, not the full slash-command grammar:
    it also recognizes `ai_pr_review.slash.parser.WORKFLOW_COMMANDS`
    (rescan/review-full/skip/help), a vocabulary the Python engine's
    feedback/dismiss pipeline never sees at all.

    Prints `key=value` lines to stdout only (safe for `>> $GITHUB_OUTPUT`);
    never exits non-zero for a malformed comment -- an unparseable or
    unrecognized first line is a normal outcome here (`unrecognized=true`),
    not a CLI failure.

    Keys emitted:
      command      -- the command token (lowercased, matching
                       SlashCommand.name's normalization), whenever the first
                       line has one at all -- whether or not it's recognized.
                       An alias in `WORKFLOW_COMMAND_ALIASES` (`full`, issue #995)
                       is printed as its canonical name (`review-full`).
                       Every consumer of this key compares it against
                       specific literal command names, so an unrecognized or
                       job-irrelevant value here is inert.
      valid         -- 'true' for a command this step's caller can act on
                       directly (WORKFLOW_COMMANDS, or any KNOWN_COMMANDS
                       entry other than 'feedback'); 'false' for 'feedback'
                       (a real command, but owned entirely by the
                       feedback-command job -- see KNOWN_COMMANDS's
                       docstring) and for anything unrecognized.
      unrecognized  -- 'true' only when the token is neither
                       WORKFLOW_COMMANDS nor a KNOWN_COMMANDS entry.
      finding_id    -- the numeric F<n> (or "[F<n>]") token immediately
                       following the command, for every KNOWN_COMMANDS entry
                       except 'feedback'; empty when absent. Bracket-form and
                       case handling match `parse_command`'s own `_FID_RE`.

    One normalization is deliberate relative to the three shell steps this
    replaces: `parse_command` lowercases the command token (`SlashCommand.
    name`), so e.g. "/ai-pr-review Dismiss" is now recognized the same as
    "/ai-pr-review dismiss". The old shell `case` statements were
    case-sensitive, so a mixed-case command previously either silently
    misrouted (handle-command's `*)` catch-all) or was forwarded verbatim to
    a downstream `click.Choice` (`ai-pr-review dismiss`/`dismiss-inline`'s
    `--command`, case-sensitive) that would then reject it outright. This
    normalization only ever widens acceptance of the existing, fixed command
    vocabulary -- it can never route a comment to a command that didn't
    already exist.
    """
    from ai_pr_review.slash.handlers import parse_command_gate_lines

    for line in parse_command_gate_lines(comment_body):
        click.echo(line)


def _build_github_provider_or_exit(command_label: str) -> GitHubProvider:
    """Build a `GitHubProvider` from env, or exit(1) with a `<label>: ...` message.

    Shared by the `dismiss` and `dismiss-inline` subcommands: both are
    GitHub-only (F-IDs and inline id-maps only exist on that provider). The
    actual construction logic lives in
    `ai_pr_review.slash.github_orchestration.resolve_github_provider` (#825); this wrapper
    only decides what to do on failure (exit 1), matching the CLI-level
    concern this module owns.
    """
    from ai_pr_review.slash.github_orchestration import GitHubProviderError, resolve_github_provider

    result = resolve_github_provider(command_label)
    if isinstance(result, GitHubProviderError):
        click.echo(result.message, err=True)
        sys.exit(1)
    return result


@cli.command()
@click.option(
    "--finding-id",
    envvar="SLASH_FINDING_ID",
    default=None,
    type=int,
    help="F<n> finding ID (defaults to SLASH_FINDING_ID env var). "
    "Omit to list active body-finding IDs instead of dismissing one.",
)
@click.option(
    "--actor",
    envvar="SLASH_ACTOR",
    required=True,
    help="GitHub login of the commenter (defaults to SLASH_ACTOR env var).",
)
@click.option(
    "--command",
    "command_name",
    envvar="SLASH_COMMAND",
    required=True,
    type=click.Choice(["dismiss", "false-positive", "wont-fix", "fixed"]),
    help="Slash command name (defaults to SLASH_COMMAND env var).",
)
@click.option(
    "--pr-number",
    envvar="SLASH_PR_NUMBER",
    required=True,
    type=int,
    help="Pull request number (defaults to SLASH_PR_NUMBER env var).",
)
@click.option(
    "--comment-body",
    envvar="SLASH_COMMENT_BODY",
    default="",
    help="Raw top-level comment body, used to extract the feedback reason "
    "and (for `fixed`) the optional commit SHA (defaults to "
    "SLASH_COMMENT_BODY env var). Re-parsed here with parse_command() rather "
    "than adding SHA extraction to the workflow's shell `awk` parser -- "
    "slash-commands.yml has no test coverage; this does.",
)
@click.option(
    "--enable-feedback-loop",
    envvar="AI_FEEDBACK_LOOP",
    default=False,
    type=bool,
    help="Whether to persist BODY-finding dismissals to the feedback store "
    "(defaults to AI_FEEDBACK_LOOP env var). When false, the finding is "
    "acknowledged but not recorded for future suppression. Ignored for "
    "`fixed`, which never writes to the feedback store regardless.",
)
@click.option(
    "--approve-allowed",
    envvar="SLASH_APPROVE_ALLOWED",
    default=False,
    type=bool,
    help="Whether the actor is trusted to trigger the PR-wide auto-approve "
    "escalation (issue #590) when this call clears the last active finding "
    "(defaults to SLASH_APPROVE_ALLOWED env var). The calling workflow "
    "sets this for org members with write access (verified with the API), a "
    "tighter bar than plain dismiss, which admits any user with write access. "
    "When false, dismissal still happens normally; only the extra approve step "
    "is skipped. Always forced False for `fixed` regardless of this flag -- a "
    "fix claim is not a maintainer verdict and must not trigger approval. "
    "Even when true, the engine refuses the approve step while an earlier High "
    "or Critical finding has no verdict, or when it cannot read them, and pins "
    "the APPROVE to the reviewed commit (GHSA-w78g-2cr2-mhpm, "
    "GHSA-r6qw-75pj-xmjm). A command from the PR author is refused before "
    "this step.",
)
@click.option(
    "--feedback-write-allowed",
    envvar="SLASH_FEEDBACK_WRITE_ALLOWED",
    default=False,
    type=bool,
    help="Whether the actor is trusted to persist a feedback-store entry "
    "(defaults to SLASH_FEEDBACK_WRITE_ALLOWED env var). Per "
    "docs/learning-loop.md, learning-store writes require org membership and write access -- "
    "tighter than this job's own write-access admission bar, "
    "the same relationship --approve-allowed already has to that bar. When "
    "false and --enable-feedback-loop is true, the finding is still "
    "resolved/dismissed normally; only the store write is skipped, with a "
    "reply that says so honestly rather than the misleading 'feedback loop "
    "disabled' message.",
)
@click.option(
    "--approval-ceiling",
    envvar="AI_APPROVAL_CEILING",
    default="approve",
    help="Caps the strongest review event this bot may post (issue #858), "
    "same knob and default as the main review command's approval-ceiling "
    "input. When not 'approve', suppresses the PR-wide auto-approve "
    "escalation (--approve-allowed) regardless of that flag's own value --"
    " a real APPROVED review is exactly what a non-default ceiling forbids.",
)
@click.option(
    "--author-verdict-role",
    envvar="AI_AUTHOR_VERDICT_ROLE",
    default="none",
    help="Opt-in exception to the rule that the PR author cannot clear a finding on "
    "their own PR (GHSA-w78g-2cr2-mhpm). 'none' (default) keeps the rule. 'maintain' "
    "lets an author with the maintain or admin repository role resolve the review "
    "threads of their own inline findings. 'admin' needs the admin role. An unknown "
    "value is 'none'. The exception records an author waiver for a High or Critical "
    "finding, never a verdict or a feedback entry. The review check can pass, but the "
    "author never gets the bot's approval, on this command or on a later run.",
)
def dismiss(
    finding_id: int | None,
    actor: str,
    command_name: str,
    pr_number: int,
    comment_body: str,
    enable_feedback_loop: bool,
    approve_allowed: bool,
    feedback_write_allowed: bool,
    approval_ceiling: str,
    author_verdict_role: str,
) -> None:
    """Handle `/ai-pr-review dismiss|false-positive|wont-fix|fixed [F<n>]`
    posted as a top-level PR comment.

    Classifies F<n> as a BODY or INLINE finding, resolves/dismisses the
    backing review thread when applicable, records a feedback-store entry
    for any real verdict (BODY or INLINE, when the feedback loop is enabled
    and the actor is trusted -- see --feedback-write-allowed), and prints the
    reply to stdout. GitHub-only: F-IDs and the id-map only exist on the
    GitHub provider.

    Sole owner of the reply and the feedback-store write for the whole verdict
    family, on both event paths (issue #769) -- the `feedback-command`
    workflow job no longer handles dismiss/false-positive/wont-fix at all.

    `fixed` never writes to the feedback store and never auto-approves,
    regardless of --enable-feedback-loop / --approve-allowed -- see
    SlashCommand.is_feedback_command's docstring and dismiss_by_finding_id's.

    Also emits a `::notice::reaction=done|confused` line to stderr so the
    calling workflow step can react to the triggering comment without
    re-deriving "was this a genuine miss" from reply text.

    Exit codes:
      0 — handled (including "not found" — not a command failure)
      1 — provider construction failed (non-GitHub VCS_PROVIDER, missing token)
    """
    from ai_pr_review.slash.github_ops import dismiss_by_finding_id, persist_verdict
    from ai_pr_review.slash.github_orchestration import (
        bodies_newest_first,
        list_active_body_ids,
        no_finding_id_reply,
    )
    from ai_pr_review.slash.parser import SlashCommand, parse_command

    os.environ["PR_NUMBER"] = str(pr_number)

    # Parsed once, reused for both the commit_sha extraction below and the
    # feedback-store entry further down -- avoids parsing comment_body twice.
    parsed = parse_command(comment_body) if comment_body else None
    parsed_command = parsed if isinstance(parsed, SlashCommand) else None

    commit_sha = parsed_command.commit_sha if parsed_command is not None else ""

    if command_name == "fixed":
        # A fix claim is not a maintainer verdict on the finding -- never let
        # it trigger the PR-wide auto-approve escalation, no matter what the
        # calling workflow passed.
        approve_allowed = False

    from ai_pr_review.review.outcome import normalize_approval_ceiling

    if normalize_approval_ceiling(approval_ceiling) != "approve":
        # #858: a non-default ceiling forbids the bot from ever posting a
        # real APPROVE -- the PR-wide auto-approve-on-dismiss escalation
        # does exactly that, so it must not fire regardless of
        # --approve-allowed's own value.
        approve_allowed = False

    provider = _build_github_provider_or_exit("dismiss")

    if finding_id is None:
        active_ids = list_active_body_ids(bodies_newest_first(provider.list_bot_reviews()))
        click.echo(no_finding_id_reply(actor, command_name, active_ids))
        click.echo("::notice::reaction=done", err=True)
        return

    result = dismiss_by_finding_id(
        provider,
        finding_id,
        actor=actor,
        command=command_name,
        approve_allowed=approve_allowed,
        commit_sha=commit_sha,
        author_verdict_role=author_verdict_role,
        reason=parsed_command.reason if parsed_command is not None else "",
    )

    # A genuine miss (UNKNOWN classification, or an INLINE token that could
    # not be matched to a thread) gets a "confused" reaction; result.acted is
    # explicit (issue #769) rather than derived from feedback_source/
    # feedback_file, which are now also populated for a resolved INLINE
    # finding and would otherwise make a successful command look identical to
    # a miss only by coincidence of which fields happen to be non-empty.
    click.echo(f"::notice::reaction={'done' if result.acted else 'confused'}", err=True)
    if result.author_exception:
        click.echo(
            f"::notice::dismiss: the PR author cleared a finding under "
            f"author-verdict-role={result.author_exception}.",
            err=True,
        )
    if result.verdict_refused:
        # Same "confused" reaction as a miss (the workflow reads only done and
        # confused), so the run log is where a refusal differs from a miss.
        click.echo(
            "::notice::dismiss: refused, the PR author cannot clear a finding "
            "or the author could not be read. Nothing was changed.",
            err=True,
        )
    for error in result.errors:
        logger.warning("dismiss: %s", error)
        click.echo(f"::warning::dismiss: {error}", err=True)
    _emit_dismiss_failure_annotation(
        "dismiss", result.errors, thread_resolved=result.thread_resolved
    )

    click.echo(
        persist_verdict(
            result,
            actor=actor,
            command_name=command_name,
            finding_id=finding_id,
            comment_body=comment_body,
            parsed_command=parsed_command,
            enable_feedback_loop=enable_feedback_loop,
            feedback_write_allowed=feedback_write_allowed,
        )
    )


@cli.command("dismiss-inline")
@click.option(
    "--parent-comment-id",
    envvar="SLASH_IN_REPLY_TO_ID",
    required=True,
    type=int,
    help="REST databaseId of the bot's inline review comment being replied to "
    "(defaults to SLASH_IN_REPLY_TO_ID env var).",
)
@click.option(
    "--review-id",
    envvar="SLASH_REVIEW_ID",
    default=None,
    type=int,
    help="databaseId of the review owning the parent comment (defaults to "
    "SLASH_REVIEW_ID env var), matching the workflow job's REVIEW_ID (the "
    "parent comment's pull_request_review_id). If omitted, "
    "dismiss_inline_reply falls back to the review id recorded on the "
    "resolved thread itself.",
)
@click.option(
    "--actor",
    envvar="SLASH_ACTOR",
    required=True,
    help="GitHub login of the commenter (defaults to SLASH_ACTOR env var).",
)
@click.option(
    "--command",
    "command_name",
    envvar="SLASH_COMMAND",
    required=True,
    type=click.Choice(["dismiss", "false-positive", "wont-fix", "fixed"]),
    help="Slash command name (defaults to SLASH_COMMAND env var).",
)
@click.option(
    "--pr-number",
    envvar="SLASH_PR_NUMBER",
    required=True,
    type=int,
    help="Pull request number (defaults to SLASH_PR_NUMBER env var).",
)
@click.option(
    "--comment-body",
    envvar="SLASH_COMMENT_BODY",
    default="",
    help="Raw reply-comment body (defaults to SLASH_COMMENT_BODY env var). "
    "Only used to extract `fixed`'s optional commit SHA via parse_command() "
    "-- ignored for every other command.",
)
@click.option(
    "--approve-allowed",
    envvar="SLASH_APPROVE_ALLOWED",
    default=False,
    type=bool,
    help="Whether the actor is trusted to trigger the PR-wide auto-approve "
    "escalation (issue #590) when this call clears the last active finding "
    "(defaults to SLASH_APPROVE_ALLOWED env var). The calling workflow "
    "sets this for org members with write access (verified with the API), a "
    "tighter bar than plain dismiss, which admits any user with write access. "
    "When false, dismissal still happens normally; only the extra approve step "
    "is skipped. Always forced False for `fixed` regardless of this flag -- a "
    "fix claim is not a maintainer verdict and must not trigger approval. "
    "Even when true, the engine refuses the approve step while an earlier High "
    "or Critical finding has no verdict, or when it cannot read them, and pins "
    "the APPROVE to the reviewed commit (GHSA-w78g-2cr2-mhpm, "
    "GHSA-r6qw-75pj-xmjm). A command from the PR author is refused before "
    "this step.",
)
@click.option(
    "--enable-feedback-loop",
    envvar="AI_FEEDBACK_LOOP",
    default=False,
    type=bool,
    help="Whether to persist this verdict to the feedback store (defaults to "
    "AI_FEEDBACK_LOOP env var). Ignored for `fixed`, which never writes to "
    "the feedback store regardless. New in issue #769 -- this command "
    "previously never touched the store at all; the now-removed "
    "`feedback-command` workflow job was the only writer for an inline "
    "verdict.",
)
@click.option(
    "--feedback-write-allowed",
    envvar="SLASH_FEEDBACK_WRITE_ALLOWED",
    default=False,
    type=bool,
    help="Whether the actor is trusted to persist a feedback-store entry "
    "(defaults to SLASH_FEEDBACK_WRITE_ALLOWED env var). Per "
    "docs/learning-loop.md, learning-store writes require org membership and write access, "
    "verified via the API (author_association is unreliable on this event "
    "type -- see the `authorize` job / issue #732), tighter than this command's "
    "own write-access admission bar.",
)
@click.option(
    "--approval-ceiling",
    envvar="AI_APPROVAL_CEILING",
    default="approve",
    help="Caps the strongest review event this bot may post (issue #858), "
    "same knob and default as the main review command's approval-ceiling "
    "input. When not 'approve', suppresses the PR-wide auto-approve "
    "escalation (--approve-allowed) regardless of that flag's own value --"
    " a real APPROVED review is exactly what a non-default ceiling forbids.",
)
@click.option(
    "--author-verdict-role",
    envvar="AI_AUTHOR_VERDICT_ROLE",
    default="none",
    help="Opt-in exception to the rule that the PR author cannot clear a finding on "
    "their own PR (GHSA-w78g-2cr2-mhpm). 'none' (default) keeps the rule. 'maintain' "
    "lets an author with the maintain or admin repository role resolve the review "
    "threads of their own inline findings. 'admin' needs the admin role. An unknown "
    "value is 'none'. The exception records an author waiver for a High or Critical "
    "finding, never a verdict or a feedback entry. The review check can pass, but the "
    "author never gets the bot's approval, on this command or on a later run.",
)
def dismiss_inline(
    parent_comment_id: int,
    review_id: int | None,
    actor: str,
    command_name: str,
    pr_number: int,
    comment_body: str,
    approve_allowed: bool,
    enable_feedback_loop: bool,
    feedback_write_allowed: bool,
    approval_ceiling: str,
    author_verdict_role: str,
) -> None:
    """Handle `/ai-pr-review dismiss|false-positive|wont-fix|fixed` posted as
    a reply to an inline review comment (`pull_request_review_comment` event).

    Resolves the review thread owning the parent comment, records a
    feedback-store entry for a real verdict (when the feedback loop is
    enabled and the actor is trusted -- see --feedback-write-allowed) and, if
    `review_id` is given and its own threads are now all resolved, dismisses
    that review. Prints the reply to stdout and emits a
    `::notice::reaction=` line to stderr so the calling workflow step can
    react to the triggering comment. GitHub-only: inline review threads only
    exist on the GitHub provider.

    Sole owner of the reply and the feedback-store write for the whole verdict
    family on this event path (issue #769) -- the `feedback-command` workflow
    job no longer handles dismiss/false-positive/wont-fix at all.

    `fixed` never auto-approves regardless of --approve-allowed, and never
    writes to the feedback store regardless of --enable-feedback-loop -- see
    dismiss_inline_reply's docstring.

    Exit codes:
      0 — handled (including "could not find thread" — not a command failure)
      1 — provider construction failed (non-GitHub VCS_PROVIDER, missing token)
    """
    from ai_pr_review.slash.github_ops import dismiss_inline_reply, persist_verdict
    from ai_pr_review.slash.parser import SlashCommand, parse_command

    os.environ["PR_NUMBER"] = str(pr_number)

    parsed = parse_command(comment_body) if comment_body else None
    parsed_command = parsed if isinstance(parsed, SlashCommand) else None
    commit_sha = parsed_command.commit_sha if parsed_command is not None else ""

    if command_name == "fixed":
        # A fix claim is not a maintainer verdict on the finding -- never let
        # it trigger the PR-wide auto-approve escalation, no matter what the
        # calling workflow passed.
        approve_allowed = False

    from ai_pr_review.review.outcome import normalize_approval_ceiling

    if normalize_approval_ceiling(approval_ceiling) != "approve":
        # #858: see dismiss()'s equivalent block above.
        approve_allowed = False

    provider = _build_github_provider_or_exit("dismiss-inline")

    result = dismiss_inline_reply(
        provider,
        parent_comment_id,
        review_id,
        actor=actor,
        command=command_name,
        approve_allowed=approve_allowed,
        commit_sha=commit_sha,
        author_verdict_role=author_verdict_role,
        reason=parsed_command.reason if parsed_command is not None else "",
    )

    click.echo(f"::notice::reaction={'done' if result.acted else 'confused'}", err=True)
    if result.author_exception:
        click.echo(
            f"::notice::dismiss-inline: the PR author cleared a finding under "
            f"author-verdict-role={result.author_exception}.",
            err=True,
        )
    if result.verdict_refused:
        click.echo(
            "::notice::dismiss-inline: refused, the PR author cannot clear a finding "
            "or the author could not be read. Nothing was changed.",
            err=True,
        )
    for error in result.errors:
        logger.warning("dismiss-inline: %s", error)
        click.echo(f"::warning::dismiss-inline: {error}", err=True)
    _emit_dismiss_failure_annotation(
        "dismiss-inline", result.errors, thread_resolved=result.thread_resolved
    )

    # result.feedback_finding_id comes from the **[F<n>]** token
    # dismiss_inline_reply already parsed out of the comment body (issue
    # #769's silent-failure fix): passing a real id here, not a hard-coded
    # None, is what lets the feedback-store dedup key (feedback/store.py's
    # _dedup_key) tell two DIFFERENT findings apart on this path. It also
    # feeds the "could not persist" fallback reply's F<n> citation below,
    # which falls back to "this finding" only for a legacy inline comment
    # posted before F-ids covered inline findings.
    click.echo(
        persist_verdict(
            result,
            actor=actor,
            command_name=command_name,
            finding_id=result.feedback_finding_id,
            comment_body=comment_body,
            parsed_command=parsed_command,
            enable_feedback_loop=enable_feedback_loop,
            feedback_write_allowed=feedback_write_allowed,
        )
    )


def _emit_dismiss_failure_annotation(
    command_label: str, errors: tuple[str, ...], *, thread_resolved: bool = False
) -> None:
    """Echo the GitHub Actions ``::error::`` annotation for a dismiss/wont-fix/
    false-positive command that hit a VCS API error (#611), if any.

    Delegates the decision of whether/what to say to
    `ai_pr_review.slash.github_orchestration.dismiss_failure_annotation` (#825); this
    wrapper only performs the actual stderr echo, the one CLI-specific bit.
    """
    from ai_pr_review.slash.github_orchestration import dismiss_failure_annotation

    line = dismiss_failure_annotation(command_label, errors, thread_resolved=thread_resolved)
    if line is not None:
        click.echo(line, err=True)


def _build_github_provider_or_none(command_label: str) -> GitHubProvider | None:
    """Best-effort variant of `_build_github_provider_or_exit`.

    Used by `feedback-context` and `resolve-thread`: both back best-effort
    workflow steps in `feedback-command` where a FeedbackEntry has already
    (or will separately) be persisted regardless of whether context
    extraction or thread resolution succeeds, so provider construction
    failure must degrade gracefully (log + return) rather than exit(1) and
    fail the whole job. Shares `resolve_github_provider` (#825) with
    `_build_github_provider_or_exit`; only the failure mode (return `None`
    here, `sys.exit(1)` there) differs.
    """
    from ai_pr_review.slash.github_orchestration import GitHubProviderError, resolve_github_provider

    result = resolve_github_provider(command_label)
    if isinstance(result, GitHubProviderError):
        click.echo(result.message, err=True)
        return None
    return result


@cli.command("feedback-context")
@click.option(
    "--pr-number",
    envvar="SLASH_PR_NUMBER",
    required=True,
    type=int,
    help="Pull request number (defaults to SLASH_PR_NUMBER env var).",
)
@click.option(
    "--is-review-comment",
    envvar="SLASH_IS_REVIEW_COMMENT",
    required=True,
    type=bool,
    help="'true' for a pull_request_review_comment event (look up context from "
    "the parent comment), 'false' for an issue_comment event (look up context "
    "from an F<n> token in the comment body).",
)
@click.option(
    "--parent-comment-id",
    envvar="SLASH_IN_REPLY_TO_ID",
    default=0,
    type=int,
    help="REST databaseId of the parent comment, when --is-review-comment "
    "(defaults to SLASH_IN_REPLY_TO_ID env var).",
)
@click.option(
    "--comment-body",
    envvar="SLASH_COMMENT_BODY",
    default="",
    help="Raw comment body, used to extract an F<n> token when not "
    "--is-review-comment (defaults to SLASH_COMMENT_BODY env var).",
)
def feedback_context(
    pr_number: int,
    is_review_comment: bool,
    parent_comment_id: int,
    comment_body: str,
) -> None:
    """Look up source/file/rule_id context for a `feedback-command`
    FeedbackEntry, from either the parent inline comment (review-thread
    reply) or an F<n> token in the comment body (top-level comment).

    Prints `key=value` lines to stdout only (safe for `>> $GITHUB_OUTPUT`);
    all diagnostics go to stderr. Never exits non-zero — context extraction
    is always best-effort, as the two shell steps it replaces were.
    """
    from ai_pr_review.slash.github_ops import resolve_feedback_context

    os.environ["PR_NUMBER"] = str(pr_number)

    provider = _build_github_provider_or_none("feedback-context")
    context = resolve_feedback_context(
        provider,
        is_review_comment=is_review_comment,
        parent_comment_id=parent_comment_id,
        comment_body=comment_body,
    )

    def _single_line(value: str) -> str:
        # This step's stdout is appended verbatim to $GITHUB_OUTPUT
        # (`>> "$GITHUB_OUTPUT"`), one `key=value` line per echo. `source`
        # and `rule_id` are always regex-extracted from a single line, but
        # `context.file` can come straight from the GitHub REST comment's
        # `path` field (context_from_parent_comment) with no such bound. A
        # newline there would inject a forged key=value line into
        # $GITHUB_OUTPUT that a later step would trust — strip embedded
        # newlines/carriage returns from every emitted field defensively,
        # regardless of which field could theoretically carry one today.
        return value.replace("\n", "").replace("\r", "")

    if context.missing_reason:
        click.echo(f"::warning::{_single_line(context.missing_reason)}", err=True)
    if context.notice:
        click.echo(f"::notice::{_single_line(context.notice)}", err=True)
    if context.source:
        click.echo(f"source={_single_line(context.source)}")
    if context.file:
        click.echo(f"file={_single_line(context.file)}")
    if context.rule_id:
        click.echo(f"rule_id={_single_line(context.rule_id)}")
    # context_missing_reason is only consumed downstream for the
    # review-comment path (prepending a transparency note to the in-thread
    # reply); the body-context path has no equivalent consumer.
    if is_review_comment and context.missing_reason:
        click.echo(f"context_missing_reason={_single_line(context.missing_reason)}")


@cli.command("resolve-thread")
@click.option(
    "--parent-comment-id",
    envvar="SLASH_IN_REPLY_TO_ID",
    required=True,
    type=int,
    help="REST databaseId of the parent comment whose owning thread should "
    "be resolved (defaults to SLASH_IN_REPLY_TO_ID env var).",
)
@click.option(
    "--pr-number",
    envvar="SLASH_PR_NUMBER",
    required=True,
    type=int,
    help="Pull request number (defaults to SLASH_PR_NUMBER env var).",
)
def resolve_thread_command(parent_comment_id: int, pr_number: int) -> None:
    """Resolve the review thread owning `parent_comment_id`, without
    dismissing the owning review.

    Used by `feedback-command`'s "resolve on success" step, run after
    `ai-pr-review slash` has already persisted the FeedbackEntry and posted a
    reply — this is a pure best-effort side effect. Always exits 0; every
    failure mode is logged as a `::warning::` rather than failing the step,
    matching the workflow job's "feedback already persisted, thread resolution
    is best-effort" contract.
    """
    from ai_pr_review.slash.github_ops import resolve_only

    os.environ["PR_NUMBER"] = str(pr_number)

    provider = _build_github_provider_or_none("resolve-thread")
    if provider is None:
        return

    resolved, errors = resolve_only(provider, parent_comment_id)
    for error in errors:
        logger.warning("resolve-thread: %s", error)
        click.echo(f"::warning::resolve-thread: {error}", err=True)
    if resolved:
        logger.info("resolve-thread: resolved thread for parent comment %s", parent_comment_id)
