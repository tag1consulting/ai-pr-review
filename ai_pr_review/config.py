"""Typed configuration for the AI PR Review engine.

Maps every environment variable into a pydantic ReviewConfig. Unknown AI_*
vars raise ConfigError with a nearest-match suggestion.
"""

from __future__ import annotations

import difflib
import math
import os
import sys

from pydantic import BaseModel, field_validator, model_validator

from ai_pr_review.fork_policy import (
    DEFAULT_FORK_POLICY,
    FORK_POLICIES,
    SAFEST_FORK_POLICY,
    parse_trust_nobody,
    resolve_trusted_associations,
)


class ConfigError(ValueError):
    """Raised when an unknown AI_* variable is detected in the environment."""


# ---------------------------------------------------------------------------
# Canonical list of all documented AI_* variable names (for typo suggestion).
# ---------------------------------------------------------------------------
_KNOWN_AI_VARS: frozenset[str] = frozenset(
    {
        "AI_PROVIDER",
        "AI_MODEL_STANDARD",
        "AI_MODEL_PREMIUM",
        "AI_REVIEW_MODE",
        "AI_TEMPERATURE",
        "AI_PARALLEL",
        "AI_MAX_INLINE",
        "AI_MAX_TOKENS_PER_AGENT",
        "AI_ENABLE_SUGGESTIONS",
        "AI_CONFIDENCE_THRESHOLD",
        "AI_DISABLE_GATE_ARCHITECTURE",
        "AI_DISABLE_GATE_SECURITY",
        "AI_DISABLE_GATE_EDGE_CASE",
        "AI_DRY_RUN",
        "AI_IGNORE_MERGE_COMMITS",
        "AI_POLICY_SOURCE",
        "AI_PR_REVIEW_RECORD_DIR",
        # Read directly by cli.py's `compute` subcommand (a `--output` click
        # option with this envvar as its Click default), not by Config --
        # ReviewConfig.compute_output was an unread duplicate field, removed
        # in #824. Kept in this set so Config.from_env's unknown-AI_*-var
        # check doesn't warn about it.
        "AI_PR_REVIEW_COMPUTE_OUTPUT",
        "AI_PR_REVIEW_SCRIPT_DIR",
        # Read directly by review/runtime.py, not by Config -- registered here
        # only so Config.from_env's unknown-AI_*-var check doesn't warn about
        # it. A container-internal staging path (defaults to /tmp inside the
        # container); not forwarded by container-action/action.yml for the
        # same reason as AI_PR_REVIEW_RECORD_DIR (#761).
        "AI_PR_REVIEW_DIFF_FILE",
        # Claude Code sets this in its agent environment; not a user-configured var.
        "AI_AGENT",
        # --- Context enrichment ---
        "AI_CONTEXT_ENRICHMENT",
        "AI_CONTEXT_MAX_TOKENS",
        "AI_CONTEXT_LOOKUP_LINES",
        "AI_CONTEXT_MAX_QUERIES",
        # --- SARIF ingestion ---
        "AI_SARIF_PATHS",
        # --- Diff exclude patterns ---
        "AI_EXCLUDE_PATTERNS",
        "AI_EXCLUDE_PATTERNS_MODE",
        # --- Analyzer and agent allow/deny selection ---
        "AI_ANALYZERS",
        "AI_EXCLUDE_ANALYZERS",
        "AI_AGENTS",
        "AI_EXCLUDE_AGENTS",
        # --- Analyzer diff scope and concurrency ---
        "AI_ANALYZER_DIFF_SCOPE",
        "AI_ANALYZER_CONCURRENCY",
        "AI_ANALYZER_ENV_PASSTHROUGH",
        # --- Slash commands + feedback loop ---
        "AI_FEEDBACK_LOOP",
        "AI_FEEDBACK_BRANCH",
        "AI_FEEDBACK_MAX_TOKENS",
        "AI_FEEDBACK_RETENTION_COUNT",
        "AI_FEEDBACK_RETENTION_AGE_DAYS",
        # --- Summary ---
        "AI_SUPPRESS_WALKTHROUGH",
        # --- Judge pass ---
        "AI_JUDGE_PASS",
        # --- Finding badges ---
        "AI_FINDING_BADGES",
        # --- Fail-on-findings ---
        "AI_FAIL_ON_FINDINGS",
        # --- Approval ceiling (#858) ---
        "AI_APPROVAL_CEILING",
        "AI_AUTHOR_VERDICT_ROLE",
        # --- Token usage display (#758) ---
        "AI_TOKEN_USAGE_DISPLAY",
        "AI_TOKEN_USAGE_WARN_USD",
        # --- Pre-flight cost ceiling (#24) ---
        "AI_MAX_COST_USD",
        # --- Fork pull request gate ---
        "AI_FORK_MAX_COST_USD",
        "AI_FORK_DAILY_MAX_COST_USD",
        "AI_FORK_DAILY_RESERVED_SHARE",
        "AI_FORK_POLICY",
        "AI_FORK_TRUSTED_ASSOCIATIONS",
        "AI_FORK_TRUST_NOBODY",
        "AI_FAIL_ON_FORK_GATE",
        "AI_FAIL_ON_COST_CEILING",
        "AI_COST_CEILING_UNPRICED",
        "AI_CONTEXT_WINDOW_MARGIN",
        "AI_FAIL_ON_CONTEXT_WINDOW",
        # --- Structured logging ---
        "AI_LOG_FORMAT",
        "AI_LOG_LEVEL",
        # Set by the engine at startup and inherited by analyzer subprocesses;
        # not a user-configured input but must be known to avoid ConfigError.
        "AI_PR_REVIEW_CORRELATION_ID",
        # --- Telemetry ---
        "AI_TELEMETRY_ENABLED",
        "AI_TELEMETRY_SINK",
        # --- Canonical-review reuse (GitHub only) ---
        # Read directly by ai_pr_review.vcs.__init__._build_github_from_env,
        # not by Config -- registered here only so Config.from_env's unknown-
        # AI_*-var check doesn't warn about it.
        "AI_CANONICAL_REUSE",
        # --- Cross-run finding dedup (GitLab only, #710) ---
        # Read directly by ai_pr_review.vcs.__init__._build_gitlab_from_env,
        # not by Config -- registered here only so Config.from_env's unknown-
        # AI_*-var check doesn't warn about it. Deliberately a separate flag
        # from AI_CANONICAL_REUSE: GitLab has no canonical review, and coupling
        # two independently-risky features would block rolling either back
        # alone.
        "AI_GITLAB_CROSS_RUN_DEDUP",
        # --- Code Insights annotations + dedup (Bitbucket only, #839/#873) ---
        # Read directly by ai_pr_review.vcs.__init__._build_bitbucket_from_env,
        # not by Config -- registered here only so Config.from_env's unknown-
        # AI_*-var check doesn't warn about it.
        "AI_BITBUCKET_CODE_INSIGHTS",
        # --- Verdict-command polling (Bitbucket only, #874) ---
        # Read directly by ai_pr_review.vcs.__init__._build_bitbucket_from_env,
        # not by Config -- registered here only so Config.from_env's unknown-
        # AI_*-var check doesn't warn about it.
        "AI_BITBUCKET_VERDICTS",
        "AI_BITBUCKET_VERDICT_MIN_ROLE",
        # --- Reviewer-state API calls (Bitbucket only, #918) ---
        # Read directly by ai_pr_review.vcs.__init__._build_bitbucket_from_env,
        # not by Config -- registered here only so Config.from_env's unknown-
        # AI_*-var check doesn't warn about it.
        "AI_BITBUCKET_REVIEW_STATE",
    }
)


# Variables that are accepted without error but have no effect on the engine.
# A deprecation warning is printed so users know to use the canonical name.
_DEPRECATED_AI_VAR_ALIASES: dict[str, str] = {
    # GitHub Actions workflow uses AI_REVIEW_IGNORE_MERGE_COMMITS as a repo
    # variable name; the engine reads AI_IGNORE_MERGE_COMMITS.
    "AI_REVIEW_IGNORE_MERGE_COMMITS": "AI_IGNORE_MERGE_COMMITS",
    # Bash engine selection var removed in v2.0.0; accept silently so consumers
    # that still pass engine: python don't get a hard ConfigError during rollout.
    "AI_PR_REVIEW_ENGINE": "",
}

# Variables whose underlying feature was removed, but which stay accepted as a
# documented no-op with a deprecation warning naming the removal release,
# per Epic 9's "no breaking changes" acceptance criterion (#806). Distinct
# from _DEPRECATED_AI_VAR_ALIASES (which points at a still-live canonical
# replacement, or -- for the single "" case grandfathered before this dict
# existed -- a feature already fully removed in a past release): each entry
# here names the reason plus the upcoming release the var will actually be
# rejected in.
_DEPRECATED_NOOP_AI_VARS: dict[str, str] = {
    # Per-agent language-profile routing removed (#814): every eligible agent
    # now receives the whole detected-language profile(s) instead of a
    # per-agent routed subset, so there is no longer a per-agent profile
    # token budget to cap.
    "AI_PROFILE_MAX_TOKENS": "language-profile routing removed in #814",
    # cache_priming_effective() and DispatchContext.cache_priming_env were
    # deleted as dead code (zero production callers) in #807. That commit's
    # message claimed AI_CACHE_PRIMING would "stay accepted in config.py as a
    # documented no-op", but it was never actually added to this registry --
    # it stayed silently accepted via _KNOWN_AI_VARS with no warning at all
    # until this entry (#824 audit of #806's deprecation-exit criterion).
    "AI_CACHE_PRIMING": "cache-priming serialization removed as dead code in #807",
}
_NOOP_REMOVAL_RELEASE = "v3.0.0"

# Analyzer names removed from ai_pr_review.analyzers.bridge.ANALYZER_NAMES
# (so they never dispatch) but still accepted, as a documented no-op, in the
# analyzers/exclude-analyzers allowlist/denylist inputs (and policy.yml's
# per-route equivalent) -- the same shape as _DEPRECATED_NOOP_AI_VARS above,
# just keyed by analyzer name instead of env-var name. A name here would
# otherwise turn ReviewConfig.from_env()/policy.py's validation into a hard
# ConfigError for any consumer who already references it, which Epic 9's
# no-breaking-changes acceptance criterion (#806) forbids. Formal removal
# (validation then rejects the name outright) is planned for v3.0.0, the
# same release _NOOP_REMOVAL_RELEASE above targets for AI_PROFILE_MAX_TOKENS.
_DEPRECATED_ANALYZER_NAMES: dict[str, str] = {
    # #815: duplicated docs-api-check/docs-ref-check/docs-drift-check's
    # documentation-quality coverage closely enough, at Low severity only
    # (never blocks a merge), to not be worth its maintenance surface (a
    # separate ruff rule-set, a dedicated golangci-lint/godoclint invocation
    # for Go, and a second tree-sitter presence check). Removed, and never
    # dispatches regardless of allow/deny-list membership.
    "docs-missing-check": "removed in #815, docs-api-check/docs-ref-check/docs-drift-check remain",
}

# Env vars whose underlying feature was removed, same shape and intent as
# _DEPRECATED_NOOP_AI_VARS above, but kept in a separate registry because
# _check_unknown_ai_vars only scans keys starting with "AI_" -- none of
# these names ever did, so they need their own unconditional presence check
# (_check_deprecated_noop_env_vars) rather than that scan.
_DEPRECATED_NOOP_ENV_VARS: dict[str, str] = {
    # ReviewConfig.standalone_depth (default 50) was parsed from this var into
    # an int field nothing outside config.py ever read -- reserved for a
    # standalone review mode that was documented but never implemented (see
    # #623). The field itself was removed in #824.
    "STANDALONE_DEPTH": "reserved for standalone review mode, never implemented (#623)",
}


def _bool_env(key: str, default: bool = False) -> bool:
    """Parse a boolean env var: only true/1/yes (any case) are true.

    Module-level so `ReviewConfig.from_env()` and the VCS provider factory
    (`vcs/__init__.py`) parse a flag the same way. A flag read in both places,
    like `AI_SUPPRESS_WALKTHROUGH`, must not be able to drift between them.
    """
    return os.environ.get(key, "true" if default else "false").strip().lower() in (
        "true",
        "1",
        "yes",
    )


def _int_env(key: str, default: int) -> int:
    """Parse an integer env var, warning to stderr and falling back to `default` on a bad value.

    Module-level (not a `from_env`-local closure) so other config-parsing call
    sites (e.g. `slash/github_ops.py`'s `_DismissConfig`, issue #906) can reuse
    the same parsing and warning behavior instead of re-deriving it.
    """
    raw = os.environ.get(key, str(default))
    try:
        return int(raw)
    except ValueError:
        print(
            f"WARNING: {key}={raw!r} is not a valid integer; using default {default}. Review will proceed with this default.",
            file=sys.stderr,
        )
        return default


def _check_deprecated_noop_env_vars() -> None:
    """Warn (not raise) for any set-but-inert non-'AI_'-prefixed env var."""
    for key, reason in _DEPRECATED_NOOP_ENV_VARS.items():
        if key in os.environ:
            print(
                f"WARNING: {key!r} is deprecated and ignored ({reason}); "
                f"will be rejected starting in {_NOOP_REMOVAL_RELEASE}.",
                file=sys.stderr,
            )


def _validate_analyzer_names_list(values: tuple[str, ...]) -> tuple[str, ...]:
    """Validate analyzer names, tolerating deprecated-but-inert names.

    Shared by ReviewConfig's analyzers/exclude_analyzers field validator and
    policy.py's per-route analyzer selection (#815), so both surfaces treat a
    deprecated analyzer name the same way: accepted with a warning, never a
    hard error, and never actually dispatched (it is simply absent from
    ANALYZER_NAMES / the analyzer registry).
    """
    from ai_pr_review.analyzers.bridge import ANALYZER_NAMES  # noqa: PLC0415

    for name in values:
        if name in _DEPRECATED_ANALYZER_NAMES:
            print(
                f"WARNING: analyzer {name!r} is deprecated and ignored: "
                f"{_DEPRECATED_ANALYZER_NAMES[name]}.",
                file=sys.stderr,
            )
    return _validate_names_tuple(
        values, ANALYZER_NAMES | frozenset(_DEPRECATED_ANALYZER_NAMES), "analyzer"
    )


def _agent_max_tokens_env_var(agent_name: str) -> str:
    """Return the per-agent max-tokens override env var name for *agent_name*.

    e.g. "code-reviewer" -> AI_MAX_TOKENS_CODE_REVIEWER (#191). Shared by
    resolve_agent_max_tokens() and _check_unknown_ai_vars() so the accepted-
    var set and the resolution lookup can never drift apart from each other
    or from agents.roster.AGENT_NAMES.
    """
    return f"AI_MAX_TOKENS_{agent_name.upper().replace('-', '_')}"


def _per_agent_max_tokens_vars() -> frozenset[str]:
    """Return the set of valid AI_MAX_TOKENS_<AGENT> var names for the current roster.

    Lazy import (mirrors _validate_analyzer_names_list/_validate_agent_names
    above) so importing config.py doesn't eagerly pull in the agent roster.
    """
    from ai_pr_review.agents.roster import AGENT_NAMES  # noqa: PLC0415

    return frozenset(_agent_max_tokens_env_var(name) for name in AGENT_NAMES)


def resolve_agent_max_tokens(agent_name: str, default: int) -> int:
    """Resolve the effective max_output_tokens for one agent (#191).

    Reads ``AI_MAX_TOKENS_<AGENT_NAME_UPPER_SNAKE>`` from the environment as a
    higher-precedence override on top of *default* -- *default* is normally
    whatever the caller already resolved from the roster default or the
    global ``AI_MAX_TOKENS_PER_AGENT`` override. When the env var is unset or
    blank, *default* is returned unchanged: this function only ever adds a
    per-agent override on top, it never lowers or otherwise second-guesses
    the caller-supplied fallback.

    A non-integer value prints a WARNING to stderr and falls back to
    *default* rather than raising. An out-of-range value is clamped to the
    nearest bound instead (this function's docstring previously said
    out-of-range values also "fall back to default" -- they do not; they
    have always been clamped, matching ``_clamp_max_tokens_per_agent``'s own
    behavior for the global override, and this text was simply wrong).
    Either way this matches the tolerant clamp-and-warn pattern
    ``_clamp_max_tokens_per_agent`` and ``_int()`` already use elsewhere in
    this module for numeric env vars, so a malformed per-agent override
    degrades gracefully instead of aborting the whole review.

    A mistyped agent name in the env var itself (e.g.
    ``AI_MAX_TOKENS_CODE_REVEIWER``) is never looked up here -- callers only
    ever pass a real ``AgentSpec.name`` -- so it has no effect on dispatch.
    It is still caught separately: ``_check_unknown_ai_vars()`` only
    recognizes ``AI_MAX_TOKENS_<NAME>`` for names currently in
    ``agents.roster.AGENT_NAMES``, so a typo still surfaces the existing
    "Unknown AI_* variable... Did you mean...?" warning at startup.
    """
    from ai_pr_review.agents.roster import (  # noqa: PLC0415
        MAX_OUTPUT_TOKENS_MAX,
        MAX_OUTPUT_TOKENS_MIN,
    )

    env_name = _agent_max_tokens_env_var(agent_name)
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        print(
            f"WARNING: {env_name}={raw!r} is not a valid integer; using {default}. "
            "Review will proceed with this default.",
            file=sys.stderr,
        )
        return default
    _MIN, _MAX = MAX_OUTPUT_TOKENS_MIN, MAX_OUTPUT_TOKENS_MAX
    if value < _MIN:
        print(
            f"WARNING: {env_name}={value} is below minimum {_MIN}; clamping to {_MIN}. "
            "Review will proceed with this value.",
            file=sys.stderr,
        )
        return _MIN
    if value > _MAX:
        print(
            f"WARNING: {env_name}={value} exceeds maximum {_MAX}; clamping to {_MAX}. "
            "Review will proceed with this value.",
            file=sys.stderr,
        )
        return _MAX
    return value


def _validate_per_agent_max_tokens_env() -> None:
    """Eagerly validate every set ``AI_MAX_TOKENS_<AGENT>`` override at
    config-load time (issue #847), instead of leaving it to whichever call
    site first invokes ``resolve_agent_max_tokens()`` for that agent.

    Without this, an override for an agent that never actually dispatches
    this run (excluded via ``exclude-agents``, or a preflight agent gated
    off on an incremental run) was never validated or warned about at all --
    a malformed or out-of-range value sat silently unvalidated for the
    whole review. Calling ``resolve_agent_max_tokens()`` here for every set
    override forces its warn-and-clamp logic to run unconditionally; the
    return value is discarded since the real call site still resolves the
    effective value again with that agent's real roster default in hand.
    """
    from ai_pr_review.agents.roster import AGENT_NAMES, get_agent  # noqa: PLC0415

    for name in AGENT_NAMES:
        env_name = _agent_max_tokens_env_var(name)
        if os.environ.get(env_name, "").strip():
            resolve_agent_max_tokens(name, get_agent(name).max_output_tokens)


def _check_unknown_ai_vars() -> None:
    """Warn (not raise) for any AI_* env var not in the documented set.

    Emitting a warning rather than a ConfigError lets consumers that pin older
    container images continue to work when the action forwards a variable that
    was introduced after the image was built.  The warning still catches typos
    without hard-breaking forward-compatibility.
    """
    per_agent_vars = _per_agent_max_tokens_vars()
    for key in os.environ:
        if not key.startswith("AI_"):
            continue
        if key in _KNOWN_AI_VARS or key in per_agent_vars:
            continue
        if key in _DEPRECATED_NOOP_AI_VARS:
            reason = _DEPRECATED_NOOP_AI_VARS[key]
            print(
                f"WARNING: {key!r} is deprecated and ignored ({reason}); "
                f"will be rejected starting in {_NOOP_REMOVAL_RELEASE}.",
                file=sys.stderr,
            )
            continue
        if key in _DEPRECATED_AI_VAR_ALIASES:
            canonical = _DEPRECATED_AI_VAR_ALIASES[key]
            if canonical:
                print(
                    f"WARNING: {key!r} is not read by the engine; "
                    f"use {canonical!r} instead.",
                    file=sys.stderr,
                )
            else:
                print(
                    f"WARNING: {key!r} is deprecated and ignored (removed in v2.0.0).",
                    file=sys.stderr,
                )
            continue
        # Find closest documented match for a helpful hint.
        matches = difflib.get_close_matches(key, _KNOWN_AI_VARS | per_agent_vars, n=1, cutoff=0.6)
        suggestion = f" Did you mean {matches[0]!r}?" if matches else ""
        print(
            f"WARNING: Unknown AI_* variable {key!r} will be ignored.{suggestion}",
            file=sys.stderr,
        )


def _check_deprecated_review_target(value: str) -> None:
    """Warn when REVIEW_TARGET=standalone is set.

    Standalone mode was documented as posting findings to a GitHub/GitLab
    Issue, but that behavior was never ported from the removed bash engine
    (v2.0.0) to the Python engine. The only remaining effect is disabling
    merge-commit filtering in diff/compute.py. See #623.
    """
    if value == "standalone":
        print(
            "WARNING: REVIEW_TARGET=standalone no longer posts findings to an "
            "issue (see https://github.com/tag1consulting/ai-pr-review/issues/623); "
            "this value now only disables merge-commit filtering during diff "
            "computation. Formal removal is planned for a future major version.",
            file=sys.stderr,
        )


def _validate_names_tuple(
    values: tuple[str, ...],
    valid_names: frozenset[str],
    kind: str,
) -> tuple[str, ...]:
    """Validate that every name in *values* is in *valid_names*.

    Raises ValueError with a nearest-match suggestion for the first unknown name,
    mirroring the behavior of _check_unknown_ai_vars.
    """
    for name in values:
        if name not in valid_names:
            matches = difflib.get_close_matches(name, valid_names, n=1, cutoff=0.6)
            suggestion = f" Did you mean {matches[0]!r}?" if matches else ""
            raise ValueError(f"Unknown {kind} name {name!r}.{suggestion}")
    return values


class ReviewConfig(BaseModel):
    """Typed configuration loaded from environment variables."""

    # --- Core ---
    provider: str = "anthropic"
    model_standard: str = ""
    model_premium: str = ""
    review_mode: str = "quick"
    temperature: float = 0.3
    dry_run: bool = False

    # --- PR / VCS ---
    pr_number: str = ""
    base_ref: str = ""
    head_ref: str = ""
    head_sha: str = ""
    vcs_provider: str = "github"
    review_target: str = "pr"
    force_full_diff: bool = False
    # Where .github/ai-pr-review/policy.yml is read from (issue #869):
    # "base-ref" (default) reads via git show origin/{base_ref}:... , the
    # only choice that adds real protection under pull_request_target.
    # "workspace" reads from the checked-out tree directly, for a repo whose
    # workflow is already head-controlled (plain pull_request) and would
    # rather skip base-ref's one-extra-merge delay. See ai_pr_review.policy's
    # module docstring.
    policy_source: str = "base-ref"

    # --- Agent tuning ---
    parallel: bool = True
    # Number of concurrent LLM calls. Derived from parallel in resolve_models().
    concurrency: int = 4
    # Number of concurrent analyzer subprocesses. Clamped to 1 when parallel=False.
    analyzer_concurrency: int = 4
    # Default mirrors action.yml's max-inline default ('25'). Previously 10,
    # which meant CLI users (no action.yml input) saw a different cap than
    # workflow-driven users.
    max_inline: int = 25
    max_tokens_per_agent: int = 32768
    enable_suggestions: bool = True
    llm_prompt_caching: str = "auto"
    confidence_threshold: int = 75
    max_diff_lines: int = 5000

    # --- Agent gates ---
    disable_gate_architecture: bool = False
    disable_gate_security: bool = False
    disable_gate_edge_case: bool = False
    ignore_merge_commits: bool = True

    # --- Context enrichment ---
    enable_context_enrichment: bool = True
    context_max_tokens: int = 8192
    context_lookup_lines: int = 8
    context_max_queries: int = 200

    # --- SARIF ingestion ---
    sarif_paths: tuple[str, ...] = ()

    # --- Diff exclude patterns ---
    exclude_patterns: tuple[str, ...] = ()
    exclude_patterns_mode: str = "append"

    # --- Analyzer and agent allow/deny selection ---
    # Empty tuple (the default) means "no filtering" — all eligible items run.
    # If the allowlist is non-empty, only listed names run (denylist is ignored).
    # If the allowlist is empty, all names except those in the denylist run.
    analyzers: tuple[str, ...] = ()
    exclude_analyzers: tuple[str, ...] = ()
    agents: tuple[str, ...] = ()
    exclude_agents: tuple[str, ...] = ()

    # --- Analyzer diff-scope ---
    # Controls how out-of-diff native-analyzer findings are handled.
    # "cap"  -- downgrade to Low and collapse into a <details> section (default).
    # "drop" -- remove out-of-diff analyzer findings entirely.
    # "off"  -- pass through unchanged (full-file linting behaviour).
    analyzer_diff_scope: str = "cap"
    # Extra environment variable names for analyzer, git and rg launches (non-fork runs only).
    # Secret names are refused at launch time (see analyzers/_env.py).
    analyzer_env_passthrough: tuple[str, ...] = ()

    # --- Summary ---
    # When true, the pr-summarizer's `## Walkthrough` table is left out of the
    # posted summary (Summary, Type and Effort stay). Off by default.
    suppress_walkthrough: bool = False

    # --- Finding badges ---
    # Show an evidence label and the confidence score beside each finding, for
    # example "(judge kept, confidence 80)". Display only: it never changes the
    # approval decision. On by default. Set AI_FINDING_BADGES=false to hide it.
    finding_badges: bool = True

    # --- Judge pass ---
    # On by default per explicit decision (session 2026-06-22). Adds one cheap-model
    # LLM call per review. Set AI_JUDGE_PASS=false to disable.
    enable_judge_pass: bool = True

    # --- Fail-on-findings ---
    # When true, exit code 2 is returned if the review outcome is REQUEST_CHANGES
    # or COMMENT (incomplete/unknown risk). Designed for CI gates (e.g. Renovate
    # auto-merge blocked until the bot approves). Off by default.
    fail_on_findings: bool = False

    # --- Approval ceiling (#858) ---
    # Caps the strongest review event this bot may post, independent of
    # fail_on_findings (which reads the classifier's severity verdict, not
    # what actually gets posted -- see review/outcome.py's ReviewOutcome
    # .may_approve docstring). "approve" (default) is unchanged behavior.
    # "request-changes" still allows REQUEST_CHANGES on Critical/High but
    # downgrades a clean/Low/Medium APPROVE to COMMENT. "comment" downgrades
    # both, so the bot never sets any formal review state -- a human
    # approves every merge. Also suppresses the dismiss-command
    # auto-approve-on-dismiss escalation (issue #590) when not "approve".
    # Deliberately not policy.yml-overridable: see docs/policy.md.
    approval_ceiling: str = "approve"

    # --- Token usage display (#758) ---
    # How the token-usage/cost information is shown in the posted review
    # comment. The full per-agent breakdown always goes to GITHUB_STEP_SUMMARY
    # (GitHub only) and is always echoed to the CI job log on every provider
    # -- this only controls what appears in the comment itself:
    #   "compact" -- a single cost/token/agent-count summary line (default).
    #   "full"    -- the full <details> table, as posted before this change.
    #   "off"     -- no token-usage content in the comment at all.
    token_usage_display: str = "compact"
    # Absolute estimated-cost threshold (USD) above which a high-usage
    # warning line is added to the comment, separately from whichever
    # token_usage_display payload is shown. 0 disables the warning entirely.
    token_usage_warn_usd: float = 1.00

    # --- Pre-flight cost ceiling (#24) ---
    # Estimated USD ceiling on a single review run's LLM spend, checked
    # before any agent dispatches (see review/cost_ceiling.py). 0 (default)
    # disables the ceiling -- the estimate is still computed and logged via
    # the COST_ESTIMATE line, just never enforced.
    max_cost_usd: float = 0.0
    # Per-run cost ceiling (USD) for a fork run (see review/runtime.py, _apply_fork_gate). A fork-profile
    # run is always capped at this value, even when max_cost_usd is larger. A trusted or label-approved
    # run gets it only when max_cost_usd is 0, and a non-zero max_cost_usd wins there. A value that is
    # not a finite number above 0 falls back to 2.0, so this setting cannot switch the ceiling off.
    fork_max_cost_usd: float = 2.0
    # Daily spend cap (USD per rolling 24 hours) for fork runs by non-trusted authors, and the share of
    # it that only CONTRIBUTOR authors use. 0 pauses every such run.
    fork_daily_max_cost_usd: float = 50.0
    fork_daily_reserved_share: float = 0.7
    # What the engine does with a fork pull request: auto, label (maintainer approval status) or
    # block. The default is block until the live fork end-to-end test passes. An unknown value falls
    # back to label, a policy that still needs a maintainer approval, and not to the block default.
    fork_policy: str = DEFAULT_FORK_POLICY
    # author_association values that skip the fork profile under the auto policy.
    fork_trusted_associations: tuple[str, ...] = ("OWNER", "COLLABORATOR")
    # Exit 2 when the fork gate pauses a run, so a required check does not turn green with no review.
    # Off by default, like fail_on_cost_ceiling.
    fail_on_fork_gate: bool = False
    # The workflow event (GITHUB_EVENT_NAME). The fork gate skips a plain pull_request run only.
    event_name: str = ""
    # When the ceiling is exceeded, the run always aborts before any LLM call
    # (a skip comment is posted, same mechanism as the max-diff-lines skip)
    # -- but by default this is NOT treated as a CI failure (exit 0), mirroring
    # fail_on_findings' "off by default" design: one unusually large PR
    # shouldn't break a required status check on its own. Set true to exit
    # code 2 instead, the same code fail_on_findings uses for its own
    # opt-in "treat this as blocking" gate.
    fail_on_cost_ceiling: bool = False
    # What to do when AI_MAX_COST_USD is set but a model in this run has no
    # row in config/model-pricing.json (#977). Such a model is estimated at
    # $0, so the ceiling cannot bound it. "warn" (default) runs the review
    # and puts a visible notice in the summary comment and step summary.
    # "block" skips the review before any LLM call, through the same skip
    # path as an exceeded ceiling. No effect when max_cost_usd is 0.
    cost_ceiling_unpriced: str = "warn"
    # #1056: skip the review before any LLM call when an agent's estimated
    # tokens (input plus output cap) exceed this fraction of the model's
    # context window (``context_window`` in config/model-pricing.json). 0
    # disables the check. A model with no ``context_window`` is not checked.
    context_window_margin: float = 0.9
    # Exit 2 instead of 0 on a context-window skip, like fail_on_cost_ceiling.
    fail_on_context_window: bool = False

    # --- Slash commands + feedback loop ---
    enable_feedback_loop: bool = False
    feedback_branch: str = "ai-pr-review-bot"
    feedback_max_tokens: int = 2048
    feedback_retention_count: int = 500
    feedback_retention_age_days: int = 365

    # --- Provider credentials ---
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    google_api_key: str = ""
    bedrock_api_key: str = ""
    bedrock_api_url: str = ""
    openai_base_url: str = ""
    gh_token: str = ""

    # --- GitHub ---
    github_repository: str = ""

    # --- Bitbucket ---
    bitbucket_email: str = ""
    bitbucket_api_token: str = ""
    bitbucket_workspace: str = ""
    bitbucket_repo_slug: str = ""

    # --- GitLab ---
    gitlab_token: str = ""
    gitlab_api_url: str = "https://gitlab.com"
    gitlab_project_id: str = ""
    gitlab_mr_diff_base_sha: str = ""
    gitlab_bot_username: str = ""
    ci_project_id: str = ""
    ci_project_path: str = ""
    ci_merge_request_iid: str = ""
    ci_merge_request_diff_base_sha: str = ""
    ci_job_token: str = ""

    # --- Recording ---
    record_dir: str = ""

    # --- Structured logging ---
    log_format: str = "human"
    log_level: str = "WARNING"

    # --- Telemetry ---
    telemetry_enabled: bool = False
    telemetry_sink: str = ""

    @field_validator("review_mode")
    @classmethod
    def _validate_review_mode(cls, v: str) -> str:
        # '' means "not explicitly set" (action.yml's review-mode input
        # defaults to '' — see #policy.py) — deferred to policy.yml routing,
        # else the hardcoded 'quick' default, resolved in
        # review/runtime.py:build_review_runtime before dispatch. It is
        # never a valid mode by the time agents actually run.
        if v not in ("", "quick", "full"):
            raise ValueError(f"review_mode must be 'quick' or 'full', got {v!r}")
        return v

    @field_validator("vcs_provider")
    @classmethod
    def _validate_vcs_provider(cls, v: str) -> str:
        if v not in ("github", "bitbucket", "gitlab"):
            raise ValueError(f"vcs_provider must be github/bitbucket/gitlab, got {v!r}")
        return v

    @field_validator("policy_source")
    @classmethod
    def _validate_policy_source(cls, v: str) -> str:
        if v not in ("base-ref", "workspace"):
            raise ValueError(f"policy_source must be 'base-ref' or 'workspace', got {v!r}")
        return v

    @field_validator("exclude_patterns_mode")
    @classmethod
    def _validate_exclude_patterns_mode(cls, v: str) -> str:
        normalized = v.lower()
        if normalized not in ("append", "replace"):
            raise ValueError(
                f"exclude_patterns_mode must be 'append' or 'replace', got {v!r}"
            )
        return normalized

    @field_validator("analyzers", "exclude_analyzers")
    @classmethod
    def _validate_analyzer_names(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if not v:
            return v
        # Lazy import (inside _validate_analyzer_names_list) to avoid pulling
        # all native analyzer modules into config at startup.
        return _validate_analyzer_names_list(v)

    @field_validator("agents", "exclude_agents")
    @classmethod
    def _validate_agent_names(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if not v:
            return v
        from ai_pr_review.agents.roster import AGENT_NAMES  # noqa: PLC0415
        return _validate_names_tuple(v, AGENT_NAMES, "agent")

    @field_validator("temperature")
    @classmethod
    def _validate_temperature(cls, v: float) -> float:
        if not (0.0 <= v <= 2.0):
            raise ValueError(f"temperature must be in [0, 2], got {v}")
        return v

    @field_validator("confidence_threshold")
    @classmethod
    def _validate_confidence(cls, v: int) -> int:
        if not (0 <= v <= 100):
            raise ValueError(f"confidence_threshold must be 0-100, got {v}")
        return v

    @field_validator("max_tokens_per_agent")
    @classmethod
    def _clamp_max_tokens_per_agent(cls, v: int) -> int:
        from ai_pr_review.agents.roster import (  # noqa: PLC0415
            MAX_OUTPUT_TOKENS_MAX,
            MAX_OUTPUT_TOKENS_MIN,
        )

        _MIN, _MAX = MAX_OUTPUT_TOKENS_MIN, MAX_OUTPUT_TOKENS_MAX
        if v < _MIN:
            print(
                f"WARNING: AI_MAX_TOKENS_PER_AGENT={v} is below minimum {_MIN}; clamping to {_MIN}. "
                "Review will proceed with this value.",
                file=sys.stderr,
            )
            return _MIN
        if v > _MAX:
            print(
                f"WARNING: AI_MAX_TOKENS_PER_AGENT={v} exceeds maximum {_MAX}; clamping to {_MAX}. "
                "Review will proceed with this value.",
                file=sys.stderr,
            )
            return _MAX
        return v

    @field_validator("analyzer_diff_scope")
    @classmethod
    def _validate_analyzer_diff_scope(cls, v: str) -> str:
        if v not in ("cap", "drop", "off"):
            raise ValueError(f"analyzer_diff_scope must be 'cap', 'drop', or 'off', got {v!r}")
        return v

    @field_validator("approval_ceiling")
    @classmethod
    def _validate_approval_ceiling(cls, v: str) -> str:
        from ai_pr_review.review.outcome import normalize_approval_ceiling

        try:
            return normalize_approval_ceiling(v)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("cost_ceiling_unpriced")
    @classmethod
    def _validate_cost_ceiling_unpriced(cls, v: str) -> str:
        # Raise, not warn-and-default: this is a safety knob, and silently
        # falling back to "warn" on a typo such as "blok" is the failure it
        # exists to prevent (same reasoning as approval_ceiling).
        normalized = v.strip().lower()
        if normalized not in ("warn", "block"):
            raise ValueError(f"cost_ceiling_unpriced must be 'warn' or 'block', got {v!r}")
        return normalized

    @field_validator("context_window_margin")
    @classmethod
    def _validate_context_window_margin(cls, v: float) -> float:
        # Raise, not clamp: a margin above 1 would let a prompt past the
        # window, and a typo such as 90 (meaning 90%) must not pass silently.
        if not 0.0 <= v <= 1.0:
            raise ValueError(f"context_window_margin must be between 0 and 1, got {v!r}")
        return v

    @field_validator("token_usage_display")
    @classmethod
    def _validate_token_usage_display(cls, v: str) -> str:
        normalized = v.lower()
        if normalized not in ("compact", "full", "off"):
            raise ValueError(
                f"token_usage_display must be 'compact', 'full', or 'off', got {v!r}"
            )
        return normalized

    @field_validator("token_usage_warn_usd")
    @classmethod
    def _clamp_token_usage_warn_usd(cls, v: float) -> float:
        if v < 0:
            print(
                f"WARNING: AI_TOKEN_USAGE_WARN_USD={v} is negative; clamping to 0 "
                "(warning disabled). Review will proceed with this value.",
                file=sys.stderr,
            )
            return 0.0
        return v

    @field_validator("max_cost_usd")
    @classmethod
    def _clamp_max_cost_usd(cls, v: float) -> float:
        # NaN and +-inf both defeat enforce_cost_ceiling's own <= comparisons
        # (any comparison against NaN is False; inf's "never exceeded" side
        # effect is an accident of float semantics, not an intentional
        # "no ceiling" spelling) -- reject both the same way a negative
        # value already is, rather than let either reach enforcement.
        if not math.isfinite(v):
            print(
                f"WARNING: AI_MAX_COST_USD={v} is not a finite number; "
                "clamping to 0 (ceiling disabled). Review will proceed with "
                "this value.",
                file=sys.stderr,
            )
            return 0.0
        if v < 0:
            print(
                f"WARNING: AI_MAX_COST_USD={v} is negative; clamping to 0 "
                "(ceiling disabled). Review will proceed with this value.",
                file=sys.stderr,
            )
            return 0.0
        return v

    @field_validator("fork_max_cost_usd")
    @classmethod
    def _fork_max_cost_usd_falls_back(cls, v: float) -> float:
        # An unusable value must not switch the fork cost ceiling off. Use the default instead.
        if not math.isfinite(v) or v <= 0:
            print(
                f"WARNING: AI_FORK_MAX_COST_USD={v} is not a finite number above 0; "
                "using the default of 2.0.",
                file=sys.stderr,
            )
            return 2.0
        return v

    @field_validator("fork_daily_max_cost_usd")
    @classmethod
    def _fork_daily_max_cost_usd_falls_back(cls, v: float) -> float:
        # An unusable value must not lift the daily cap. Use the default instead. 0 is valid and pauses all.
        if not math.isfinite(v) or v < 0:
            print(
                f"WARNING: AI_FORK_DAILY_MAX_COST_USD={v} is not a finite, non-negative number; "
                "using the default of 50.0.",
                file=sys.stderr,
            )
            return 50.0
        return v

    @field_validator("fork_daily_reserved_share")
    @classmethod
    def _fork_daily_reserved_share_falls_back(cls, v: float) -> float:
        if not math.isfinite(v) or v < 0 or v > 1:
            print(
                f"WARNING: AI_FORK_DAILY_RESERVED_SHARE={v} is not a number from 0 to 1; "
                "using the default of 0.7.",
                file=sys.stderr,
            )
            return 0.7
        return v

    @field_validator("fork_policy")
    @classmethod
    def _fork_policy_falls_back(cls, v: str) -> str:
        # An unknown value must not open the gate. The default is block, but an unknown value falls
        # back to the SAFEST policy that still reviews (label pauses a fork until a maintainer
        # approves), never to auto.
        value = v.strip().lower()
        if value not in FORK_POLICIES:
            print(
                f"WARNING: AI_FORK_POLICY={v!r} is not one of auto, label, block; "
                f"using {SAFEST_FORK_POLICY!r}.",
                file=sys.stderr,
            )
            return SAFEST_FORK_POLICY
        return value

    @field_validator("log_format")
    @classmethod
    def _validate_log_format(cls, v: str) -> str:
        if v not in ("human", "json"):
            raise ValueError(f"log_format must be 'human' or 'json', got {v!r}")
        return v

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, v: str) -> str:
        valid = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
        if v.upper() not in valid:
            raise ValueError(f"log_level must be one of {valid}, got {v!r}")
        return v.upper()

    @model_validator(mode="before")
    @classmethod
    def _from_env(cls, data: object) -> object:
        """When called with no args, load from environment."""
        if data:
            return data
        return {}

    @classmethod
    def from_env(cls) -> ReviewConfig:
        """Load config from environment variables. Raises ConfigError on unknown AI_* vars."""
        _check_unknown_ai_vars()
        _check_deprecated_noop_env_vars()
        _validate_per_agent_max_tokens_env()

        review_target = os.environ.get("REVIEW_TARGET", "pr").strip().lower()
        _check_deprecated_review_target(review_target)

        _bool = _bool_env

        _int = _int_env

        def _float(key: str, default: float) -> float:
            raw = os.environ.get(key, str(default))
            if not raw.strip():
                # A workflow that forwards an unset repository variable sets the name to an empty string.
                return default
            try:
                return float(raw)
            except ValueError:
                print(
                    f"WARNING: {key}={raw!r} is not a valid float; using default {default}. Review will proceed with this default.",
                    file=sys.stderr,
                )
                return default

        return cls(
            provider=os.environ.get("AI_PROVIDER", "anthropic").strip(),
            model_standard=os.environ.get("AI_MODEL_STANDARD", "").strip(),
            model_premium=os.environ.get("AI_MODEL_PREMIUM", "").strip(),
            review_mode=os.environ.get("AI_REVIEW_MODE", "quick").strip(),
            temperature=_float("AI_TEMPERATURE", 0.3),
            dry_run=_bool("AI_DRY_RUN"),
            pr_number=os.environ.get("PR_NUMBER", ""),
            base_ref=os.environ.get("BASE_REF", ""),
            head_ref=os.environ.get("HEAD_REF", ""),
            head_sha=os.environ.get("HEAD_SHA", ""),
            vcs_provider=os.environ.get("VCS_PROVIDER", "github").strip(),
            review_target=review_target,
            force_full_diff=_bool("FORCE_FULL_DIFF"),
            policy_source=os.environ.get("AI_POLICY_SOURCE", "base-ref").strip() or "base-ref",
            parallel=_bool("AI_PARALLEL", True),
            analyzer_concurrency=max(1, _int("AI_ANALYZER_CONCURRENCY", 4)),
            max_inline=_int("AI_MAX_INLINE", 25),
            max_tokens_per_agent=_int("AI_MAX_TOKENS_PER_AGENT", 32768),
            enable_suggestions=_bool("AI_ENABLE_SUGGESTIONS", True),
            llm_prompt_caching=os.environ.get("LLM_PROMPT_CACHING", "auto"),
            confidence_threshold=_int("AI_CONFIDENCE_THRESHOLD", 75),
            max_diff_lines=_int("MAX_DIFF_LINES", 5000),
            disable_gate_architecture=_bool("AI_DISABLE_GATE_ARCHITECTURE"),
            disable_gate_security=_bool("AI_DISABLE_GATE_SECURITY"),
            disable_gate_edge_case=_bool("AI_DISABLE_GATE_EDGE_CASE"),
            ignore_merge_commits=_bool("AI_IGNORE_MERGE_COMMITS", True),
            enable_context_enrichment=_bool("AI_CONTEXT_ENRICHMENT", True),
            context_max_tokens=_int("AI_CONTEXT_MAX_TOKENS", 8192),
            context_lookup_lines=_int("AI_CONTEXT_LOOKUP_LINES", 8),
            context_max_queries=_int("AI_CONTEXT_MAX_QUERIES", 200),
            sarif_paths=tuple(
                p.strip()
                for p in os.environ.get("AI_SARIF_PATHS", "").split(",")
                if p.strip()
            ),
            exclude_patterns=tuple(
                p.strip()
                for p in os.environ.get("AI_EXCLUDE_PATTERNS", "").split(",")
                if p.strip()
            ),
            exclude_patterns_mode=os.environ.get("AI_EXCLUDE_PATTERNS_MODE", "append"),
            analyzers=tuple(
                p.strip()
                for p in os.environ.get("AI_ANALYZERS", "").split(",")
                if p.strip()
            ),
            exclude_analyzers=tuple(
                p.strip()
                for p in os.environ.get("AI_EXCLUDE_ANALYZERS", "").split(",")
                if p.strip()
            ),
            agents=tuple(
                p.strip()
                for p in os.environ.get("AI_AGENTS", "").split(",")
                if p.strip()
            ),
            exclude_agents=tuple(
                p.strip()
                for p in os.environ.get("AI_EXCLUDE_AGENTS", "").split(",")
                if p.strip()
            ),
            analyzer_diff_scope=os.environ.get("AI_ANALYZER_DIFF_SCOPE", "cap"),
            analyzer_env_passthrough=tuple(
                p.strip()
                for p in os.environ.get("AI_ANALYZER_ENV_PASSTHROUGH", "").split(",")
                if p.strip()
            ),
            suppress_walkthrough=_bool("AI_SUPPRESS_WALKTHROUGH"),
            enable_judge_pass=_bool("AI_JUDGE_PASS", True),
            finding_badges=_bool("AI_FINDING_BADGES", True),
            fail_on_findings=_bool("AI_FAIL_ON_FINDINGS"),
            approval_ceiling=os.environ.get("AI_APPROVAL_CEILING", "approve").strip() or "approve",
            token_usage_display=os.environ.get("AI_TOKEN_USAGE_DISPLAY", "compact").strip() or "compact",
            token_usage_warn_usd=_float("AI_TOKEN_USAGE_WARN_USD", 1.00),
            max_cost_usd=_float("AI_MAX_COST_USD", 0.0),
            fork_max_cost_usd=_float("AI_FORK_MAX_COST_USD", 2.0),
            fork_daily_max_cost_usd=_float("AI_FORK_DAILY_MAX_COST_USD", 50.0),
            fork_daily_reserved_share=_float("AI_FORK_DAILY_RESERVED_SHARE", 0.7),
            # An unset or empty value (a workflow that forwards an unset variable) gets the default.
            fork_policy=os.environ.get("AI_FORK_POLICY", "").strip() or DEFAULT_FORK_POLICY,
            fork_trusted_associations=resolve_trusted_associations(
                os.environ.get("AI_FORK_TRUSTED_ASSOCIATIONS"),
                parse_trust_nobody(os.environ.get("AI_FORK_TRUST_NOBODY"))),
            fail_on_fork_gate=_bool("AI_FAIL_ON_FORK_GATE"),
            event_name=os.environ.get("GITHUB_EVENT_NAME", "").strip(),
            fail_on_cost_ceiling=_bool("AI_FAIL_ON_COST_CEILING"),
            cost_ceiling_unpriced=os.environ.get("AI_COST_CEILING_UNPRICED", "warn").strip() or "warn",
            context_window_margin=_float("AI_CONTEXT_WINDOW_MARGIN", 0.9),
            fail_on_context_window=_bool("AI_FAIL_ON_CONTEXT_WINDOW"),
            enable_feedback_loop=_bool("AI_FEEDBACK_LOOP"),
            feedback_branch=os.environ.get("AI_FEEDBACK_BRANCH", "ai-pr-review-bot"),
            feedback_max_tokens=_int("AI_FEEDBACK_MAX_TOKENS", 2048),
            feedback_retention_count=_int("AI_FEEDBACK_RETENTION_COUNT", 500),
            feedback_retention_age_days=_int("AI_FEEDBACK_RETENTION_AGE_DAYS", 365),
            anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", "").strip(),
            openai_api_key=os.environ.get("OPENAI_API_KEY", "").strip(),
            google_api_key=os.environ.get("GOOGLE_API_KEY", "").strip(),
            bedrock_api_key=os.environ.get("BEDROCK_API_KEY", "").strip(),
            bedrock_api_url=os.environ.get("BEDROCK_API_URL", "").strip(),
            openai_base_url=os.environ.get("OPENAI_BASE_URL", "").strip(),
            gh_token=(os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip(),
            github_repository=os.environ.get("GITHUB_REPOSITORY", "").strip(),
            bitbucket_email=os.environ.get("BITBUCKET_EMAIL", ""),
            bitbucket_api_token=os.environ.get("BITBUCKET_API_TOKEN", "").strip(),
            bitbucket_workspace=os.environ.get("BITBUCKET_WORKSPACE", ""),
            bitbucket_repo_slug=os.environ.get("BITBUCKET_REPO_SLUG", ""),
            gitlab_token=os.environ.get("GITLAB_TOKEN", "").strip(),
            gitlab_api_url=os.environ.get("GITLAB_API_URL", "https://gitlab.com").strip(),
            gitlab_project_id=os.environ.get("GITLAB_PROJECT_ID", ""),
            gitlab_mr_diff_base_sha=os.environ.get("GITLAB_MR_DIFF_BASE_SHA", ""),
            gitlab_bot_username=os.environ.get("GITLAB_BOT_USERNAME", ""),
            ci_project_id=os.environ.get("CI_PROJECT_ID", ""),
            ci_project_path=os.environ.get("CI_PROJECT_PATH", ""),
            ci_merge_request_iid=os.environ.get("CI_MERGE_REQUEST_IID", ""),
            ci_merge_request_diff_base_sha=os.environ.get(
                "CI_MERGE_REQUEST_DIFF_BASE_SHA", ""
            ),
            ci_job_token=os.environ.get("CI_JOB_TOKEN", "").strip(),
            record_dir=os.environ.get("AI_PR_REVIEW_RECORD_DIR", ""),
            log_format=os.environ.get("AI_LOG_FORMAT", "human"),
            log_level=os.environ.get("AI_LOG_LEVEL", "WARNING"),
            telemetry_enabled=_bool("AI_TELEMETRY_ENABLED", False),
            telemetry_sink=os.environ.get("AI_TELEMETRY_SINK", ""),
        )

    def resolve_models(self) -> ReviewConfig:
        """Return a copy with provider model defaults applied.

        Fills in AI_MODEL_STANDARD / AI_MODEL_PREMIUM defaults per provider
        when they are not set in the environment.
        openai-compatible is left as-is (user must specify).
        """
        _PROVIDER_DEFAULTS: dict[str, tuple[str, str]] = {
            "anthropic":    ("claude-sonnet-5-5",                   "claude-opus-5-5"),
            "openai":       ("gpt-6-luna",                          "gpt-6.1-sol"),
            "google":       ("gemini-3.5-flash-lite",               "gemini-3.8-flash"),
            "bedrock-proxy": ("us.anthropic.claude-sonnet-5",       "global.anthropic.claude-opus-4-7"),
        }
        std = self.model_standard
        prem = self.model_premium
        if self.provider in _PROVIDER_DEFAULTS:
            default_std, default_prem = _PROVIDER_DEFAULTS[self.provider]
            std = std or default_std
            prem = prem or default_prem
        elif self.provider == "openai-compatible":
            # No universal default; keep as-is and let DispatchContext validate.
            prem = prem or std
        else:
            if not std or not prem:
                valid = list(_PROVIDER_DEFAULTS) + ["openai-compatible"]
                raise ConfigError(
                    f"Unknown provider {self.provider!r}; no model defaults available. "
                    f"Set AI_MODEL_STANDARD and AI_MODEL_PREMIUM. Valid built-in providers: {valid}."
                )

        # AI_PARALLEL=true → 4 concurrent calls; false → 1 (serial).
        concurrency = 4 if self.parallel else 1
        # Mirror: parallel=false also serializes analyzer subprocesses.
        analyzer_concurrency = 1 if not self.parallel else self.analyzer_concurrency

        return self.model_copy(update={
            "model_standard": std,
            "model_premium": prem,
            "concurrency": concurrency,
            "analyzer_concurrency": analyzer_concurrency,
        })
