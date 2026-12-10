"""Review runtime assembly: builds fully-prepared inputs for orchestrate.run_review().

All env reads, provider construction, compute, and dependency wiring live here.
`build_review_runtime()` is the boundary between env-driven configuration and
pure orchestration. `orchestrate.run_review()` receives only the assembled
`ReviewRuntime` and constructs no dependencies of its own.
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ai_pr_review.agents.dispatch import (
    DispatchContext,
    _unique_language_labels,
    load_shared_prompt_fragments,
)
from ai_pr_review.config import ReviewConfig
from ai_pr_review.fork_policy import DEFAULT_FORK_MAX_COST_USD
from ai_pr_review.language_profiles import load_language_profiles
from ai_pr_review.manifest import ChangedFiles, parse_changed_files_payload
from ai_pr_review.orchestrate import OrchestrationConfig
from ai_pr_review.review.compute import run_compute
from ai_pr_review.review.cost_ceiling import ContextWindowExceeded, CostCeilingExceeded
from ai_pr_review.review.fork_budget import (
    ESTIMATE_ERROR_TEXT,
    LEDGER_ERROR_TEXT,
    Caps,
    ForkBudget,
    ForkBudgetPause,
    LedgerError,
    Reservation,
    cents_from_units,
    with_run_pointer,
)
from ai_pr_review.review.fork_gate import MODE_FORK, ForkProfile
from ai_pr_review.review.fork_spend import (
    DailyCaps,
    ForkSpend,
    SpendReservation,
    check_author_cap,
    tier_of,
)
from ai_pr_review.review.not_reviewed import build_not_reviewed_notice
from ai_pr_review.review.pr_context import build_shared_context_block
from ai_pr_review.vcs import provider_from_env
from ai_pr_review.vcs.protocol import DiffContext, VcsProvider

if TYPE_CHECKING:
    from ai_pr_review.agents.roster import AgentSpec
    from ai_pr_review.findings.models import Finding
    from ai_pr_review.findings.suppress import SuppressionRule

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SkipPlan:
    """Compute (or the pre-flight cost-ceiling check) returned skip — caller
    posts a skip comment and returns 0 by default."""

    reason: str
    provider: VcsProvider
    is_cost_ceiling_skip: bool = False
    """True when this skip was produced by the #24 pre-flight cost-ceiling
    check rather than the diff-too-large/no-changes compute-phase skips.
    cli.py uses this to decide whether AI_FAIL_ON_COST_CEILING should turn
    the otherwise-0 exit code into 2."""
    is_fork_gate_skip: bool = False
    """True when the fork gate paused the review (a fork pull request with no approval for its head
    commit, see ``review/fork_gate.py``). The run exits 0: the skip comment tells a maintainer what to do."""
    is_context_window_skip: bool = False
    """True when this skip came from the #1056 pre-flight context-window
    check. cli.py uses this to decide whether AI_FAIL_ON_CONTEXT_WINDOW should
    turn the otherwise-0 exit code into 2. Carries the same extra fields as a
    cost-ceiling skip."""
    # #896: the remaining fields are populated only on a cost-ceiling skip
    # (never on the compute-phase no-changes/diff-too-large skips, which
    # have no diff, no analyzers run, and nothing to post) so orchestrate.py
    # can suppress/scope and post the analyzer/SARIF findings that #848
    # already made run *before* this check, instead of discarding them.
    # Defaults keep every other SkipPlan construction site (including every
    # existing test) unaffected.
    extra_findings: tuple[Finding, ...] = ()
    """Analyzer/SARIF findings computed before the ceiling check (#848)."""
    diff_text: str = ""
    head_sha: str = ""
    suppression_rules: tuple[SuppressionRule, ...] = ()
    analyzer_diff_scope: str = "cap"
    """Mirrors ``OrchestrationConfig.analyzer_diff_scope`` ("cap"/"drop"/"off")."""
    is_incremental: bool = False
    unreviewed_text_files: tuple[str, ...] = ()
    """Text files the diff shows no hunks for. The skip path passes them to the
    approval veto, so a skipped run cannot approve a PR with unreviewed files."""
    fork_output_clamp: bool = False
    """True when the run has a fork profile (story 17-11). The CLI posts the skip comment inside the
    fork output clamp, and the review event stays capped at COMMENT."""


@dataclass(frozen=True)
class ReviewRuntime:
    """Fully prepared inputs for orchestrate.run_review() and the CLI layer.

    All fields are pre-built. The orchestrator reads no environment and
    constructs no dependencies.

    `config` is the post-resolve_models() copy; use it (not the original) for
    model names, telemetry, and the summarizer call.
    """

    config: ReviewConfig
    provider: VcsProvider
    diff: DiffContext
    # Prefix portion of summary_text (merge-filter note); CLI appends summarizer output.
    summary_prefix: str
    is_incremental: bool
    manifest_text: str
    base_ref: str
    head_sha: str
    agents: tuple[AgentSpec, ...]
    changed_files: ChangedFiles
    dispatch_context: DispatchContext
    orch_config: OrchestrationConfig
    # script_dir exposed so CLI can build the token-table renderer closure.
    script_dir: Path
    diff_path: Path
    feedback_entries_count: int
    sarif_elapsed_s: float | None
    # Merge-gate inputs from a matched policy.yml route's 'require' field
    # (see docs/policy.md). None when no policy.yml route requirement
    # applies to this PR; the CLI's post_check_run step is a no-op then.
    policy_gate_required: str | None
    policy_gate_satisfied: bool
    # #848: the pre-flight cost estimate's total, in $0.0001 units (same
    # scale as pricing.TokenTotals.cost_units), so cli.py can log an
    # estimate-vs-actual reconciliation line once the run's real spend is
    # known. None when the estimate itself failed (fail-soft) or no model
    # in the roster had pricing data.
    pre_flight_cost_estimate_units: int | None = None
    # #977: set only when AI_MAX_COST_USD > 0 and the run was not skipped.
    # Model ids with no pricing entry, which the ceiling could not bound
    # (their cost is estimated at $0), and whether the pricing file itself
    # failed to load. cli.py turns these into a visible notice.
    cost_ceiling_unenforced_models: tuple[str, ...] = ()
    cost_ceiling_pricing_missing: bool = False
    # True when the pre-flight cost check itself raised (fail-soft) with a
    # ceiling set, so the run went ahead with no ceiling check at all.
    cost_ceiling_check_failed: bool = False
    # Set when policy.yml existed but failed to parse or validate, so the
    # review ran on defaults. cli.py shows it in the posted comment: the
    # stderr WARNING alone let a misnamed policy go unnoticed.
    policy_ignored_reason: str | None = None
    # One-line note on what this review left out (excluded files, agents whose
    # gate did not fire, incremental scope). cli.py shows it in the posted
    # comment through the same warning segment as policy_ignored_reason.
    not_reviewed_notice: str = ""
    # Set when AI_FORK_POLICY=auto and the author of a fork pull request is not trusted. Later
    # stories apply the caps, the environment scrub, the dropped text and the output clamp from it.
    fork_profile: ForkProfile | None = None
    # Set with fork_profile when the per-PR ledger is active (not a dry run). cli.py settles the
    # reservation with the actual cost after the run. A run that never settles stays charged.
    fork_budget: ForkBudget | None = None
    fork_reservation: Reservation | None = None
    # Story 17-7: the daily spend ledger, set with fork_budget. cli.py settles its entry too.
    fork_spend: ForkSpend | None = None
    fork_spend_reservation: SpendReservation | None = None


def _unreviewed_text_files(payload: dict[str, object]) -> tuple[str, ...]:
    """The compute payload's ``unreviewed_text_files`` as a tuple of paths."""
    raw = payload.get("unreviewed_text_files")
    if not isinstance(raw, list):
        return ()
    return tuple(str(p) for p in raw)


def _merge_allowlist(
    config_allow: tuple[str, ...],
    config_deny: tuple[str, ...],
    policy_allow: tuple[str, ...],
    policy_restricted: bool,
    all_names: frozenset[str],
    policy_deny: tuple[str, ...] = (),
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Merge an explicit config allow/deny pair with a resolved policy's.

    Deny lists are additive: the policy's ``exclude-agents`` /
    ``exclude-analyzers`` (``policy_deny``) is unioned with the explicit
    config deny list rather than replaced by it, so a repo variable and a
    policy.yml entry can each exclude their own names and both take effect.

    An empty allow tuple is ambiguous on its own: everywhere else in the
    config surface (CLI flags, env vars) it means "no restriction," but a
    policy explicitly declaring e.g. ``agents: []`` means the opposite —
    run *none*. ``policy_restricted`` (see ``ResolvedPolicy``) disambiguates:
    when true and the policy's own allow list is empty, that's translated
    into an explicit deny-all here (``all_names``), since an empty allow
    tuple can't carry that meaning downstream in ``agent_allowed()`` /
    ``_analyzer_skip_names()``, which both treat an empty allow list as
    "permit everything." An explicit config allow list always wins outright
    (matches the documented precedence: explicit input beats policy.yml). A
    non-empty policy allow list is unambiguous and used as-is regardless of
    ``policy_restricted`` — that flag only disambiguates the empty case.
    """
    final_deny = tuple(sorted(set(config_deny) | set(policy_deny)))
    if config_allow:
        return config_allow, final_deny
    if policy_allow:
        return policy_allow, final_deny
    if policy_restricted:
        return (), tuple(sorted(set(final_deny) | all_names))
    return (), final_deny


def _warn_if_context_enrichment_inert() -> None:
    """Log one clear startup warning when AI_CONTEXT_ENRICHMENT is on (the
    default) but its dependencies are absent, so the feature does not fail
    silently for the whole run (#F10).

    Both `context/treesitter.py` and `context/symbols.py` already log a
    fail-soft WARNING when their respective dependency is missing, but only
    deep inside a per-agent, per-diff code path that runs only when a diff
    actually contains extractable symbol refs for a detected language. On a
    docs-only diff, or a language with no refs, neither ever fires — so an
    operator who never installed `tree-sitter-language-pack` or `ripgrep` can
    run this action indefinitely with context enrichment silently doing
    nothing on every single review, with no signal anywhere that it is on.
    This check runs once per review, before dispatch, regardless of diff
    content.

    Fail-soft by design (review-quality PR feedback): this is a diagnostic
    warning, not a required step, and it runs before the provider is even
    constructed. `importlib.util.find_spec` does import parent packages
    under the hood and can raise on a broken/partial package on sys.path; a
    bare exception here would otherwise propagate out of
    `build_review_runtime` and abort the entire review with nothing posted —
    a worse outcome than the silently-inert feature this check exists to
    surface. Any failure is logged and swallowed, matching the fail-soft
    convention `context/treesitter.py` and `context/symbols.py` already use
    for the same two dependency checks.
    """
    try:
        import importlib.util
        import shutil

        missing = []
        if importlib.util.find_spec("tree_sitter_language_pack") is None:
            missing.append("tree-sitter-language-pack (pip install 'ai-pr-review[context]')")
        if shutil.which("rg") is None:
            missing.append("ripgrep (rg)")
        if missing:
            logger.warning(
                "[ai-pr-review] WARNING: context enrichment is enabled (default) but "
                "will do nothing this run — missing: %s. Set AI_CONTEXT_ENRICHMENT=false "
                "to silence this warning, or install the missing dependencies.",
                "; ".join(missing),
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[ai-pr-review] WARNING: could not check context-enrichment dependencies "
            "(%s: %s); continuing without the inert-feature warning.",
            type(exc).__name__,
            exc,
        )


def _apply_fork_gate(
    config: ReviewConfig, provider: VcsProvider,
) -> tuple[ReviewConfig, SkipPlan | None, ForkProfile | None]:
    """Apply ``AI_FORK_POLICY`` to a fork pull request and cap the cost of an allowed one.

    Returns the config, a skip plan when the run is paused, and the fork profile when the policy is
    ``auto`` and the author is not trusted (``None`` otherwise). A provider without
    ``get_fork_gate_facts`` (GitLab, Bitbucket) is not gated."""
    from ai_pr_review.review.fork_gate import (
        APPROVAL_CONTEXT,
        checkout_mismatch_reason,
        decide,
        llm_key_present,
        needs_facts,
        persisted_credential_reason,
        workspace_head,
    )

    getter = getattr(provider, "get_fork_gate_facts", None)
    if getter is None:
        return config, None, None
    # A plain pull_request run that holds no LLM key needs no facts: GitHub gave a fork no secrets.
    key_present = llm_key_present()
    # Only the label policy reads the approval status, so auto and block need no statuses: read.
    facts = (
        getter(config.head_sha, APPROVAL_CONTEXT, read_approval=config.fork_policy == "label")
        if needs_facts(config.event_name, key_present) else None
    )
    decision = decide(
        config.event_name, config.head_sha, facts, key_present=key_present,
        policy=config.fork_policy, trusted=config.fork_trusted_associations)
    if not decision.allowed:
        logger.warning(
            "fork gate: review paused (%s, policy %s)",
            "facts unavailable" if facts is None else "fork not allowed", config.fork_policy)
        # A paused fork post carries the fork banner and the strict text pass. When the facts could
        # not be read the run cannot tell whether the pull request is a fork, so it stays unclamped.
        return config, SkipPlan(
            reason=decision.reason, provider=provider, is_fork_gate_skip=True,
            fork_output_clamp=facts is not None), None
    if decision.gated:
        mismatch = checkout_mismatch_reason(config.head_sha, workspace_head("."))
        if mismatch:
            logger.warning("fork gate: the workspace is not at the approved commit")
            return config, SkipPlan(
                reason=mismatch, provider=provider, is_fork_gate_skip=True, fork_output_clamp=True), None
    if decision.mode == MODE_FORK:
        credential = persisted_credential_reason(".")
        if credential:
            logger.warning("fork gate: the workspace git config holds a persisted credential")
            return config, SkipPlan(
                reason=credential, provider=provider, is_fork_gate_skip=True, fork_output_clamp=True), None
    if decision.gated:
        logger.info("fork gate: fork pull request allowed (policy %s, mode %s)", config.fork_policy, decision.mode)
        # #1120: a gated fork run reads policy.yml and local suppressions from the base ref.
        from ai_pr_review.policy import trusted_config_source
        source = trusted_config_source(config.policy_source, gated=True)
        if source != config.policy_source:
            config = config.model_copy(update={"policy_source": source})
    ceiling = _fork_ceiling(config)
    if decision.profile is not None:
        # A stranger's run never gets more than the fork ceiling, even when AI_MAX_COST_USD is larger.
        if config.max_cost_usd == 0 or config.max_cost_usd > ceiling:
            logger.info("fork gate: fork profile run, cost ceiling $%.2f", ceiling)
            config = config.model_copy(update={"max_cost_usd": ceiling})
    elif decision.gated and config.max_cost_usd == 0:
        logger.info("fork gate: allowed fork pull request, default cost ceiling $%.2f", ceiling)
        config = config.model_copy(update={"max_cost_usd": ceiling})
    if decision.profile is not None:
        # Output clamp (story 17-11): a fork run never approves or requests changes, and offers no
        # suggestions. The CLI adds the banner and the strict text pass through ``output_clamp``.
        config = config.model_copy(update={"approval_ceiling": "comment", "enable_suggestions": False})
    return config, None, decision.profile


def _fork_ceiling(config: ReviewConfig) -> float:
    """The per-run fork ceiling. A value that is not above 0 or not finite means the default, so a
    zero (or a config built without validation) never removes the ceiling."""
    value = config.fork_max_cost_usd
    return value if math.isfinite(value) and value > 0 else DEFAULT_FORK_MAX_COST_USD


def _fork_pause(provider: VcsProvider, reason: str) -> SkipPlan:
    # Every caller runs for a fork pull request under the fork profile, so the pause comment is
    # clamped like every other fork post (banner and strict text pass).
    return SkipPlan(reason=reason, provider=provider, is_fork_gate_skip=True, fork_output_clamp=True)


def _open_fork_budget(config: ReviewConfig, provider: VcsProvider) -> ForkBudget | None:
    """The per-PR ledger for a fork-profile run, or ``None`` when the provider cannot keep one."""
    needed = ("list_budget_comments", "create_budget_entry", "update_budget_entry", "delete_budget_entry")
    if not all(callable(getattr(provider, name, None)) for name in needed):
        return None
    run_cents = round(_fork_ceiling(config) * 100)
    return ForkBudget(provider, Caps(run_cents=run_cents))  # type: ignore[arg-type]


def _open_fork_spend(config: ReviewConfig, provider: VcsProvider, profile: ForkProfile) -> ForkSpend | None:
    """The daily spend ledger for a fork-profile run, or ``None`` when the provider cannot keep one."""
    needed = ("list_spend_entries", "create_spend_entry", "update_spend_entry", "delete_spend_entry",
              "list_open_pulls")
    if not all(callable(getattr(provider, name, None)) for name in needed):
        return None
    try:
        pr_number = int(config.pr_number)
    except ValueError:
        return None
    run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    caps = DailyCaps.from_usd(config.fork_daily_max_cost_usd, config.fork_daily_reserved_share)
    return ForkSpend(provider, caps, tier=tier_of(profile.author_association),  # type: ignore[arg-type]
                     pr_number=pr_number, run_id=run_id)


async def build_review_runtime(
    config: ReviewConfig,
    *,
    provider_factory: Callable[[], VcsProvider] | None = None,
) -> ReviewRuntime | SkipPlan:
    """Assemble all prepared inputs for run_review().

    Reads env only for SCRIPT_DIR / DIFF_FILE conventions. All other
    configuration flows through the validated ReviewConfig. Pure of Click
    and exit-code concerns.

    The `provider_factory` seam lets tests inject a fake VcsProvider without
    requiring env vars. Defaults to `provider_from_env`.
    """
    from ai_pr_review.agents.gates import evaluate_gates, filter_agents
    from ai_pr_review.agents.roster import AGENTS, agent_allowed
    from ai_pr_review.analyzers._env import configure_fork_isolation, configure_passthrough
    from ai_pr_review.findings.models import Finding as _Finding

    _factory = provider_factory if provider_factory is not None else provider_from_env

    # Resolve provider model defaults before any downstream use.
    config = config.resolve_models()

    # Set the scrubbed-environment passthrough once, before any git or analyzer launch.
    # Closed until the fork gate decides: a launch before the profile is known gets no passthrough
    # and the isolated analyzer config. The final state is set right after the gate.
    configure_passthrough(config.analyzer_env_passthrough, allow_passthrough=False)
    configure_fork_isolation(True)

    if config.enable_context_enrichment:
        _warn_if_context_enrichment_inert()

    # 1. Build provider.
    provider = _factory()
    if not isinstance(provider, VcsProvider):
        raise TypeError(f"Expected VcsProvider, got {type(provider).__name__}")

    # 1b. Fork gate: before any git command touches a fork's tree.
    config, gate_skip, fork_profile = _apply_fork_gate(config, provider)
    if gate_skip is not None:
        return gate_skip
    # A fork run ignores AI_ANALYZER_ENV_PASSTHROUGH and runs only fork-safe analyzers.
    configure_passthrough(config.analyzer_env_passthrough, allow_passthrough=fork_profile is None)
    configure_fork_isolation(fork_profile is not None)

    # 1c. Per-PR ledger (CAP-2, story 17-6): a fork-profile run pauses at a cap before any analyzer
    # or git command touches the fork tree. A dry run posts nothing, so it is not charged.
    fork_budget: ForkBudget | None = None
    fork_spend: ForkSpend | None = None
    if fork_profile is not None and not config.dry_run:
        fork_budget = _open_fork_budget(config, provider)
        if fork_budget is None:
            logger.warning("fork budget: the provider keeps no ledger, so the fork run is paused")
            return _fork_pause(provider, with_run_pointer(LEDGER_ERROR_TEXT))
        fork_spend = _open_fork_spend(config, provider, fork_profile)
        if fork_spend is None:
            logger.warning("fork spend: the provider keeps no spend ledger, so the fork run is paused")
            return _fork_pause(provider, with_run_pointer(LEDGER_ERROR_TEXT))
        try:
            # Story 17-7: the author cap first, then the PR ledger, then the daily ledger. All read only.
            check_author_cap(
                provider, pr_number=int(config.pr_number), author=fork_profile.author_login,  # type: ignore[arg-type]
                base_repo=fork_profile.base_repo)
            fork_budget.precheck()
            fork_spend.precheck()
        except ForkBudgetPause as pause:
            logger.warning("fork budget: run paused at the %s cap", pause.cap)
            return _fork_pause(provider, pause.reason)
        except LedgerError as exc:
            logger.warning("fork budget: run paused, %s", exc)
            return _fork_pause(provider, with_run_pointer(LEDGER_ERROR_TEXT))

    # 2. Fetch last-reviewed SHA *before* compute so incremental diff works.
    last_reviewed = provider.get_last_reviewed_sha()

    # 3. Run compute phase (incremental when SHA available).
    payload = run_compute(config, last_reviewed_sha=last_reviewed)
    if payload.get("skip"):
        reason = str(payload.get("reason") or "no changes")
        return SkipPlan(reason=reason, provider=provider, fork_output_clamp=fork_profile is not None)

    diff_text = str(payload.get("diff") or "")
    head_sha = str(payload.get("head") or config.head_sha)
    base_ref = str(payload.get("base") or config.base_ref)
    # Analyzers read their config from this ref only, never from the PR tree (GHSA-8f3w-g3p7-w3vj).
    from ai_pr_review.analyzers.native._base_config import configure_base_ref
    configure_base_ref(base_ref)
    manifest_text = str(payload.get("manifest") or "")
    is_incremental = bool(payload.get("is_incremental"))

    # 4. Build summary prefix — prepend merge-filter fallback note when present.
    #
    # Gated on `not is_incremental`: orchestrate.py treats an empty
    # summary_text as the signal that this is an incremental run and
    # post_summary should be a no-op (cli.py builds summary_text starting
    # from this prefix, and only appends the pr-summarizer's own output when
    # `not is_incremental`). Ungated, a non-empty prefix on an incremental
    # run made summary_text non-empty even though pr-summarizer never ran,
    # which defeated that no-op check and caused post_summary to PUT this
    # one-line note as the ENTIRE summary comment body -- silently
    # overwriting the real, previously-accumulated walkthrough with nothing
    # but a merge-filter warning.
    merge_filter_fallback = str(payload.get("merge_filter_fallback_reason") or "")
    summary_prefix = ""
    if merge_filter_fallback and not is_incremental:
        summary_prefix = (
            f"_Note: merge-commit filtering was skipped ({merge_filter_fallback}); "
            "diff may include upstream changes._\n\n"
        )

    # 5. Build feedback addendum when AI_FEEDBACK_LOOP=1 (before dispatch context).
    feedback_addendum = ""
    feedback_entries_count = 0
    if config.enable_feedback_loop:
        try:
            from ai_pr_review.feedback.inject import build_feedback_addendum
            from ai_pr_review.feedback.store import make_store
            store = make_store(config)
            entries = store.load_recent()
            feedback_entries_count = len(entries)
            feedback_addendum = build_feedback_addendum(
                entries, diff_text, max_tokens=config.feedback_max_tokens
            )
        except ImportError:
            raise
        except Exception as exc:
            logger.warning(
                "feedback loop: could not load feedback store: %s", exc, exc_info=True
            )

    # 5b. Fetch the PR/MR title+description once per run (#813, closes the
    # remaining gap in #177) and fold it with the file manifest into the one
    # shared context block every finding agent except blind-hunter receives.
    # get_pr_description() is itself fail-soft (returns None, never raises)
    # per VcsProvider's contract; the broad except and the shape check below
    # are a defensive backstop for a provider fake/test double or future
    # implementation that doesn't honor it (an unconfigured Mock(spec=
    # VcsProvider), say, whose unstubbed get_pr_description() returns another
    # Mock -- which unpacks as an empty sequence, not a 2-tuple) -- a broken
    # or malformed fetch here must degrade to no context block, never abort
    # the review.
    shared_context_block = ""
    try:
        pr_description = provider.get_pr_description()
    except Exception as exc:
        logger.warning(
            "could not fetch PR description; shared context block will omit "
            "it: %s", exc, exc_info=True,
        )
        pr_description = None
    if (
        isinstance(pr_description, tuple)
        and len(pr_description) == 2
        and isinstance(pr_description[0], str)
        and isinstance(pr_description[1], str)
    ):
        pr_title, pr_body = pr_description
        if fork_profile is not None:
            # Story 17-10: a fork run sends the title only. The body is written by the fork author.
            pr_body = ""
        shared_context_block = build_shared_context_block(
            manifest_text=manifest_text, pr_title=pr_title, pr_body=pr_body,
        )
    elif pr_description is not None:
        logger.warning(
            "provider.get_pr_description() returned %r, expected a "
            "(title, body) str tuple or None; shared context block will "
            "omit the PR description",
            pr_description,
        )

    # 6. Resolve script_dir / diff_path from env conventions.
    # AI_PR_REVIEW_SCRIPT_DIR is set by the container image (Dockerfile ENV) and
    # by action.yml so the Python engine can locate prompts/language-profiles
    # when installed as a pip package.
    _env_script_dir = os.environ.get("AI_PR_REVIEW_SCRIPT_DIR")
    script_dir = (
        Path(_env_script_dir) if _env_script_dir
        else Path(__file__).resolve().parent.parent.parent
    )
    diff_path = Path(os.environ.get("AI_PR_REVIEW_DIFF_FILE") or "/tmp/ai-review-diff.txt")
    try:
        diff_path.write_text(diff_text, encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(
            f"Failed to write diff staging file {diff_path}: {exc}. "
            "Check AI_PR_REVIEW_DIFF_FILE or /tmp permissions."
        ) from exc

    raw_paths: list[object] = (
        payload.get("changed_files")  # type: ignore[assignment]
        if isinstance(payload.get("changed_files"), list)
        else []
    )
    cf = parse_changed_files_payload(raw_paths)
    _changed_list = cf.all_files

    # 6b. Resolve .github/ai-pr-review/policy.yml (fail-soft; loaded from the
    # base ref by default, never the PR head's working tree — see
    # ai_pr_review.policy's module docstring for the trust-model rationale,
    # and issue #869 for why config.policy_source can opt into reading from
    # the workspace instead). Only fields the config left unset
    # (review_mode == "" ; agents/exclude_agents/analyzers/exclude_analyzers
    # == ()) defer to the resolved policy — an explicit action input, label,
    # or slash-command override always wins, so behavior is unchanged for
    # repos not adopting a policy file. Must run before the DispatchContext
    # below, which captures config.review_mode.
    from ai_pr_review.policy import load_policy_file, match_route, resolve_policy
    _policy_problems: list[str] = []
    _policy_file = load_policy_file(
        workspace=".", base_ref=base_ref, source=config.policy_source,
        problems=_policy_problems,
    )
    # One line, bounded: the text lands in a PR comment.
    policy_ignored_reason = (
        " ".join(_policy_problems[0].split())[:300] if _policy_problems else None
    )
    _resolved_policy = None
    _matched_route = None
    _policy_name: str | None = None
    if _policy_file is not None:
        _matched_route = match_route(_policy_file, _changed_list, base_ref, config.head_ref)
        _policy_name = _matched_route.policy if _matched_route else _policy_file.default
        if _policy_name is not None:
            _resolved_policy = resolve_policy(_policy_file, _policy_name)

    from ai_pr_review.agents.roster import AGENT_NAMES
    from ai_pr_review.analyzers.bridge import ANALYZER_NAMES

    # A policy's `agents: []` means "run no review/finding agents" (cost
    # control on trivial changes) -- it must not also silently suppress
    # separately-dispatched preflight agents (pr-summarizer, issue-linker),
    # which describe the PR rather than review its code and are wanted
    # regardless of review depth. An explicit `exclude-agents` naming one of
    # them still works (issue #683): that flows through `final_deny` in
    # _merge_allowlist independently of this exemption set.
    _policy_deny_all_names = AGENT_NAMES - {a.name for a in AGENTS if a.separately_dispatched}
    _final_agents, _final_exclude_agents = _merge_allowlist(
        config.agents,
        config.exclude_agents,
        _resolved_policy.agents if _resolved_policy else (),
        _resolved_policy.agents_restricted if _resolved_policy else False,
        _policy_deny_all_names,
        _resolved_policy.exclude_agents if _resolved_policy else (),
    )
    _final_analyzers, _final_exclude_analyzers = _merge_allowlist(
        config.analyzers,
        config.exclude_analyzers,
        _resolved_policy.analyzers if _resolved_policy else (),
        _resolved_policy.analyzers_restricted if _resolved_policy else False,
        ANALYZER_NAMES,
        _resolved_policy.exclude_analyzers if _resolved_policy else (),
    )
    config = config.model_copy(
        update={
            "review_mode": config.review_mode
            or (_resolved_policy.review_mode if _resolved_policy else "")
            or "quick",
            "agents": _final_agents,
            "exclude_agents": _final_exclude_agents,
            "analyzers": _final_analyzers,
            "exclude_analyzers": _final_exclude_analyzers,
        }
    )

    # A route's 'require' is a merge-gate hint, not a routing input — it
    # names the policy tier that must have run for post_check_run() (in
    # cli.py) to report success. A full-mode run always satisfies any
    # requirement (it runs a superset of every documented agent), whether
    # that fullness came from the matched policy or from an explicit
    # override (e.g. /ai-pr-review review-full). Otherwise it is satisfied
    # only when the policy that actually matched this run IS the required
    # one — an explicit override that only partially diverges from the
    # matched policy (e.g. an extra --agents filter) does not count as
    # satisfying a *different* named tier.
    policy_gate_required: str | None = _matched_route.require if _matched_route else None
    policy_gate_satisfied = (
        policy_gate_required is None
        or config.review_mode == "full"
        or _policy_name == policy_gate_required
    )
    logger.info(
        "policy.yml resolution: loaded=%s changed_files=%d matched_route_policy=%s "
        "resolved_policy_name=%s review_mode=%s agents=%s exclude_agents=%d-names",
        _policy_file is not None,
        len(_changed_list),
        _matched_route.policy if _matched_route else None,
        _policy_name,
        config.review_mode,
        config.agents,
        len(config.exclude_agents),
    )

    # 7. Load the whole text of every detected language's profile once per run
    # (avoid per-agent disk reads). #814 retired the per-agent routed-subset
    # selection (ProfileRouter/language_profile_sections.py); every detected
    # language's full profile now goes to every eligible agent instead.
    _lang_labels = _unique_language_labels(_changed_list)
    _language_profile_text = load_language_profiles(_lang_labels, script_dir) if _lang_labels else ""

    # Load shared prompt fragments once per run to avoid per-agent disk reads
    # inside effective_prompt().  When the prompts directory is absent (e.g. in
    # tests that use a fake script_dir), skip the load — effective_prompt() will
    # fall back to reading from disk on first use, raising FileNotFoundError only
    # if a finding-producing agent actually dispatches.
    _prompts_dir = script_dir / "prompts"
    _shared_fragments = (
        load_shared_prompt_fragments(script_dir, enable_suggestions=config.enable_suggestions)
        if _prompts_dir.is_dir()
        else None
    )

    # 8. Build dispatch context.
    dispatch_ctx = DispatchContext(
        script_dir=script_dir,
        mode=config.review_mode,
        diff_path=diff_path,
        provider=config.provider,
        standard_model=config.model_standard,
        premium_model=config.model_premium,
        enable_suggestions=config.enable_suggestions,
        prompt_caching_env=config.llm_prompt_caching,
        enable_context_enrichment=config.enable_context_enrichment,
        context_max_tokens=config.context_max_tokens,
        context_lookup_lines=config.context_lookup_lines,
        context_max_queries=config.context_max_queries,
        repo_root=Path("."),
        changed_files=_changed_list,
        feedback_addendum=feedback_addendum,
        shared_context_block=shared_context_block,
        max_tokens_per_agent=config.max_tokens_per_agent,
        temperature=config.temperature,
        language_profile_text=_language_profile_text,
        _shared_prompt_fragments=_shared_fragments,
    )

    # 9. Evaluate gates and filter agent roster.
    gates = evaluate_gates(
        diff_text=diff_text,
        changed_files=cf,
        env=os.environ,
        last_reviewed_sha=last_reviewed,
    )
    mode_filtered = [
        a for a in AGENTS if not a.full_mode_only or config.review_mode == "full"
    ]
    # Agents marked separately_dispatched run via their own code paths; exclude from generic dispatch.
    mode_filtered = [a for a in mode_filtered if not a.separately_dispatched]
    # Apply allowlist/denylist narrowing before gate evaluation so gates still apply on top.
    # Empty allow + empty deny => no filtering (all agents permitted).
    mode_filtered = [
        a for a in mode_filtered
        if agent_allowed(a.name, config.agents, config.exclude_agents)
    ]
    agents = filter_agents(mode_filtered, gates)
    if not agents:
        logger.warning(
            "review proceeding with 0 agents after gate filtering "
            "(gates=%s); only pre-computed findings will be posted",
            list(gates),
        )

    # 9b. Run native static analyzers — fail-soft; findings merged via extra_findings.
    # #848 follow-up: this used to run *after* the cost-ceiling check below
    # (old step 10), so a cost-ceiling skip never ran analyzers at all --
    # free, non-LLM signal was lost on every skipped run for no reason, since
    # analyzers make no billed call and have no bearing on the cost estimate.
    # Moved ahead of the cost check so analyzers always run regardless of the
    # ceiling outcome. Actually posting these findings on a cost-ceiling skip
    # (rather than only computing them) is a further follow-up, still tracked
    # at #848 -- this PR only fixes the ordering.
    analyzer_findings: list[_Finding] = []
    _fork_skipped_analyzers: list[str] = []
    try:
        from ai_pr_review.analyzers.bridge import (
            ANALYZER_NAMES,
            _analyzer_skip_names,
            _sarif_covered_names,
            fork_skipped_eligible,
            run_analyzers,
        )
        _disabled = _analyzer_skip_names(config.analyzers, config.exclude_analyzers)
        if _disabled >= ANALYZER_NAMES:
            logger.warning(
                "analyzers: allow/deny configuration disables all known analyzers; "
                "no static analysis will run"
            )
        if fork_profile is not None:
            _fork_skipped_analyzers = fork_skipped_eligible(
                cf, _disabled | _sarif_covered_names(config.sarif_paths))
        analyzer_findings = await run_analyzers(
            cf,
            diff_file=str(diff_path),
            concurrency=config.analyzer_concurrency,
            sarif_skip=_sarif_covered_names(config.sarif_paths),
            disabled=_disabled,
            fork_run=fork_profile is not None,
        )
        if analyzer_findings:
            logger.info(
                "analyzers: %d finding(s) from native static analysis",
                len(analyzer_findings),
            )
    except ImportError:
        raise
    except Exception as exc:
        logger.warning(
            "analyzers: static analyzer run failed (fail-soft): %s", exc, exc_info=True
        )

    # 9c. Load SARIF findings and merge with analyzer findings into extra_findings.
    sarif_findings: list[_Finding] = []
    sarif_elapsed_s: float | None = None
    if config.sarif_paths:
        sarif_paths = list(config.sarif_paths)
        try:
            from ai_pr_review.analyzers.sarif import load_sarif_files
            sarif_raw, sarif_elapsed_s = load_sarif_files(sarif_paths)
            sarif_findings = [f for f in sarif_raw if isinstance(f, _Finding)]
            dropped = len(sarif_raw) - len(sarif_findings)
            if dropped:
                logger.warning(
                    "SARIF: dropped %d non-Finding entries (schema mismatch in %s)",
                    dropped, sarif_paths,
                )
            if sarif_findings:
                logger.info("SARIF: loaded %d finding(s)", len(sarif_findings))
        except Exception as exc:
            logger.warning(
                "SARIF: load failed (fail-soft) for %s: %s",
                sarif_paths, exc, exc_info=True,
            )

    extra_findings = tuple(analyzer_findings) + tuple(sarif_findings)

    # 9d. Load global + local suppression rules (fail-soft — malformed rules
    # file must not abort the review; proceed with no suppressions and log a
    # warning). Moved ahead of the cost-ceiling check below (#896, mirroring
    # #848's earlier reordering of the analyzer/SARIF run above it) so a
    # cost-ceiling skip can suppress its analyzer/SARIF findings the same way
    # a normal run does, rather than posting them unfiltered.
    from ai_pr_review.findings.suppress import load_rules as _load_suppression_rules
    try:
        suppression_rules = tuple(
            _load_suppression_rules(
                str(script_dir), workspace=".",
                # Same source as policy.yml (GHSA-2p82-w46c-x48v): the base ref unless the
                # operator set AI_POLICY_SOURCE=workspace. The fork gate pins a fork run to it.
                base_ref=base_ref,
                local_source=config.policy_source,
            )
        )
    except Exception as exc:
        logger.warning(
            "suppressions: could not load rules (proceeding without): %s", exc, exc_info=True
        )
        suppression_rules = ()

    # 9e. Pre-flight cost estimate + ceiling (#24), now that the agent roster
    # is final and analyzers/SARIF have already run above (#848: analyzers
    # make no billed call, so they always run regardless of this check's
    # outcome). Runs before any LLM call in this run, including the
    # pr-summarizer/issue-linker preflight calls cli.py makes next. Always
    # logs the COST_ESTIMATE line. When AI_MAX_COST_USD is exceeded, this
    # returns a SkipPlan -- the same "post a skip comment, dispatch nothing"
    # mechanism review/compute.py's max-diff-lines skip already uses -- so by
    # default this is informational (exit 0), not a CI failure;
    # AI_FAIL_ON_COST_CEILING (checked in cli.py) opts into exit code 2.
    # A failure computing the estimate itself (e.g. a corrupt pricing file)
    # is fail-soft: log a warning and proceed with no ceiling check for this
    # run rather than abort a review over a diagnostic feature.
    pre_flight_cost_estimate_units: int | None = None
    cost_ceiling_unenforced_models: tuple[str, ...] = ()
    cost_ceiling_pricing_missing = False
    cost_ceiling_check_failed = False
    try:
        from ai_pr_review.pricing import load_pricing
        from ai_pr_review.review.cost_ceiling import (
            AgentCostEstimate,
            check_context_window,
            enforce_cost_ceiling,
            estimate_preflight_agent_cost,
            estimate_review_cost,
            log_cost_estimate,
            merge_cost_estimates,
            unpriced_models,
        )
        from ai_pr_review.review.preflight import (
            preflight_agent_max_tokens,
            should_run_issue_linker,
            should_run_summarizer,
        )

        pricing_data = load_pricing(str(script_dir / "config" / "model-pricing.json"))
        # The agents see the sanitized diff, where each tag character or bidi override becomes a
        # visible ``<U+XXXX>`` marker and the text grows. Estimate the cost and the context
        # window on that same text, so a hostile diff cannot make the estimate too low.
        from ai_pr_review.text_safety import safe_code

        estimate_diff_text = safe_code(diff_text)
        if fork_profile is not None and not pricing_data:
            # With no prices every estimate is $0, so the per-run and per-PR caps would bound nothing.
            raise RuntimeError("fork run: no pricing data, so the cost cannot be bounded")
        cost_estimate = estimate_review_cost(
            agents=agents,
            diff_text=estimate_diff_text,
            shared_context_text=shared_context_block,
            language_profile_text=_language_profile_text,
            standard_model=config.model_standard,
            premium_model=config.model_premium,
            review_mode=config.review_mode,
            effective_max_output_tokens=config.max_tokens_per_agent,
            pricing_data=pricing_data,
        )

        # Fold in the two separately-dispatched preflight agents when they
        # will actually run this review. should_run_summarizer/
        # should_run_issue_linker and preflight_agent_max_tokens (#848) are
        # the same predicates and cap-resolution cli.py's real dispatch
        # uses (via review/preflight.py's run_summarizer/run_issue_linker),
        # so this estimate can no longer silently drift from what actually
        # runs and what it's actually capped at.
        preflight_parts: list[AgentCostEstimate] = []
        if should_run_summarizer(
            is_incremental=is_incremental,
            agents=config.agents,
            exclude_agents=config.exclude_agents,
            fork_run=fork_profile is not None,
        ):
            preflight_parts.append(
                estimate_preflight_agent_cost(
                    agent_name="pr-summarizer",
                    model=config.model_standard,
                    diff_text=estimate_diff_text,
                    output_tokens=preflight_agent_max_tokens("pr-summarizer"),
                    pricing_data=pricing_data,
                )
            )
        if should_run_issue_linker(
            is_incremental=is_incremental,
            review_mode=config.review_mode,
            vcs_provider=config.vcs_provider,
            agents=config.agents,
            exclude_agents=config.exclude_agents,
            fork_run=fork_profile is not None,
        ):
            preflight_parts.append(
                estimate_preflight_agent_cost(
                    agent_name="issue-linker",
                    model=config.model_standard,
                    diff_text=estimate_diff_text,
                    output_tokens=preflight_agent_max_tokens("issue-linker"),
                    pricing_data=pricing_data,
                )
            )
        if preflight_parts:
            cost_estimate = merge_cost_estimates(cost_estimate, *preflight_parts)

        log_cost_estimate(cost_estimate, ceiling_usd=config.max_cost_usd)
        pre_flight_cost_estimate_units = cost_estimate.total_cost_units
        # #1056: the context-window check runs whether or not a cost ceiling is
        # set, because a prompt past the window fails at the provider whatever
        # the dollar amount is.
        check_context_window(
            cost_estimate,
            pricing_data=pricing_data,
            margin=config.context_window_margin,
        )
        enforce_cost_ceiling(
            cost_estimate,
            ceiling_usd=config.max_cost_usd,
            unpriced_mode=config.cost_ceiling_unpriced,
            pricing_loaded=bool(pricing_data),
        )
        if fork_profile is not None and unpriced_models(cost_estimate):
            # An unpriced model counts as $0, so the caps would not bound it.
            raise RuntimeError("fork run: a model has no pricing entry, so the cost cannot be bounded")
        if config.max_cost_usd > 0:
            # Reaching here means the run proceeds (warn mode, or block mode
            # with nothing unpriced / no pricing file to judge by).
            cost_ceiling_unenforced_models = unpriced_models(cost_estimate)
            cost_ceiling_pricing_missing = not pricing_data
    except ContextWindowExceeded as exc:
        return SkipPlan(
            reason=str(exc),
            provider=provider,
            is_context_window_skip=True,
            fork_output_clamp=fork_profile is not None,
            extra_findings=extra_findings,
            diff_text=diff_text,
            head_sha=head_sha,
            suppression_rules=suppression_rules,
            analyzer_diff_scope=config.analyzer_diff_scope,
            is_incremental=is_incremental,
            unreviewed_text_files=_unreviewed_text_files(payload),
        )
    except CostCeilingExceeded as exc:
        # #896: carry the analyzer/SARIF findings (already suppression-rule-
        # filtered above), the diff, and enough config that orchestrate.py's
        # skip branch can diff-scope and post them, instead of discarding
        # everything this run already computed for free.
        return SkipPlan(
            reason=str(exc),
            provider=provider,
            is_cost_ceiling_skip=True,
            fork_output_clamp=fork_profile is not None,
            extra_findings=extra_findings,
            diff_text=diff_text,
            head_sha=head_sha,
            suppression_rules=suppression_rules,
            analyzer_diff_scope=config.analyzer_diff_scope,
            is_incremental=is_incremental,
            unreviewed_text_files=_unreviewed_text_files(payload),
        )
    except Exception as exc:
        if fork_profile is not None:
            # A fork run fails closed: with no estimate there is no ceiling and no ledger reserve.
            logger.warning("cost estimate: failed for a fork run, so the run is paused: %s", exc, exc_info=True)
            return _fork_pause(provider, with_run_pointer(ESTIMATE_ERROR_TEXT))
        logger.warning(
            "cost estimate: pre-flight estimation failed (fail-soft; "
            "proceeding without a cost ceiling check for this run): %s",
            exc, exc_info=True,
        )
        # A ceiling the user set is not being applied. Say so in the posted
        # review as well, not only in this job-log line (#977).
        cost_ceiling_check_failed = config.max_cost_usd > 0

    # 9f. Reserve this run's estimate in the per-PR ledger, before any LLM call (cli.py's
    # pr-summarizer and issue-linker come next). A run that does not fit is paused.
    fork_reservation: Reservation | None = None
    fork_spend_reservation: SpendReservation | None = None
    if fork_budget is not None:
        if pre_flight_cost_estimate_units is None:
            return _fork_pause(provider, with_run_pointer(ESTIMATE_ERROR_TEXT))
        estimate_cents = cents_from_units(pre_flight_cost_estimate_units)
        try:
            # Daily first: it is the cap a run most often loses here, and then nothing else was written.
            if fork_spend is not None:
                fork_spend_reservation = fork_spend.reserve(estimate_cents)
            fork_reservation = fork_budget.reserve(estimate_cents)
        except (ForkBudgetPause, LedgerError) as stop:
            if fork_spend is not None and fork_spend_reservation is not None:
                fork_spend.release(fork_spend_reservation)  # the run will not start, so free its daily entry
            if isinstance(stop, ForkBudgetPause):
                logger.warning("fork budget: run paused at the %s cap", stop.cap)
                return _fork_pause(provider, stop.reason)
            logger.warning("fork budget: run paused, %s", stop)
            return _fork_pause(provider, with_run_pointer(LEDGER_ERROR_TEXT))

    # 13. Build orchestrator config.
    _judge_prompt_path = script_dir / "prompts" / "finding-judge.md"
    _judge_prompt_resolved = _judge_prompt_path if _judge_prompt_path.exists() else None
    if config.enable_judge_pass and _judge_prompt_resolved is None:
        logger.warning(
            "AI_JUDGE_PASS=true but judge prompt not found at %s; judge pass disabled",
            _judge_prompt_path,
        )
    orch_config = OrchestrationConfig(
        mode=config.review_mode,  # type: ignore[arg-type]
        approval_ceiling=config.approval_ceiling,  # type: ignore[arg-type]
        confidence_threshold=config.confidence_threshold,
        max_inline=config.max_inline,
        enable_suggestions=config.enable_suggestions,
        semaphore_size=config.concurrency,
        suppression_rules=suppression_rules,
        extra_findings=extra_findings,
        analyzer_diff_scope=config.analyzer_diff_scope,
        enable_judge_pass=config.enable_judge_pass,
        judge_model=config.model_standard,
        judge_prompt_path=_judge_prompt_resolved,
        finding_badges=config.finding_badges,
        is_incremental=is_incremental,
    )

    return ReviewRuntime(
        config=config,
        provider=provider,
        diff=DiffContext(
            diff_text=diff_text,
            head_sha=head_sha,
            unreviewed_text_files=_unreviewed_text_files(payload),
        ),
        summary_prefix=summary_prefix,
        is_incremental=is_incremental,
        manifest_text=manifest_text,
        base_ref=base_ref,
        head_sha=head_sha,
        agents=tuple(agents),
        changed_files=cf,
        dispatch_context=dispatch_ctx,
        orch_config=orch_config,
        script_dir=script_dir,
        diff_path=diff_path,
        feedback_entries_count=feedback_entries_count,
        sarif_elapsed_s=sarif_elapsed_s,
        policy_gate_required=policy_gate_required,
        policy_gate_satisfied=policy_gate_satisfied,
        pre_flight_cost_estimate_units=pre_flight_cost_estimate_units,
        cost_ceiling_unenforced_models=cost_ceiling_unenforced_models,
        cost_ceiling_pricing_missing=cost_ceiling_pricing_missing,
        cost_ceiling_check_failed=cost_ceiling_check_failed,
        policy_ignored_reason=policy_ignored_reason,
        fork_profile=fork_profile,
        fork_budget=fork_budget,
        fork_reservation=fork_reservation,
        fork_spend=fork_spend,
        fork_spend_reservation=fork_spend_reservation,
        not_reviewed_notice=build_not_reviewed_notice(
            # Only the patterns the user added. The built-in lockfile and vendor
            # excludes are the same on every run, so listing them is noise.
            excluded_patterns=config.exclude_patterns,
            skipped_agents=[a.name for a in mode_filtered if a not in agents],
            is_incremental=is_incremental,
            skipped_analyzers=_fork_skipped_analyzers,
        ),
    )
