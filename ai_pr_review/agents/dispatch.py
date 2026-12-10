"""Agent dispatch and parallelism layer."""

from __future__ import annotations

import logging
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import anyio

from ai_pr_review.agents.roster import AgentSpec, get_agent
from ai_pr_review.config import resolve_agent_max_tokens
from ai_pr_review.languages import detect_language
from ai_pr_review.llm.base import LLMRequest, LLMResponse
from ai_pr_review.text_safety import safe_code

_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Value objects
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TokenUsage:
    input: int
    output: int
    cache_creation: int
    cache_read: int
    model: str
    thinking_tokens: int = 0
    """Portion of `output` spent on extended/adaptive thinking, when the
    provider reports it (currently Anthropic, Google, and OpenAI). Zero for
    providers/responses that don't report it. See #592: a response can
    exhaust `output`/`max_tokens` entirely on thinking, producing no text."""


@dataclass(frozen=True)
class AgentResult:
    name: str
    output: str
    token_log: TokenUsage | None
    truncated: bool
    prompt_degraded: bool = False
    """True when a non-fatal prompt fragment was missing (e.g.
    suggestion-addendum.md). The agent still ran to completion, but its
    prompt was incomplete — callers may want to surface this to the user
    or exclude the output from downstream consumers that require the
    missing capability."""
    context_tokens_used: int = 0
    """Token count of the <symbol-context> block prepended for this agent.
    Zero when context enrichment was disabled or produced no context.
    E4.S3: used by the CLI to populate the Context enrichment row in the
    token cost table."""
    profile_tokens_used: int = 0
    """Token count of the language-profile text prepended for this agent.
    Zero when no profile text was available (or the agent is not
    context_enrichment_eligible). Used by the CLI to populate the Language
    profiles row in the token cost table."""
    effective_max_tokens: int = 0
    """The actual `max_tokens` sent to the LLM for this call, after
    resolving the full precedence chain (per-agent AI_MAX_TOKENS_<AGENT>
    override > AI_MAX_TOKENS_PER_AGENT > roster default -- see
    `resolve_agent_max_tokens`). `reporting.py`'s token table reads this
    directly rather than re-deriving an approximation from the roster plus
    the global override alone, which would show a stale/wrong cap whenever
    a per-agent override (#191) is actually in effect."""
    elapsed_ms: int = 0
    """Wall-clock milliseconds from call start to response received.
    E4.S4: used by cli.py to populate agent_latency_ms in TelemetryEvent."""
    stop_reason: str = ""
    """Raw provider stop/finish reason (e.g. "end_turn", "max_tokens").
    See #592: surfaced so telemetry can alert on truncation rates without
    a human reading container logs after the fact."""
    fallback_from_model: str | None = None
    """Set when the premium model's call was blocked by the provider's
    content filter (exit code 3, e.g. Anthropic stop_reason="refusal") and
    this result came from a same-agent retry on the standard model instead.
    None when no fallback occurred. See #810: an isolated refusal on one
    model must not silently drop an agent's coverage for the whole review."""


@dataclass(frozen=True)
class FailedAgent:
    name: str
    reason: str
    exit_code: int
    elapsed_ms: int
    model: str = ""


@dataclass(frozen=True)
class _SharedPromptFragments:
    """Shared prompt fragments loaded once per run and threaded via DispatchContext.

    All three are required for finding-producing agents; suggestion_addendum is
    optional (empty string when the file is absent).
    """

    governance: str
    knowledge_cutoff: str
    findings_trailer: str
    suggestion_addendum: str  # "" when file absent or suggestions disabled


def load_shared_prompt_fragments(
    script_dir: Path,
    enable_suggestions: bool = True,
) -> _SharedPromptFragments:
    """Load the four shared prompt fragments from disk once per run.

    Raises FileNotFoundError when a required fragment is missing (governance,
    knowledge-cutoff, or findings trailer). Returns a _SharedPromptFragments
    with suggestion_addendum="" when the suggestion file is absent or
    enable_suggestions is False.
    """
    prompts_dir = script_dir / "prompts"
    governance_path = prompts_dir / "_governance.md"
    cutoff_path = prompts_dir / "_knowledge-cutoff.md"
    trailer_path = prompts_dir / "_trailer-findings.md"
    suggestion_path = prompts_dir / "suggestion-addendum.md"

    if not governance_path.exists():
        raise FileNotFoundError(
            f"governance fragment not found: {governance_path}; "
            "this file is required for agents that produce findings"
        )
    if not cutoff_path.exists():
        raise FileNotFoundError(
            f"knowledge-cutoff fragment not found: {cutoff_path}; "
            "this file is required for agents that produce findings"
        )
    if not trailer_path.exists():
        raise FileNotFoundError(
            f"findings trailer not found: {trailer_path}; "
            "this file is required for agents that emit json-findings blocks"
        )

    suggestion_text = ""
    if enable_suggestions and suggestion_path.exists():
        suggestion_text = suggestion_path.read_text()

    return _SharedPromptFragments(
        governance=governance_path.read_text(),
        knowledge_cutoff=cutoff_path.read_text(),
        findings_trailer=trailer_path.read_text(),
        suggestion_addendum=suggestion_text,
    )


@dataclass
class DispatchContext:
    script_dir: Path
    mode: str
    diff_path: Path
    provider: str
    standard_model: str = ""
    premium_model: str = ""
    enable_suggestions: bool = True
    prompt_caching_env: str = "auto"
    # --- Context enrichment ---
    enable_context_enrichment: bool = False
    context_max_tokens: int = 8192
    context_lookup_lines: int = 8
    context_max_queries: int = 200
    repo_root: Path = field(default_factory=Path.cwd)
    changed_files: list[str] = field(default_factory=list)
    # --- Feedback loop ---
    feedback_addendum: str = ""
    # Run-shared PR title/description + file manifest block (#813), built once
    # via review.pr_context.build_shared_context_block and threaded to every
    # finding agent except blind-hunter (gated the same way as language
    # profiles, on AgentSpec.context_enrichment_eligible). "" when the
    # provider's get_pr_description() failed or returned nothing usable.
    shared_context_block: str = ""
    # #316: user-configurable per-agent output cap (0 = use roster default)
    max_tokens_per_agent: int = 0
    # #356: user-configurable temperature for agent LLM calls
    temperature: float = 0.3
    # Whole concatenated language-profile markdown for every language detected
    # in the diff manifest (#814: retired per-agent routed-subset selection
    # via the deleted ProfileRouter/language_profile_sections.py). Built once
    # per run in build_review_runtime() via load_language_profiles(); "" when
    # no profiles were loaded (e.g. non-code changes, or tests that don't set
    # it). Injected whole into every context_enrichment_eligible agent's
    # system_prefix, same gate as before.
    language_profile_text: str = ""
    # Pre-loaded shared prompt fragments (governance, knowledge-cutoff, trailer,
    # suggestion-addendum). None means not yet loaded; effective_prompt will read
    # them from disk the first time and cache them here. Callers that construct
    # DispatchContext directly (e.g. in tests) may leave this as None — the
    # first effective_prompt call will populate it transparently.
    _shared_prompt_fragments: _SharedPromptFragments | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.standard_model:
            raise ValueError(
                "DispatchContext.standard_model must be non-empty "
                "(empty premium_model is acceptable; dispatch falls back to standard)"
            )


# ---------------------------------------------------------------------------
# Prompt composition
# ---------------------------------------------------------------------------

def effective_prompt(
    agent_name: str,
    base_prompt_path: Path,
    script_dir: Path,
    enable_suggestions: bool,
    shared_fragments: _SharedPromptFragments | None = None,
) -> tuple[str, bool]:
    """Compose the effective prompt text and a degraded-flag for an agent.

    Returns ``(prompt_text, degraded)``. ``degraded=True`` signals that a
    non-fatal prompt fragment was skipped — currently only the
    suggestion-addendum. The agent can still run; callers may want to
    surface this to operators.

    Raises ``FileNotFoundError`` when a required fragment is missing (base
    prompt, knowledge-cutoff, or findings trailer).

    Whether an agent gets the governance/knowledge-cutoff/findings-trailer
    tail at all, and whether it's further eligible for the suggestion
    addendum, is read from its ``AgentSpec`` (``has_findings_trailer`` /
    ``suggestion_eligible`` — #802; formerly two module-level frozensets
    here).

    Performance: when ``shared_fragments`` is provided (pre-loaded once per
    run via ``load_shared_prompt_fragments``), the four shared files are read
    from memory rather than disk. When it is None, this loads them from disk
    itself via ``load_shared_prompt_fragments`` (used by tests and callers
    that construct DispatchContext without populating
    _shared_prompt_fragments) — same required-fragment checks and error
    messages, just no longer duplicated inline.
    """
    spec = get_agent(agent_name)
    if not spec.has_findings_trailer:
        return base_prompt_path.read_text(), False

    if not base_prompt_path.exists():
        raise FileNotFoundError(
            f"base prompt not found for agent '{agent_name}': {base_prompt_path}"
        )

    if shared_fragments is None:
        shared_fragments = load_shared_prompt_fragments(script_dir, enable_suggestions)

    # Composition order: base → _governance → _knowledge-cutoff → _trailer-findings → (suggestion).
    # Governance leads the shared tail; cutoff/trailer/suggestion bytes stay
    # byte-identical to preserve prompt-cache locality.
    parts = [
        base_prompt_path.read_text(),
        shared_fragments.governance,
        shared_fragments.knowledge_cutoff,
        shared_fragments.findings_trailer,
    ]
    degraded = False
    if enable_suggestions and spec.suggestion_eligible:
        if shared_fragments.suggestion_addendum:
            parts.append(shared_fragments.suggestion_addendum)
        else:
            degraded = True
            prompts_dir = script_dir / "prompts"
            suggestion_path = prompts_dir / "suggestion-addendum.md"
            print(
                f"\n[ai-pr-review] WARNING: suggestion-addendum fragment missing at {suggestion_path}; "
                f"agent '{agent_name}' will run without suggestion instructions",
                file=sys.stderr,
            )

    return "\n".join(parts), degraded


def _is_uncatchable(exc: BaseException) -> bool:
    """True for exceptions that must always propagate rather than becoming a
    FailedAgent: KeyboardInterrupt (so Ctrl-C still aborts the run) and the
    current async backend's task-cancellation exception (so anyio/asyncio
    structured-concurrency cancellation isn't swallowed and converted into a
    plain failure result, which would block sibling tasks from actually
    cancelling). See #810 review finding F2."""
    return isinstance(exc, (KeyboardInterrupt, anyio.get_cancelled_exc_class()))


def _format_exception_chain(exc: BaseException) -> str:
    """Render an exception and its __cause__/__context__ chain into one string.

    FailedAgent.reason stores this so root-cause context is preserved when an
    agent wraps an upstream error (e.g. `httpx.HTTPStatusError` raised from
    inside a custom `RuntimeError`).

    If the chain is cyclic or deeper than 16 links, an explicit marker is
    appended so callers can distinguish a truncated chain from a naturally
    terminated one.
    """
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    max_depth = 16
    truncated_reason: str | None = None
    while current is not None:
        if id(current) in seen:
            truncated_reason = "<cycle detected>"
            break
        if len(parts) >= max_depth:
            truncated_reason = f"<truncated after {max_depth} links>"
            break
        seen.add(id(current))
        parts.append(f"{type(current).__name__}: {current}")
        # __cause__ (explicit `raise X from Y`) takes precedence over __context__
        # (implicit during-handling chain). Only follow __context__ when
        # __suppress_context__ is False (the default).
        nxt = current.__cause__
        if nxt is None and not getattr(current, "__suppress_context__", False):
            nxt = current.__context__
        current = nxt
    rendered = " | caused by ".join(parts)
    if truncated_reason is not None:
        rendered += f" | {truncated_reason}"
    return rendered


# ---------------------------------------------------------------------------
# Tier runner
# ---------------------------------------------------------------------------

LLMCall = Callable[[LLMRequest], Awaitable[LLMResponse]]


@dataclass(frozen=True)
class _EnrichmentBlock:
    """Pre-computed context-enrichment payload, shared across all agents in a tier.

    Built once at the top of ``run_tier`` because every input
    (``diff_text``, ``changed_files``, ``repo_root``, ``language``,
    ``context_lookup_lines``, ``context_max_tokens``) is fixed for the run —
    every agent that opted into enrichment would otherwise reparse the diff
    and re-run the symbol lookup with identical inputs and identical outputs.
    """

    text: str
    tokens: int


def _compute_context_enrichment_block(
    diff_text: str,
    context: DispatchContext,
) -> _EnrichmentBlock | None:
    """Run the diff-parse + symbol-lookup + budget once for the whole tier.

    Returns ``None`` when enrichment is disabled or yields nothing useful;
    callers fall back to the raw diff. Errors are logged and swallowed so a
    bad parse never breaks the dispatch (fail-soft, matches per-agent legacy
    behavior).
    """
    if not context.enable_context_enrichment:
        return None
    try:
        from ai_pr_review.context.budget import build_context_block, estimate_tokens
        from ai_pr_review.context.symbols import lookup_definitions
        from ai_pr_review.context.treesitter import extract_symbol_refs

        language = _detect_primary_language(context.changed_files)
        refs = extract_symbol_refs(diff_text, language)
        if not refs:
            return None
        defs = lookup_definitions(
            refs,
            context.repo_root,
            context.changed_files,
            language=language,
            lookup_lines=context.context_lookup_lines,
            max_queries=context.context_max_queries,
        )
        ctx_text = build_context_block(defs, max_tokens=context.context_max_tokens)
        if not ctx_text:
            return None
        ctx_tokens = estimate_tokens(ctx_text)
        _log.info(
            "context enrichment: lang=%s refs=%d defs=%d block≈%d tokens "
            "(computed once for the tier)",
            language, len(refs), len(defs), ctx_tokens,
        )
        return _EnrichmentBlock(text=ctx_text, tokens=ctx_tokens)
    except Exception as exc:
        # exc_info=True so unexpected errors (MemoryError, bugs in
        # build_context_block, etc.) are distinguishable from expected
        # failures (missing grammar, ripgrep absent) in production logs.
        _log.warning("context enrichment failed: %s", exc, exc_info=True)
        return None


def _build_user_message(
    diff_text: str,
    spec: AgentSpec,
    context: DispatchContext,
    enrichment: _EnrichmentBlock | None = None,
) -> tuple[str, int]:
    """Build the user message for an agent.

    When ``enrichment`` is provided AND ``spec.context_enrichment_eligible`` is
    true, prepends the precomputed ``<symbol-context>`` block to the diff and
    returns the block's token count for telemetry. Otherwise returns the raw
    diff. The expensive parse + symbol lookup happens once per tier in
    ``_compute_context_enrichment_block``; this function is now a near-trivial
    formatter.
    """
    if enrichment is None or not spec.context_enrichment_eligible:
        return diff_text, 0
    return enrichment.text + "\n\n" + diff_text, enrichment.tokens


def _unique_language_labels(changed_files: list[str]) -> list[str]:
    """Return ordered unique language labels for changed_files.

    Iterates files in order, emitting each label the first time it appears.
    Uses detect_language() from ai_pr_review.languages so the mapping stays
    in sync with the single source of truth (_EXT_MAP).
    """
    seen: set[str] = set()
    labels: list[str] = []
    for f in changed_files:
        ext = f.rsplit(".", 1)[-1].lower() if "." in f else ""
        label = detect_language(ext)
        if label and label not in seen:
            seen.add(label)
            labels.append(label)
    return labels


# `detect_language()` returns display keys. Context enrichment (tree-sitter
# and symbol lookup) uses other names for some of them.
_ENRICHMENT_KEY: dict[str, str] = {"c++": "cpp"}


def _enrichment_language(path: str) -> str:
    """Lowercase language key for one path, in the names enrichment uses."""
    base = path.rsplit("/", 1)[-1]
    lowered = base.lower()
    if base.startswith("Dockerfile") or lowered.endswith(".dockerfile"):
        return "dockerfile"
    ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
    label = detect_language(ext)
    if not label:
        return ""
    lang = label.lower()
    return _ENRICHMENT_KEY.get(lang, lang)


def _detect_primary_language(changed_files: list[str]) -> str:
    """Return the most common language key from a list of file paths.

    Delegates to detect_language() so the extension mapping stays in sync
    with the single source of truth (_EXT_MAP in ai_pr_review.languages).
    A Dockerfile has no extension, so it is found by name. The key is the one
    that tree-sitter grammar selection and symbol lookup use (``cpp``, not ``c++``).
    """
    counts: dict[str, int] = {}
    for f in changed_files:
        lang = _enrichment_language(f)
        if lang:
            counts[lang] = counts.get(lang, 0) + 1
    if not counts:
        return ""
    return max(counts, key=lambda k: counts[k])


async def _run_single_agent(
    spec: AgentSpec,
    llm_call: LLMCall,
    context: DispatchContext,
    limiter: anyio.CapacityLimiter,
    diff_text: str,
    results: list[AgentResult | FailedAgent],
    enrichment: _EnrichmentBlock | None = None,
) -> None:
    start = time.monotonic()
    model_id = ""
    try:
        # pr-summarizer composes its own prompt + user message (manifest +
        # commit log + diff) via ai_pr_review.agents.summarizer.*. The generic
        # dispatch path here only passes the raw diff as user_message, which
        # would silently degrade summarizer output. Callers dispatching
        # pr-summarizer must use the summarizer module directly; until a
        # per-agent builder hook lands on AgentSpec, refuse the mismatch.
        if spec.name == "pr-summarizer":
            raise RuntimeError(
                "pr-summarizer must not be dispatched via run_tier; "
                "use ai_pr_review.agents.summarizer.build_summarizer_* helpers "
                "to compose prompt and user message, then call llm_call directly"
            )

        base_path = context.script_dir / spec.prompt_path
        system_prompt, prompt_degraded = effective_prompt(
            spec.name,
            base_path,
            context.script_dir,
            context.enable_suggestions,
            shared_fragments=context._shared_prompt_fragments,
        )

        use_premium = spec.tier == 2 and context.mode == "full" and bool(context.premium_model)
        model_id = context.premium_model if use_premium else context.standard_model

        # Build user message. The expensive context-enrichment work (diff
        # parse + symbol lookup) ran once per tier in run_tier(); this just
        # prepends the precomputed block when the agent opted in.
        user_message, context_tokens_used = _build_user_message(
            diff_text, spec, context, enrichment=enrichment,
        )

        # Run-shared system tail: shared PR context, language profiles, and
        # feedback addendum. These are byte-identical across every agent in a
        # run, so they go into LLMRequest.system_prefix / cache_blocks where
        # Anthropic/Bedrock can mark them with cache breakpoints and read them
        # once across the whole run instead of paying for them per-agent.
        # Providers without multi-breakpoint caching concatenate them ahead of
        # system_prompt (via system_prefix), preserving identical model-visible
        # content.
        #
        # The shared PR-context block (#813: PR title/description + file
        # manifest) and language profiles are both gated on
        # context_enrichment_eligible: agents like blind-hunter explicitly ask
        # the model to reason about the diff with no project context or
        # stated intent, so injecting either would defeat their purpose and
        # waste tokens on content the model is told to ignore. Feedback
        # addenda are run-shared learning signals and reach all agents.
        #
        # Whole-profile injection (#814): every eligible agent receives the
        # full text of every detected language's profile, byte-identical
        # across agents -- retiring the per-agent routed-subset selection
        # (ProfileRouter/language_profile_sections.py, Story 7-2/#355) that
        # previously made this block differ per agent and defeat cross-agent
        # prompt-cache reuse. See #814's PR description for the measured
        # token-cost/stability tradeoff of this simplification.
        #
        # Ordering (#816): parts are listed most-stable-first --
        # shared_context_block (stable for the PR's whole lifetime, unless
        # its description is edited), then language_profile_text (stable
        # unless the set of changed-file languages changes between reruns),
        # then feedback_addendum (the LEAST stable -- it genuinely updates
        # between reruns as the feedback store accumulates new entries, see
        # ai_pr_review/feedback/{store,inject}.py). The same ordered list
        # feeds both system_prefix (joined, for providers without
        # multi-breakpoint caching) and cache_blocks (kept separate, one
        # cache_control breakpoint per entry on Anthropic/Bedrock) so a
        # change to the volatile feedback addendum does not invalidate the
        # cache for the two more-stable fragments ahead of it.
        prefix_parts: list[str] = []
        profile_tokens_used = 0
        if spec.context_enrichment_eligible and context.shared_context_block:
            prefix_parts.append(context.shared_context_block)
        if spec.context_enrichment_eligible and context.language_profile_text:
            from ai_pr_review.context.budget import estimate_tokens
            prefix_parts.append(context.language_profile_text)
            profile_tokens_used = estimate_tokens(context.language_profile_text)
        if context.feedback_addendum:
            prefix_parts.append(context.feedback_addendum)
        system_prefix = "\n\n".join(prefix_parts)
        cache_blocks = tuple(prefix_parts)

        # #316: honour AI_MAX_TOKENS_PER_AGENT when set; fall back to roster default
        base_max_tokens = (
            context.max_tokens_per_agent
            if context.max_tokens_per_agent > 0
            else spec.max_output_tokens
        )
        # #191: a per-agent AI_MAX_TOKENS_<AGENT> override takes precedence
        # over both AI_MAX_TOKENS_PER_AGENT and the roster default resolved
        # above; falls back to base_max_tokens unchanged when unset.
        max_tokens = resolve_agent_max_tokens(spec.name, base_max_tokens)
        # Log which precedence tier actually produced the effective value --
        # not just the number -- so a per-agent override that silently didn't
        # take effect (e.g. a typo'd env var name) is diagnosable from logs
        # alone, without cross-referencing config.py's precedence rules.
        if max_tokens != base_max_tokens:
            max_tokens_source = "per-agent override"
        elif context.max_tokens_per_agent > 0:
            max_tokens_source = "AI_MAX_TOKENS_PER_AGENT"
        else:
            max_tokens_source = "roster default"
        # WARNING (not INFO) specifically when an override actually fired:
        # the shipped default AI_LOG_LEVEL is WARNING (config.py), so an
        # override sitting at INFO would be invisible in the common case --
        # someone who just set AI_MAX_TOKENS_<AGENT> has no default-log-level
        # way to confirm it took effect at all, let alone that it resolved to
        # the value they expected. The routine "nothing overridden" case
        # stays at INFO -- it's not something a default-level log should
        # surface on every single run.
        _log.log(
            logging.WARNING if max_tokens_source != "roster default" else logging.INFO,
            "agent %r: effective max_output_tokens=%d (source=%s)",
            spec.name, max_tokens, max_tokens_source,
        )
        request = LLMRequest(
            model_id=model_id,
            system_prompt=system_prompt,
            user_message=user_message,
            max_tokens=max_tokens,
            temperature=context.temperature,
            system_prefix=system_prefix,
            cache_blocks=cache_blocks,
        )
        fallback_from_model: str | None = None
        async with limiter:
            try:
                response = await llm_call(request)
            except SystemExit as exc:
                # exit_code 3 == content-filter block (llm/client.py). Only a
                # premium-tier call blocked this way retries, on the standard
                # model — see #810: the standard model handled every corpus
                # diff that made the premium model refuse. A standard-model
                # call that is itself blocked, or any non-content-filter
                # failure (auth, transient exhaustion), falls straight
                # through to the outer handler instead of retrying again.
                if (
                    use_premium
                    and isinstance(exc.code, int)
                    and exc.code == 3
                    and context.standard_model
                    and context.standard_model != model_id
                ):
                    _log.warning(
                        "agent %r: premium model %r blocked by provider content "
                        "filter; retrying once on standard model %r",
                        spec.name, model_id, context.standard_model,
                    )
                    fallback_from_model = model_id
                    model_id = context.standard_model
                    request = LLMRequest(
                        model_id=model_id,
                        system_prompt=system_prompt,
                        user_message=user_message,
                        max_tokens=max_tokens,
                        temperature=context.temperature,
                        system_prefix=system_prefix,
                        cache_blocks=cache_blocks,
                    )
                    try:
                        response = await llm_call(request)
                    except BaseException as fallback_exc:
                        # The retry itself failed. Build the FailedAgent here,
                        # with the fallback context included in `reason`,
                        # instead of letting a bare exception propagate to the
                        # outer handler where a post-mortem reader couldn't
                        # tell this apart from a first-attempt failure (#810
                        # review finding F1).
                        if _is_uncatchable(fallback_exc):
                            raise
                        _log.warning(
                            "agent %r: standard-model fallback (after premium "
                            "model %r was content-filtered) also failed: %s",
                            spec.name, fallback_from_model, fallback_exc,
                        )
                        fb_exit_code = 1
                        if isinstance(fallback_exc, SystemExit) and isinstance(
                            fallback_exc.code, int
                        ):
                            fb_exit_code = fallback_exc.code
                        elapsed = int((time.monotonic() - start) * 1000)
                        results.append(FailedAgent(
                            name=spec.name,
                            reason=(
                                f"content-filter fallback from "
                                f"{fallback_from_model!r} to {model_id!r} "
                                f"also failed: {_format_exception_chain(fallback_exc)}"
                            ),
                            exit_code=fb_exit_code,
                            elapsed_ms=elapsed,
                            model=model_id,
                        ))
                        return
                else:
                    raise
        usage = TokenUsage(
            input=response.input_tokens,
            output=response.output_tokens,
            cache_creation=response.cache_creation_tokens,
            cache_read=response.cache_read_tokens,
            model=model_id,
            thinking_tokens=response.thinking_tokens,
        )
        truncated = response.stop_reason in ("max_tokens", "length", "MAX_TOKENS")
        elapsed = int((time.monotonic() - start) * 1000)
        results.append(AgentResult(
            name=spec.name,
            output=response.text,
            token_log=usage,
            truncated=truncated,
            prompt_degraded=prompt_degraded,
            context_tokens_used=context_tokens_used,
            profile_tokens_used=profile_tokens_used,
            effective_max_tokens=max_tokens,
            elapsed_ms=elapsed,
            stop_reason=response.stop_reason,
            fallback_from_model=fallback_from_model,
        ))
    except BaseException as exc:
        # Catch BaseException (not Exception) so SystemExit from llm/client.py
        # — raised on auth failure (exit 1), retry exhaustion (exit 2), or
        # content-filter block (exit 3), or a provider "prompt too long"
        # rejection (exit 4), is isolated to a single FailedAgent
        # instead of cancelling sibling tasks in the anyio task group.
        # _is_uncatchable() re-raises KeyboardInterrupt (Ctrl-C) and the
        # async backend's own cancellation exception (#810 review finding
        # F2) so structured-concurrency cancellation still propagates.
        if _is_uncatchable(exc):
            raise
        elapsed = int((time.monotonic() - start) * 1000)
        exit_code = 1
        if isinstance(exc, SystemExit) and isinstance(exc.code, int):
            exit_code = exc.code
        results.append(FailedAgent(
            name=spec.name,
            reason=_format_exception_chain(exc),
            exit_code=exit_code,
            elapsed_ms=elapsed,
            model=model_id,
        ))


async def run_tier(
    agents: list[AgentSpec],
    llm_call: LLMCall,
    context: DispatchContext,
    semaphore_size: int,
) -> tuple[list[AgentResult], list[FailedAgent]]:
    """Run a tier of agents concurrently, returning (successes, failures)."""
    try:
        diff_text = context.diff_path.read_text()
    except OSError as exc:
        raise RuntimeError(
            f"Cannot read diff file '{context.diff_path}': {exc}"
        ) from exc

    # Compute context-enrichment once per tier so the diff parse + symbol
    # lookup don't repeat per agent (#499). Skipped entirely when no agent in
    # the tier opted in, even if enrichment is enabled at the run level.
    enrichment: _EnrichmentBlock | None = None
    if any(spec.context_enrichment_eligible for spec in agents):
        enrichment = _compute_context_enrichment_block(diff_text, context)

    # Sanitize the diff once for every agent, so the cached prefix stays identical.
    # Enrichment above parses the raw diff, because it reads real file paths from it.
    diff_text = safe_code(diff_text)

    limiter = anyio.CapacityLimiter(semaphore_size)
    results: list[AgentResult | FailedAgent] = []

    async with anyio.create_task_group() as tg:
        for spec in agents:
            tg.start_soon(
                _run_single_agent, spec, llm_call, context, limiter, diff_text, results,
                enrichment,
            )

    successes: list[AgentResult] = []
    failures: list[FailedAgent] = []
    for outcome in results:
        if isinstance(outcome, AgentResult):
            successes.append(outcome)
        else:
            failures.append(outcome)

    for failure in failures:
        print(
            f"\n[ai-pr-review] WARNING: agent '{failure.name}' failed "
            f"(exit_code={failure.exit_code}, elapsed={failure.elapsed_ms}ms): "
            f"{failure.reason}",
            file=sys.stderr,
        )

    return successes, failures
