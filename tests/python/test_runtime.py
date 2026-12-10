"""Tests for the review runtime assembly boundary (ai_pr_review.review.runtime)."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ai_pr_review.config import ReviewConfig
from ai_pr_review.diff.compute import DiffResult
from ai_pr_review.findings.models import Finding
from ai_pr_review.review.runtime import (
    ReviewRuntime,
    SkipPlan,
    _merge_allowlist,
    _warn_if_context_enrichment_inert,
    build_review_runtime,
)
from ai_pr_review.vcs._blockers import PriorBlockers
from ai_pr_review.vcs.protocol import (
    FindingsResult,
    StaleResult,
    SummaryResult,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_config(**kwargs: object) -> ReviewConfig:
    defaults: dict[str, object] = {
        "base_ref": "main",
        "head_sha": "abc1234",
        "max_diff_lines": 5000,
        "review_mode": "quick",
        "vcs_provider": "github",
        "provider": "anthropic",
        "pr_number": "42",
        "confidence_threshold": 75,
        "review_target": "pr",
        "engine": "python",
        "parallel": True,
        "max_inline": 25,
        "max_tokens_per_agent": 8192,
        "enable_suggestions": True,
        "temperature": 0.3,
        "llm_prompt_caching": "auto",
        "force_full_diff": False,
        "disable_gate_architecture": False,
        "disable_gate_security": False,
        "disable_gate_edge_case": False,
        "model_standard": "claude-sonnet-4-6",
        "model_premium": "claude-opus-4-7",
        "bitbucket_email": "",
        "bitbucket_api_token": "",
        "bitbucket_workspace": "",
        "bitbucket_repo_slug": "",
        "gitlab_token": "",
        "gitlab_api_url": "https://gitlab.com",
        "gitlab_project_id": "",
        "gitlab_mr_diff_base_sha": "",
        "gitlab_bot_username": "",
    }
    defaults.update(kwargs)
    return ReviewConfig.model_validate(defaults)


def _make_diff_result(
    changed_files: list[str] | None = None,
    diff_text: str = "--- a/foo.py\n+++ b/foo.py\n@@ -1,1 +1,2 @@\n+new line\n",
    is_incremental: bool = False,
) -> DiffResult:
    return DiffResult(
        diff_text=diff_text,
        changed_files=changed_files if changed_files is not None else ["src/main.py"],
        diff_stat="1 file changed, 1 insertion(+)",
        diff_label="full (main..abc1234)",
        base="main",
        head="abc1234",
        is_incremental=is_incremental,
    )


@dataclass
class _FakeProvider:
    """Minimal VcsProvider fake that satisfies the @runtime_checkable protocol."""

    last_sha: str | None = None
    pr_description: tuple[str, str] | None = None
    post_summary_calls: list[Any] = field(default_factory=list)
    post_findings_calls: list[Any] = field(default_factory=list)

    def get_last_reviewed_sha(self) -> str | None:
        return self.last_sha

    def get_summary_body(self) -> str | None:
        return None

    def get_pr_description(self) -> tuple[str, str] | None:
        return self.pr_description

    def post_summary(self, summary_body: str, head_sha: str) -> SummaryResult:
        self.post_summary_calls.append((summary_body, head_sha))
        return SummaryResult(comment_id=1, created=True, updated=False)

    def post_findings(
        self,
        findings: Sequence[Finding],
        diff: Any,
        *,
        event: str,
        failed_agents: Sequence[str] = (),
        usage_block: str = "",
        usage_warning: str = "",
        agent_prompt: str = "",
        max_inline: int = 25,
        enable_suggestions: bool = True,
    ) -> FindingsResult:
        self.post_findings_calls.append(findings)
        return FindingsResult(review_id=1, inline_posted=0, body_findings=0, event="COMMENT")

    def resolve_stale(self) -> StaleResult:
        return StaleResult(threads_resolved=0, reviews_dismissed=0)

    def prior_blocking_findings(self) -> PriorBlockers:
        return PriorBlockers()

    def advance_sha_watermark(self, new_sha: str) -> bool:
        return False

    def post_skip_comment(self, reason: str) -> SummaryResult:
        return SummaryResult(comment_id=None, created=False, updated=False)


def _make_fake_provider(
    last_sha: str | None = None,
    pr_description: tuple[str, str] | None = None,
) -> _FakeProvider:
    provider = _FakeProvider(last_sha=last_sha, pr_description=pr_description)
    return provider


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestWarnIfContextEnrichmentInert:
    """#F10: AI_CONTEXT_ENRICHMENT defaults on but silently does nothing when
    its dependencies are absent. This is a startup-time check, independent of
    the per-agent, per-diff WARNING already in context/treesitter.py and
    context/symbols.py (which only fire when a diff actually has extractable
    refs — never on a docs-only diff or an all-missing-deps environment)."""

    def test_swallows_exception_from_dependency_check(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Silent-failure review finding (High): importlib.util.find_spec can
        raise (e.g. a broken/partial package on sys.path), and this function
        runs unconditionally in build_review_runtime before the provider is
        even constructed — an uncaught exception here would abort the whole
        review with nothing posted, worse than the inert-feature bug this
        check exists to surface. Must degrade to a warning, never propagate."""
        with (
            patch("importlib.util.find_spec", side_effect=RuntimeError("broken package")),
            caplog.at_level("WARNING"),
        ):
            _warn_if_context_enrichment_inert()  # must not raise
        assert "could not check context-enrichment dependencies" in caplog.text
        assert "RuntimeError" in caplog.text

    def test_warns_when_both_deps_missing(self, caplog: pytest.LogCaptureFixture) -> None:
        with (
            patch("importlib.util.find_spec", return_value=None),
            patch("shutil.which", return_value=None),
            caplog.at_level("WARNING"),
        ):
            _warn_if_context_enrichment_inert()
        assert "context enrichment is enabled" in caplog.text
        assert "tree-sitter-language-pack" in caplog.text
        assert "ripgrep" in caplog.text

    def test_warns_when_only_ripgrep_missing(self, caplog: pytest.LogCaptureFixture) -> None:
        with (
            patch("importlib.util.find_spec", return_value=object()),
            patch("shutil.which", return_value=None),
            caplog.at_level("WARNING"),
        ):
            _warn_if_context_enrichment_inert()
        assert "ripgrep" in caplog.text
        assert "tree-sitter-language-pack" not in caplog.text

    def test_no_warning_when_both_deps_present(self, caplog: pytest.LogCaptureFixture) -> None:
        with (
            patch("importlib.util.find_spec", return_value=object()),
            patch("shutil.which", return_value="/usr/bin/rg"),
            caplog.at_level("WARNING"),
        ):
            _warn_if_context_enrichment_inert()
        assert caplog.text == ""

    @pytest.mark.anyio
    async def test_build_review_runtime_warns_when_enrichment_inert(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        config = _make_config(enable_context_enrichment=True)
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
            patch("importlib.util.find_spec", return_value=None),
            patch("shutil.which", return_value=None),
            caplog.at_level("WARNING"),
        ):
            await build_review_runtime(config, provider_factory=lambda: provider)

        assert "context enrichment is enabled" in caplog.text

    @pytest.mark.anyio
    async def test_build_review_runtime_silent_when_enrichment_disabled(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        config = _make_config(enable_context_enrichment=False)
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
            patch("importlib.util.find_spec", return_value=None),
            patch("shutil.which", return_value=None),
            caplog.at_level("WARNING"),
        ):
            await build_review_runtime(config, provider_factory=lambda: provider)

        assert "context enrichment is enabled" not in caplog.text


class TestBuildReviewRuntimeFullPath:
    """build_review_runtime() returns a populated ReviewRuntime on the happy path."""

    @pytest.mark.anyio
    async def test_returns_review_runtime(self, tmp_path: Path) -> None:
        config = _make_config()
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, ReviewRuntime)

    @pytest.mark.anyio
    async def test_runtime_diff_carries_the_unreviewed_text_files(self, tmp_path: Path) -> None:
        """GHSA-7qgj-qpm8-2hfc: the compute result must reach `DiffContext`, or the
        approval veto in `run_review` never fires in production."""
        config = _make_config()
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"
        hidden = _make_diff_result()
        hidden.unreviewed_text_files = ["run.sh"]

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=hidden),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(runtime, ReviewRuntime)
        assert runtime.diff.unreviewed_text_files == ("run.sh",)

    @pytest.mark.anyio
    async def test_runtime_has_non_empty_agents(self, tmp_path: Path) -> None:
        config = _make_config(review_mode="full")
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(runtime, ReviewRuntime)
        assert len(runtime.agents) > 0, "expected at least one agent in full mode"

    @pytest.mark.anyio
    async def test_runtime_orch_config_has_no_sarif_paths(self, tmp_path: Path) -> None:
        """OrchestrationConfig no longer has sarif_paths — verify field is absent."""
        config = _make_config()
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(runtime, ReviewRuntime)
        assert not hasattr(runtime.orch_config, "sarif_paths")

    @pytest.mark.anyio
    async def test_runtime_carries_resolved_config(self, tmp_path: Path) -> None:
        """runtime.config is the post-resolve_models() copy — models should be set."""
        config = _make_config(model_standard="claude-sonnet-4-6", model_premium="claude-opus-4-7")
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(runtime, ReviewRuntime)
        assert runtime.config.model_standard == "claude-sonnet-4-6"
        assert runtime.config.model_premium == "claude-opus-4-7"

    @pytest.mark.anyio
    async def test_shared_context_block_built_from_pr_description(
        self, tmp_path: Path
    ) -> None:
        """#813: when the provider returns a PR title/body, build_review_runtime
        folds it (with the manifest) into dispatch_context.shared_context_block.
        """
        config = _make_config()
        provider = _make_fake_provider(
            pr_description=("Add widget", "This closes #1.")
        )
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(runtime, ReviewRuntime)
        block = runtime.dispatch_context.shared_context_block
        assert "Add widget" in block
        assert "This closes #1." in block

    @pytest.mark.anyio
    async def test_shared_context_block_empty_when_no_pr_description(
        self, tmp_path: Path
    ) -> None:
        """When get_pr_description() returns None (fetch failure, or a
        provider that doesn't support it), the block degrades to "" rather
        than aborting the run.
        """
        config = _make_config()
        provider = _make_fake_provider(pr_description=None)
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(runtime, ReviewRuntime)
        assert runtime.dispatch_context.shared_context_block == ""

    @pytest.mark.anyio
    async def test_shared_context_block_empty_when_pr_description_malformed(
        self, tmp_path: Path
    ) -> None:
        """A provider that violates the get_pr_description() contract (e.g.
        an unconfigured Mock(spec=VcsProvider), whose unstubbed method
        returns another Mock rather than None or a (str, str) tuple) must
        degrade to no context block, not raise out of build_review_runtime.
        """
        config = _make_config()
        provider = _make_fake_provider()
        provider.pr_description = ("only one element",)  # type: ignore[assignment]
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(runtime, ReviewRuntime)
        assert runtime.dispatch_context.shared_context_block == ""

    @pytest.mark.anyio
    async def test_provider_factory_called_exactly_once(self, tmp_path: Path) -> None:
        config = _make_config()
        provider = _make_fake_provider()
        call_count = 0

        def _factory() -> _FakeProvider:
            nonlocal call_count
            call_count += 1
            return provider

        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            await build_review_runtime(config, provider_factory=_factory)

        assert call_count == 1

    @pytest.mark.anyio
    async def test_merge_filter_fallback_note_suppressed_on_incremental_run(
        self, tmp_path: Path
    ) -> None:
        """Regression: a non-empty summary_prefix on an incremental run made
        cli.py's summary_text non-empty even though pr-summarizer never ran
        that cycle, which defeated orchestrate.py's "empty summary_text means
        incremental, skip post_summary" no-op check -- post_summary would
        then PUT this one-line note as the ENTIRE summary comment,
        overwriting the real accumulated walkthrough. The note must be
        suppressed on incremental runs; the underlying condition (merge-commit
        filtering fell back) is still real, but has nowhere safe to surface
        mid-cycle without corrupting the summary comment."""
        config = _make_config()
        provider = _make_fake_provider()
        diff = _make_diff_result(is_incremental=True)
        diff.fallback_reason = "cherry-pick commit failed during merge-commit filtering"
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=diff),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert runtime.is_incremental is True
        assert runtime.summary_prefix == "", (
            f"merge-filter-fallback note must not appear on an incremental "
            f"run; got: {runtime.summary_prefix!r}"
        )

    @pytest.mark.anyio
    async def test_merge_filter_fallback_note_present_on_full_run(
        self, tmp_path: Path
    ) -> None:
        """Sanity check for the same gate in the other direction: a full
        (non-incremental) run with a fallback reason must still surface the
        note -- the fix must not suppress it unconditionally."""
        config = _make_config()
        provider = _make_fake_provider()
        diff = _make_diff_result(is_incremental=False)
        diff.fallback_reason = "cherry-pick commit failed during merge-commit filtering"
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=diff),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert runtime.is_incremental is False
        assert "cherry-pick commit failed during merge-commit filtering" in runtime.summary_prefix


class TestBuildReviewRuntimeSkip:
    """build_review_runtime() returns SkipPlan when compute says skip."""

    @pytest.mark.anyio
    async def test_returns_skip_plan_on_no_changed_files(self) -> None:
        config = _make_config()
        provider = _make_fake_provider()

        with patch(
            "ai_pr_review.diff.compute.compute_diff",
            return_value=_make_diff_result(changed_files=[]),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, SkipPlan)
        assert result.reason == "no changed files"

    @pytest.mark.anyio
    async def test_skip_plan_carries_provider(self) -> None:
        config = _make_config()
        provider = _make_fake_provider()

        with patch(
            "ai_pr_review.diff.compute.compute_diff",
            return_value=_make_diff_result(changed_files=[]),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, SkipPlan)
        assert result.provider is provider

    @pytest.mark.anyio
    async def test_returns_skip_plan_on_diff_too_large(self) -> None:
        config = _make_config(max_diff_lines=3)
        provider = _make_fake_provider()
        big_diff = "\n".join([f"+line {i}" for i in range(10)])

        with patch(
            "ai_pr_review.diff.compute.compute_diff",
            return_value=_make_diff_result(diff_text=big_diff),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, SkipPlan)
        assert "too large" in result.reason


class TestBuildReviewRuntimeCostCeiling:
    """#24: pre-flight cost estimate + ceiling, checked inside
    build_review_runtime after the agent roster is finalized."""

    @pytest.mark.anyio
    async def test_ceiling_not_configured_returns_runtime_and_logs_estimate(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        config = _make_config()  # max_cost_usd defaults to 0 (disabled)
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
            caplog.at_level(logging.INFO, logger="ai_pr_review.review.cost_ceiling"),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, ReviewRuntime)
        assert "COST_ESTIMATE" in caplog.text
        assert "ceiling=none" in caplog.text

    @pytest.mark.anyio
    async def test_ceiling_exceeded_returns_cost_ceiling_skip_plan(
        self, tmp_path: Path,
    ) -> None:
        # A vanishingly small ceiling that any non-zero estimate exceeds,
        # against the real config/model-pricing.json rates for
        # claude-sonnet-4-6 (matches _make_config's model_standard).
        config = _make_config(max_cost_usd=0.000001)
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, SkipPlan)
        assert result.is_cost_ceiling_skip is True
        assert "exceeds" in result.reason
        assert "AI_MAX_COST_USD" in result.reason
        assert result.provider is provider

    @pytest.mark.anyio
    async def test_context_window_exceeded_returns_context_window_skip_plan(
        self, tmp_path: Path,
    ) -> None:
        # #1056: claude-sonnet-5-5 has a 1M token window in the bundled
        # pricing file. A margin this small puts the limit at one token, so
        # any estimate exceeds it. No cost ceiling is set.
        config = _make_config(model_standard="claude-sonnet-5-5", context_window_margin=0.000001)
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, SkipPlan)
        assert result.is_context_window_skip is True
        assert result.is_cost_ceiling_skip is False
        assert "context window" in result.reason
        assert "AI_EXCLUDE_PATTERNS" in result.reason
        assert result.provider is provider

    @pytest.mark.anyio
    async def test_context_window_margin_zero_does_not_skip(self, tmp_path: Path) -> None:
        config = _make_config(model_standard="claude-sonnet-5-5", context_window_margin=0.0)
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, ReviewRuntime)

    @pytest.mark.anyio
    async def test_model_without_context_window_is_not_skipped(self, tmp_path: Path) -> None:
        # claude-sonnet-4-6 has no context_window in the bundled pricing file.
        config = _make_config(context_window_margin=0.000001)
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, ReviewRuntime)

    @pytest.mark.anyio
    async def test_ceiling_not_exceeded_returns_runtime(self, tmp_path: Path) -> None:
        config = _make_config(max_cost_usd=1000.00)
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, ReviewRuntime)

    @pytest.mark.anyio
    async def test_unrecognised_model_is_fail_soft_not_a_crash(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        config = _make_config(
            model_standard="totally-unrecognised-model-xyz",
            model_premium="totally-unrecognised-model-xyz",
            max_cost_usd=0.01,
        )
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
            caplog.at_level(logging.WARNING, logger="ai_pr_review.review.cost_ceiling"),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        # An unrecognised model contributes 0 estimated cost (fail-soft) --
        # with no known-cost agents, the ceiling is never exceeded and the
        # review proceeds normally rather than crashing or wrongly skipping.
        assert isinstance(result, ReviewRuntime)
        assert "no pricing entry" in caplog.text

    @pytest.mark.anyio
    async def test_ceiling_exceeded_still_runs_analyzers_first(
        self, tmp_path: Path,
    ) -> None:
        """#848 follow-up: analyzers make no billed call and have no bearing
        on the cost estimate, so a cost-ceiling skip must not skip them --
        they should run regardless of the ceiling outcome. Asserts
        run_analyzers is actually invoked before the SkipPlan is returned,
        not merely that a skip happens (which the pre-#848 ordering already
        satisfied without ever running analyzers)."""
        config = _make_config(max_cost_usd=0.000001)
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
            patch(
                "ai_pr_review.analyzers.bridge.run_analyzers", return_value=[],
            ) as mock_run_analyzers,
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, SkipPlan)
        assert result.is_cost_ceiling_skip is True
        mock_run_analyzers.assert_awaited_once()

    @pytest.mark.anyio
    async def test_ceiling_exceeded_skip_plan_carries_findings_and_diff(
        self, tmp_path: Path,
    ) -> None:
        """#896: the SkipPlan returned on a cost-ceiling skip must carry the
        analyzer findings computed just above (#848 already made them run
        regardless of the ceiling outcome; this is the follow-up that lets
        orchestrate.py actually post them instead of discarding them), plus
        enough of the run's state (diff, suppression rules, diff-scope mode,
        incremental flag) for the skip branch to suppress/scope them the same
        way a normal run does."""
        config = _make_config(max_cost_usd=0.000001, analyzer_diff_scope="drop")
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"
        diff_result = _make_diff_result()
        finding = Finding(
            severity="Low", confidence=80, finding="some analyzer finding", source="phpcs",
        )

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=diff_result),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
            patch(
                "ai_pr_review.analyzers.bridge.run_analyzers", return_value=[finding],
            ),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, SkipPlan)
        assert result.is_cost_ceiling_skip is True
        assert result.extra_findings == (finding,)
        assert result.diff_text == diff_result.diff_text
        assert result.analyzer_diff_scope == "drop"
        assert isinstance(result.suppression_rules, tuple)

    @pytest.mark.anyio
    async def test_ceiling_skip_plan_carries_the_unreviewed_text_files(
        self, tmp_path: Path,
    ) -> None:
        """GHSA-7qgj: a cost-ceiling skip must not drop the files the diff hides."""
        config = _make_config(max_cost_usd=0.000001)
        provider = _make_fake_provider()
        diff_result = _make_diff_result()
        diff_result.unreviewed_text_files = ["run.sh"]

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=diff_result),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict(
                "os.environ",
                {"AI_PR_REVIEW_DIFF_FILE": str(tmp_path / "diff.txt")},
                clear=False,
            ),
            patch("ai_pr_review.analyzers.bridge.run_analyzers", return_value=[]),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, SkipPlan)
        assert result.is_cost_ceiling_skip is True
        assert result.unreviewed_text_files == ("run.sh",)

    @pytest.mark.anyio
    async def test_compute_phase_skip_plan_has_no_findings_or_diff(
        self, tmp_path: Path,
    ) -> None:
        """The no-changes/diff-too-large compute-phase skip (a different,
        older SkipPlan construction site than the cost-ceiling one above)
        must keep its pre-#896 empty defaults -- it fires before analyzers
        or suppression rules exist to carry, and before there is a real
        diff to post findings against."""
        config = _make_config()
        provider = _make_fake_provider()

        with patch(
            "ai_pr_review.diff.compute.compute_diff",
            return_value=_make_diff_result(changed_files=[]),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, SkipPlan)
        assert result.is_cost_ceiling_skip is False
        assert result.extra_findings == ()
        assert result.diff_text == ""
        assert result.suppression_rules == ()

    @pytest.mark.anyio
    async def test_estimate_tracks_preflight_agent_max_tokens_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#848 item 2: the estimate must move when AI_MAX_TOKENS_PR_SUMMARIZER
        changes -- proving it now calls preflight_agent_max_tokens rather
        than the old hardcoded output_tokens=4096, which would have made
        this override invisible to the estimate."""
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        async def _build(override: str | None) -> int:
            monkeypatch.delenv("AI_MAX_TOKENS_PR_SUMMARIZER", raising=False)
            if override is not None:
                monkeypatch.setenv("AI_MAX_TOKENS_PR_SUMMARIZER", override)
            config = _make_config(max_cost_usd=1000.00)
            with (
                patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
                patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
                patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
            ):
                result = await build_review_runtime(config, provider_factory=lambda: provider)
            assert isinstance(result, ReviewRuntime)
            assert result.pre_flight_cost_estimate_units is not None
            return result.pre_flight_cost_estimate_units

        baseline = await _build(None)
        overridden = await _build("500")
        assert overridden != baseline

    @pytest.mark.anyio
    async def test_ceiling_not_exceeded_stores_pre_flight_estimate(
        self, tmp_path: Path,
    ) -> None:
        """#848: the pre-flight cost estimate's total is carried onto
        ReviewRuntime so cli.py can log an estimate-vs-actual reconciliation
        once the run's real spend is known."""
        config = _make_config(max_cost_usd=1000.00)
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, ReviewRuntime)
        assert result.pre_flight_cost_estimate_units is not None
        assert result.pre_flight_cost_estimate_units >= 0

    @pytest.mark.anyio
    async def test_estimation_failure_leaves_pre_flight_estimate_none(
        self, tmp_path: Path,
    ) -> None:
        """The fail-soft exception path (estimate computation itself raised)
        must not leave a stale or fabricated estimate on the runtime."""
        config = _make_config()  # max_cost_usd defaults to 0 (disabled)
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
            patch(
                "ai_pr_review.review.cost_ceiling.estimate_review_cost",
                side_effect=RuntimeError("boom"),
            ),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(result, ReviewRuntime)
        assert result.pre_flight_cost_estimate_units is None


class TestSarifRoutedViaExtraFindings:
    """SARIF findings from config.sarif_paths flow through orch_config.extra_findings."""

    @pytest.mark.anyio
    async def test_sarif_paths_loaded_into_extra_findings(self, tmp_path: Path) -> None:
        sarif_finding = Finding(
            finding="test-rule-id",
            path="src/main.py",
            line=5,
            severity="high",
            title="Test SARIF finding",
            body="details",
            source="semgrep",
            confidence=90,
        )
        config = _make_config(sarif_paths=(str(tmp_path / "results.sarif"),))
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch(
                "ai_pr_review.analyzers.sarif.load_sarif_files",
                return_value=([sarif_finding], 0.1),
            ),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(runtime, ReviewRuntime)
        assert sarif_finding in runtime.orch_config.extra_findings

    @pytest.mark.anyio
    async def test_sarif_elapsed_s_propagated_to_runtime(self, tmp_path: Path) -> None:
        """sarif_elapsed_s from load_sarif_files is stored on ReviewRuntime, not discarded."""
        config = _make_config(sarif_paths=(str(tmp_path / "results.sarif"),))
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch(
                "ai_pr_review.analyzers.sarif.load_sarif_files",
                return_value=([], 1.23),
            ),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(runtime, ReviewRuntime)
        assert runtime.sarif_elapsed_s == 1.23

    @pytest.mark.anyio
    async def test_sarif_elapsed_s_is_none_when_no_sarif_paths(self, tmp_path: Path) -> None:
        """sarif_elapsed_s is None when no SARIF paths are configured."""
        config = _make_config()
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(runtime, ReviewRuntime)
        assert runtime.sarif_elapsed_s is None


class TestExplicitConfigIgnoresProviderDefaults:
    """Explicit model fields are not overridden by provider defaults (#319 regression guard)."""

    @pytest.mark.anyio
    async def test_explicit_models_preserved(self, tmp_path: Path) -> None:
        config = _make_config(
            provider="openai",
            model_standard="gpt-custom-standard",
            model_premium="gpt-custom-premium",
        )
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert isinstance(runtime, ReviewRuntime)
        assert runtime.config.model_standard == "gpt-custom-standard"
        assert runtime.config.model_premium == "gpt-custom-premium"
        assert runtime.dispatch_context.standard_model == "gpt-custom-standard"
        assert runtime.dispatch_context.premium_model == "gpt-custom-premium"


class TestPolicyResolution:
    """review_mode/agents/analyzers left unset ('' / ()) defer to a matched
    .github/ai-pr-review/policy.yml route; an explicit config value always
    wins over policy. See ai_pr_review.policy.
    """

    @pytest.mark.anyio
    async def test_no_policy_file_and_unset_mode_falls_back_to_quick(
        self, tmp_path: Path
    ) -> None:
        """No policy.yml present (load_policy_file returns None) — unset
        review_mode resolves to today's hardcoded 'quick' default, so
        repos that don't opt in see zero behavior change.
        """
        config = _make_config(review_mode="")
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.policy.load_policy_file", return_value=None),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert runtime.config.review_mode == "quick"

    @pytest.mark.anyio
    async def test_load_policy_file_called_with_configured_source(
        self, tmp_path: Path,
    ) -> None:
        """#869: build_review_runtime must forward config.policy_source to
        load_policy_file, not silently ignore it and always use the
        base-ref default."""
        config = _make_config(review_mode="", policy_source="workspace")
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch(
                "ai_pr_review.policy.load_policy_file", return_value=None
            ) as mock_load_policy,
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            await build_review_runtime(config, provider_factory=lambda: provider)

        mock_load_policy.assert_called_once()
        assert mock_load_policy.call_args.kwargs["source"] == "workspace"

    @pytest.mark.anyio
    async def test_load_policy_file_defaults_to_base_ref_source(
        self, tmp_path: Path,
    ) -> None:
        config = _make_config(review_mode="")  # policy_source defaults to "base-ref"
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch(
                "ai_pr_review.policy.load_policy_file", return_value=None
            ) as mock_load_policy,
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            await build_review_runtime(config, provider_factory=lambda: provider)

        assert mock_load_policy.call_args.kwargs["source"] == "base-ref"

    @pytest.mark.anyio
    async def test_unset_mode_defers_to_matched_policy(self, tmp_path: Path) -> None:
        from ai_pr_review.policy import PolicyFile, ResolvedPolicy

        config = _make_config(review_mode="")
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"
        fake_policy_file = PolicyFile(version=1, policies={}, routes=(), default="deep")

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.policy.load_policy_file", return_value=fake_policy_file),
            patch("ai_pr_review.policy.resolve_route", return_value="deep"),
            patch(
                "ai_pr_review.policy.resolve_policy",
                return_value=ResolvedPolicy(name="deep", review_mode="full"),
            ),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert runtime.config.review_mode == "full"
        assert len(runtime.agents) > 0, "full mode should include tier-2 agents"

    @pytest.mark.anyio
    async def test_explicit_mode_wins_over_policy(self, tmp_path: Path) -> None:
        """An explicit review_mode always overrides a matched policy — the
        precedence order the epic's design depends on.
        """
        from ai_pr_review.policy import PolicyFile, ResolvedPolicy

        config = _make_config(review_mode="quick")  # explicit, not deferred
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"
        fake_policy_file = PolicyFile(version=1, policies={}, routes=(), default="deep")

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.policy.load_policy_file", return_value=fake_policy_file),
            patch("ai_pr_review.policy.resolve_route", return_value="deep"),
            patch(
                "ai_pr_review.policy.resolve_policy",
                return_value=ResolvedPolicy(name="deep", review_mode="full"),
            ),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert runtime.config.review_mode == "quick"

    @pytest.mark.anyio
    async def test_unset_agents_defer_to_policy(self, tmp_path: Path) -> None:
        from ai_pr_review.policy import PolicyFile, ResolvedPolicy

        config = _make_config(review_mode="full")  # explicit mode; agents left unset
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"
        fake_policy_file = PolicyFile(version=1, policies={}, routes=(), default="lean")

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.policy.load_policy_file", return_value=fake_policy_file),
            patch("ai_pr_review.policy.resolve_route", return_value="lean"),
            patch(
                "ai_pr_review.policy.resolve_policy",
                return_value=ResolvedPolicy(
                    name="lean", review_mode="full", agents=("code-reviewer",)
                ),
            ),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert runtime.config.agents == ("code-reviewer",)
        assert {a.name for a in runtime.agents} <= {"code-reviewer"}

    @pytest.mark.anyio
    async def test_explicit_agents_win_over_policy(self, tmp_path: Path) -> None:
        from ai_pr_review.policy import PolicyFile, ResolvedPolicy

        config = _make_config(review_mode="full", agents=("security-reviewer",))
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"
        fake_policy_file = PolicyFile(version=1, policies={}, routes=(), default="lean")

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.policy.load_policy_file", return_value=fake_policy_file),
            patch("ai_pr_review.policy.resolve_route", return_value="lean"),
            patch(
                "ai_pr_review.policy.resolve_policy",
                return_value=ResolvedPolicy(
                    name="lean", review_mode="full", agents=("code-reviewer",)
                ),
            ),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert runtime.config.agents == ("security-reviewer",)

    @pytest.mark.anyio
    async def test_policy_agents_empty_and_restricted_excludes_every_agent(
        self, tmp_path: Path
    ) -> None:
        """Regression test for issue #674: a policy declaring `agents: []`
        (agents_restricted=True, agents=()) must actually suppress every
        agent, not silently permit the full default roster — an empty
        allow tuple means "no restriction" everywhere else in the config
        surface, so the merge must translate this specific case into an
        explicit deny-all rather than passing the empty tuple through.
        """
        from ai_pr_review.policy import PolicyFile, ResolvedPolicy

        config = _make_config(review_mode="full")  # agents left unset
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"
        fake_policy_file = PolicyFile(version=1, policies={}, routes=(), default="content")

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.policy.load_policy_file", return_value=fake_policy_file),
            patch(
                "ai_pr_review.policy.resolve_policy",
                return_value=ResolvedPolicy(
                    name="content",
                    review_mode="quick",
                    agents=(),
                    analyzers=(),
                    agents_restricted=True,
                    analyzers_restricted=True,
                ),
            ),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert runtime.agents == ()
        assert runtime.config.analyzers == ()
        from ai_pr_review.analyzers.bridge import ANALYZER_NAMES

        assert set(runtime.config.exclude_analyzers) == ANALYZER_NAMES

    @pytest.mark.anyio
    async def test_policy_agents_empty_still_permits_preflight_agents(
        self, tmp_path: Path
    ) -> None:
        """Regression test for issue #683: a policy's agents: [] must not
        silently suppress pr-summarizer/issue-linker (separately-dispatched
        preflight agents that describe the PR, not review its code) — only
        an explicit exclude-agents naming one of them should do that. cli.py
        gates both via agent_allowed(name, rc.agents, rc.exclude_agents), so
        the deny-all set the merge builds for a restricted-empty policy must
        exempt them.
        """
        from ai_pr_review.agents.roster import AGENTS
        from ai_pr_review.policy import PolicyFile, ResolvedPolicy

        config = _make_config(review_mode="full")
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"
        fake_policy_file = PolicyFile(version=1, policies={}, routes=(), default="content")

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.policy.load_policy_file", return_value=fake_policy_file),
            patch(
                "ai_pr_review.policy.resolve_policy",
                return_value=ResolvedPolicy(
                    name="content", review_mode="quick", agents=(), agents_restricted=True
                ),
            ),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        separately_dispatched = {a.name for a in AGENTS if a.separately_dispatched}
        assert separately_dispatched == {"pr-summarizer", "issue-linker"}
        assert not separately_dispatched & set(runtime.config.exclude_agents)
        assert "code-reviewer" in runtime.config.exclude_agents

    @pytest.mark.anyio
    async def test_policy_agents_empty_explicit_exclude_still_suppresses_pr_summarizer(
        self, tmp_path: Path
    ) -> None:
        """An explicit exclude-agents naming pr-summarizer must still work
        even while a policy's agents: [] is active (issue #683's fix must
        not make pr-summarizer unconditionally immune — only immune to the
        policy-driven deny-all, not to an explicit exclusion)."""
        from ai_pr_review.policy import PolicyFile, ResolvedPolicy

        config = _make_config(review_mode="full", exclude_agents=("pr-summarizer",))
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"
        fake_policy_file = PolicyFile(version=1, policies={}, routes=(), default="content")

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.policy.load_policy_file", return_value=fake_policy_file),
            patch(
                "ai_pr_review.policy.resolve_policy",
                return_value=ResolvedPolicy(
                    name="content", review_mode="quick", agents=(), agents_restricted=True
                ),
            ),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert "pr-summarizer" in runtime.config.exclude_agents

    @pytest.mark.anyio
    async def test_policy_exclude_lists_reach_config(self, tmp_path: Path) -> None:
        """A policy's exclude-agents / exclude-analyzers must end up in the
        runtime config's deny lists. Before this fix resolve_policy()
        computed both fields and the merge never read them, so a repo's
        `exclude-analyzers: [phpstan]` silently ran phpstan anyway; only
        the AI_EXCLUDE_* env vars were honored.
        """
        from ai_pr_review.policy import PolicyFile, ResolvedPolicy

        config = _make_config(review_mode="full")
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"
        fake_policy_file = PolicyFile(version=1, policies={}, routes=(), default="standard")

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.policy.load_policy_file", return_value=fake_policy_file),
            patch(
                "ai_pr_review.policy.resolve_policy",
                return_value=ResolvedPolicy(
                    name="standard",
                    review_mode="quick",
                    exclude_agents=("blind-hunter",),
                    exclude_analyzers=("phpcs", "phpstan"),
                ),
            ),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert "blind-hunter" in runtime.config.exclude_agents
        assert "blind-hunter" not in {a.name for a in runtime.agents}
        assert set(runtime.config.exclude_analyzers) == {"phpcs", "phpstan"}

    @pytest.mark.anyio
    async def test_policy_agents_empty_but_not_restricted_means_no_change(
        self, tmp_path: Path
    ) -> None:
        """An empty ResolvedPolicy.agents with agents_restricted=False (the
        built-in quick/full bases, or a policy that never touched the
        field) must still mean "no restriction" — the fix must not treat
        every empty tuple as a deny-all, only ones a policy explicitly set.
        """
        from ai_pr_review.policy import PolicyFile, ResolvedPolicy

        config = _make_config(review_mode="full")
        provider = _make_fake_provider()
        diff_file = tmp_path / "diff.txt"
        fake_policy_file = PolicyFile(version=1, policies={}, routes=(), default="feature")

        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.policy.load_policy_file", return_value=fake_policy_file),
            patch(
                "ai_pr_review.policy.resolve_policy",
                return_value=ResolvedPolicy(name="feature", review_mode="quick"),
            ),
            patch.dict("os.environ", {"AI_PR_REVIEW_DIFF_FILE": str(diff_file)}, clear=False),
        ):
            runtime = await build_review_runtime(config, provider_factory=lambda: provider)

        assert runtime.config.agents == ()
        assert runtime.config.exclude_agents == ()
        assert len(runtime.agents) > 0


class TestMergeAllowlist:
    """Direct unit coverage for _merge_allowlist's branch matrix — see
    issue #674 for the bug this disambiguation fixes.
    """

    NAMES = frozenset({"a", "b", "c"})

    def test_explicit_config_allow_wins_outright(self) -> None:
        assert _merge_allowlist(("a",), (), ("b",), True, self.NAMES) == (("a",), ())

    def test_nonempty_policy_allow_used_regardless_of_flag(self) -> None:
        # Mirrors a hand-built ResolvedPolicy that doesn't set the flag —
        # a non-empty allow list is unambiguous on its own.
        assert _merge_allowlist((), (), ("b",), False, self.NAMES) == (("b",), ())

    def test_empty_restricted_policy_allow_denies_everything(self) -> None:
        allow, deny = _merge_allowlist((), (), (), True, self.NAMES)
        assert allow == ()
        assert set(deny) == self.NAMES

    def test_empty_unrestricted_policy_allow_means_no_restriction(self) -> None:
        assert _merge_allowlist((), (), (), False, self.NAMES) == ((), ())

    def test_policy_deny_is_unioned_with_config_deny(self) -> None:
        # A policy.yml exclude-* list must reach the final deny list, and
        # must not replace an explicit config deny list either.
        assert _merge_allowlist((), ("a",), (), False, self.NAMES, ("b",)) == ((), ("a", "b"))

    def test_policy_deny_survives_explicit_config_allow(self) -> None:
        assert _merge_allowlist(("a",), (), (), False, self.NAMES, ("b",)) == (("a",), ("b",))

    def test_empty_restricted_policy_allow_unions_with_explicit_deny(self) -> None:
        allow, deny = _merge_allowlist((), ("x",), (), True, self.NAMES)
        assert allow == ()
        assert set(deny) == self.NAMES | {"x"}


class TestBuildReviewRuntimeUnpricedCeiling:
    """#977: a ceiling that cannot bound an unpriced model must say so."""

    async def _build(
        self, tmp_path: Path, **config_kwargs: object,
    ) -> ReviewRuntime | SkipPlan:
        config = _make_config(model_standard="not-a-priced-model", **config_kwargs)
        provider = _make_fake_provider()
        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict(
                "os.environ",
                {"AI_PR_REVIEW_DIFF_FILE": str(tmp_path / "diff.txt")},
                clear=False,
            ),
        ):
            return await build_review_runtime(config, provider_factory=lambda: provider)

    @pytest.mark.anyio
    async def test_warn_runs_and_records_the_unenforced_models(self, tmp_path: Path) -> None:
        result = await self._build(tmp_path, max_cost_usd=5.0, cost_ceiling_unpriced="warn")
        assert isinstance(result, ReviewRuntime)
        assert result.cost_ceiling_unenforced_models == ("not-a-priced-model",)
        assert result.cost_ceiling_pricing_missing is False

    @pytest.mark.anyio
    async def test_block_returns_cost_ceiling_skip_plan_naming_the_model(
        self, tmp_path: Path,
    ) -> None:
        result = await self._build(tmp_path, max_cost_usd=5.0, cost_ceiling_unpriced="block")
        assert isinstance(result, SkipPlan)
        # Same flag the exit-code logic (AI_FAIL_ON_COST_CEILING) keys on.
        assert result.is_cost_ceiling_skip is True
        assert "not-a-priced-model" in result.reason

    @pytest.mark.anyio
    @pytest.mark.parametrize("mode", ["warn", "block"])
    async def test_ceiling_unset_records_nothing_and_never_blocks(
        self, tmp_path: Path, mode: str,
    ) -> None:
        result = await self._build(tmp_path, max_cost_usd=0.0, cost_ceiling_unpriced=mode)
        assert isinstance(result, ReviewRuntime)
        assert result.cost_ceiling_unenforced_models == ()

    @pytest.mark.anyio
    async def test_empty_pricing_file_reports_but_never_blocks(self, tmp_path: Path) -> None:
        with patch("ai_pr_review.pricing.load_pricing", return_value=[]):
            result = await self._build(
                tmp_path, max_cost_usd=5.0, cost_ceiling_unpriced="block",
            )
        assert isinstance(result, ReviewRuntime)
        assert result.cost_ceiling_pricing_missing is True

    @pytest.mark.anyio
    async def test_a_failing_cost_check_with_a_ceiling_is_reported_not_silent(
        self, tmp_path: Path,
    ) -> None:
        # The cost check is fail-soft by design, but a user who set a ceiling
        # must be told it was not applied (#977), even under block mode.
        with patch(
            "ai_pr_review.review.cost_ceiling.estimate_review_cost",
            side_effect=RuntimeError("estimator bug"),
        ):
            result = await self._build(
                tmp_path, max_cost_usd=5.0, cost_ceiling_unpriced="block",
            )
        assert isinstance(result, ReviewRuntime)
        assert result.cost_ceiling_check_failed is True

    @pytest.mark.anyio
    async def test_a_failing_cost_check_without_a_ceiling_says_nothing(
        self, tmp_path: Path,
    ) -> None:
        with patch(
            "ai_pr_review.review.cost_ceiling.estimate_review_cost",
            side_effect=RuntimeError("estimator bug"),
        ):
            result = await self._build(tmp_path, max_cost_usd=0.0)
        assert isinstance(result, ReviewRuntime)
        assert result.cost_ceiling_check_failed is False

    @pytest.mark.anyio
    async def test_priced_model_records_nothing(self, tmp_path: Path) -> None:
        config = _make_config(max_cost_usd=1000.0, cost_ceiling_unpriced="block")
        provider = _make_fake_provider()
        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch.dict(
                "os.environ",
                {"AI_PR_REVIEW_DIFF_FILE": str(tmp_path / "diff.txt")},
                clear=False,
            ),
        ):
            result = await build_review_runtime(config, provider_factory=lambda: provider)
        assert isinstance(result, ReviewRuntime)
        assert result.cost_ceiling_unenforced_models == ()
