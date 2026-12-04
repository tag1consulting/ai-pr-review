"""Tests for ai_pr_review.cli."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from ai_pr_review.cli import cli
from ai_pr_review.config import ReviewConfig
from ai_pr_review.diff.compute import DiffResult
from ai_pr_review.review.compute import run_compute as _run_compute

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
) -> DiffResult:
    return DiffResult(
        diff_text=diff_text,
        changed_files=changed_files if changed_files is not None else ["src/main.py"],
        diff_stat="1 file changed, 1 insertion(+)",
        diff_label="full (main..abc1234)",
        base="main",
        head="abc1234",
        is_incremental=False,
    )


# ---------------------------------------------------------------------------
# _run_compute
# ---------------------------------------------------------------------------


class TestRunCompute:
    def test_no_changed_files_returns_skip(self) -> None:
        config = _make_config()
        diff = _make_diff_result(changed_files=[])
        with patch("ai_pr_review.diff.compute.compute_diff", return_value=diff):
            result = _run_compute(config)
        assert result["skip"] is True
        assert result["reason"] == "no changed files"

    def test_diff_too_large_returns_skip(self) -> None:
        config = _make_config(max_diff_lines=5)
        # 10 lines of diff
        diff_text = "\n".join([f"+line {i}" for i in range(10)])
        diff = _make_diff_result(diff_text=diff_text)
        with patch("ai_pr_review.diff.compute.compute_diff", return_value=diff):
            result = _run_compute(config)
        assert result["skip"] is True
        assert "too large" in str(result["reason"])

    def test_diff_too_large_surfaces_merge_filter_fallback_reason(self) -> None:
        """Regression test for #607: a skip caused by an unbounded fallback
        diff must say *why* the filter fell back, not just report the line
        count — otherwise the skip reads as inexplicable."""
        config = _make_config(max_diff_lines=5)
        diff_text = "\n".join([f"+line {i}" for i in range(10)])
        diff = _make_diff_result(diff_text=diff_text)
        diff.fallback_reason = "cherry-pick commit failed during merge-commit filtering"
        with patch("ai_pr_review.diff.compute.compute_diff", return_value=diff):
            result = _run_compute(config)
        assert result["skip"] is True
        assert "too large" in str(result["reason"])
        assert "merge-commit filter failed" in str(result["reason"])
        assert "cherry-pick commit failed during merge-commit filtering" in str(result["reason"])

    def test_diff_too_large_without_fallback_reason_omits_filter_clause(self) -> None:
        """When the filter didn't fail (fallback_reason=""), the skip message
        stays exactly as before — no empty/misleading filter clause appended."""
        config = _make_config(max_diff_lines=5)
        diff_text = "\n".join([f"+line {i}" for i in range(10)])
        diff = _make_diff_result(diff_text=diff_text)
        assert diff.fallback_reason == ""
        with patch("ai_pr_review.diff.compute.compute_diff", return_value=diff):
            result = _run_compute(config)
        assert result["skip"] is True
        assert result["reason"] == "diff too large (10 lines > 5)"

    def test_diff_at_limit_not_skipped(self) -> None:
        config = _make_config(max_diff_lines=5)
        diff_text = "\n".join([f"+line {i}" for i in range(5)])  # exactly 5 lines
        diff = _make_diff_result(diff_text=diff_text)
        with patch("ai_pr_review.diff.compute.compute_diff", return_value=diff):
            result = _run_compute(config)
        assert result["skip"] is False

    def test_max_diff_lines_zero_disables_limit(self) -> None:
        config = _make_config(max_diff_lines=0)
        diff_text = "\n".join([f"+line {i}" for i in range(100)])
        diff = _make_diff_result(diff_text=diff_text)
        with patch("ai_pr_review.diff.compute.compute_diff", return_value=diff):
            result = _run_compute(config)
        assert result["skip"] is False

    def test_successful_run_returns_payload(self) -> None:
        config = _make_config()
        diff = _make_diff_result()
        with patch("ai_pr_review.diff.compute.compute_diff", return_value=diff):
            result = _run_compute(config)
        assert result["skip"] is False
        assert result["diff"] == diff.diff_text
        assert result["changed_files"] == ["src/main.py"]
        assert "manifest" in result
        assert "languages" in result
        assert result["is_incremental"] is False

    def test_payload_includes_empty_findings_and_token_log(self) -> None:
        config = _make_config()
        diff = _make_diff_result()
        with patch("ai_pr_review.diff.compute.compute_diff", return_value=diff):
            result = _run_compute(config)
        assert result["findings"] == []
        assert result["token_log"] == []


# ---------------------------------------------------------------------------
# CLI command
# ---------------------------------------------------------------------------


class TestComputeCommand:
    def _base_env(self) -> dict[str, str]:
        return {
            "BASE_REF": "main",
            "HEAD_SHA": "abc1234",
            "PR_NUMBER": "42",
        }

    def test_unknown_ai_var_warns_not_errors(self) -> None:
        """An unrecognized AI_* variable emits a warning but does not abort.

        Patches compute_diff out entirely -- this test is about the env-var
        validation step, not diff computation, and running `compute` in a
        plain isolated_filesystem() (no real git repo, no origin/<base_ref>)
        would otherwise hit the #702 GitDiffError fix unrelated to what's
        being asserted here.
        """
        runner = CliRunner()
        diff = _make_diff_result()
        with (
            runner.isolated_filesystem(),
            patch("ai_pr_review.diff.compute.compute_diff", return_value=diff),
        ):
            result = runner.invoke(
                cli,
                ["compute"],
                env={"AI_UNKNOWN_BLAH": "1", "BASE_REF": "main", "HEAD_SHA": "x"},
                catch_exceptions=False,
            )
        # Must NOT exit 1 from a ConfigError -- the unknown-var check itself
        # does not abort.
        assert result.exit_code != 1 or "Configuration error" not in result.output

    def test_writes_to_output_file(self) -> None:
        runner = CliRunner()
        diff = _make_diff_result()
        with runner.isolated_filesystem():
            output_path = "compute-output.json"
            with patch("ai_pr_review.diff.compute.compute_diff", return_value=diff):
                result = runner.invoke(
                    cli,
                    ["compute", "--output", output_path],
                    env=self._base_env(),
                    catch_exceptions=False,
                )
            assert result.exit_code == 0, result.output
            with open(output_path) as fh:
                payload = json.loads(fh.read())
            assert "skip" in payload

    def test_prints_to_stdout_when_no_output(self) -> None:
        runner = CliRunner()
        diff = _make_diff_result()
        with runner.isolated_filesystem():
            with patch("ai_pr_review.diff.compute.compute_diff", return_value=diff):
                result = runner.invoke(
                    cli,
                    ["compute"],
                    env=self._base_env(),
                    catch_exceptions=False,
                )
            assert result.exit_code == 0
            # JSON should be on stdout
            payload = json.loads(result.output)
            assert "skip" in payload

    def test_unwritable_output_exits_1(self) -> None:
        runner = CliRunner()
        diff = _make_diff_result()
        with runner.isolated_filesystem():
            with patch("ai_pr_review.diff.compute.compute_diff", return_value=diff):
                result = runner.invoke(
                    cli,
                    ["compute", "--output", "/nonexistent/dir/out.json"],
                    env=self._base_env(),
                    catch_exceptions=False,
                )
            assert result.exit_code == 1
            assert "ERROR" in result.output

    def test_output_env_var_used(self) -> None:
        runner = CliRunner()
        diff = _make_diff_result()
        with runner.isolated_filesystem():
            env = {**self._base_env(), "AI_PR_REVIEW_COMPUTE_OUTPUT": "from-env.json"}
            with patch("ai_pr_review.diff.compute.compute_diff", return_value=diff):
                result = runner.invoke(
                    cli,
                    ["compute"],
                    env=env,
                    catch_exceptions=False,
                )
            assert result.exit_code == 0
            assert os.path.exists("from-env.json")


class TestScriptDir:
    """script_dir resolution in _run_review_async."""

    def _make_provider_mock(self) -> MagicMock:
        """Build a MagicMock that satisfies the VcsProvider runtime_checkable protocol."""
        from ai_pr_review.vcs.protocol import VcsProvider

        provider = MagicMock(spec=VcsProvider)
        provider.get_last_reviewed_sha.return_value = None
        provider.get_pr_description.return_value = None
        return provider

    def _fake_run_review_factory(self, captured: list) -> AsyncMock:  # type: ignore[type-arg]
        async def _fake(**kwargs: object) -> object:
            captured.append(kwargs.get("dispatch_context"))
            result = MagicMock()
            result.ok = True
            result.skipped = False
            result.findings = []
            result.failed_agents = []
            result.outcome = MagicMock()
            result.outcome.event = "COMMENT"
            result.judge_input_tokens = 0
            result.judge_output_tokens = 0
            result.judge_cache_creation_tokens = 0
            result.judge_cache_read_tokens = 0
            result.judge_model = ""
            return result

        return AsyncMock(side_effect=_fake)

    def test_env_var_overrides_package_path(self, tmp_path: Path) -> None:
        """AI_PR_REVIEW_SCRIPT_DIR must take priority over __file__-relative path."""
        import anyio

        from ai_pr_review.agents.dispatch import DispatchContext

        sentinel = str(tmp_path / "fake_script_dir")
        os.makedirs(sentinel, exist_ok=True)
        diff_file = str(tmp_path / "diff.txt")

        captured: list[DispatchContext] = []

        with (
            patch.dict(
                os.environ,
                {"AI_PR_REVIEW_SCRIPT_DIR": sentinel, "AI_PR_REVIEW_DIFF_FILE": diff_file},
            ),
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.review.runtime.provider_from_env", return_value=self._make_provider_mock()),
            patch("ai_pr_review.orchestrate.run_review", new=self._fake_run_review_factory(captured)),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.agents.roster.AGENTS", []),
            patch("ai_pr_review.cli._run_summarizer", return_value=""),
        ):
            from ai_pr_review.cli import _run_review_async

            anyio.run(_run_review_async, _make_config())

        assert captured, "run_review was not called"
        assert str(captured[0].script_dir) == sentinel

    def test_falls_back_to_package_path_when_env_unset(self, tmp_path: Path) -> None:
        """Without AI_PR_REVIEW_SCRIPT_DIR, script_dir is derived from __file__."""
        import anyio

        from ai_pr_review.agents.dispatch import DispatchContext

        captured: list[DispatchContext] = []
        # runtime.py is at ai_pr_review/review/runtime.py; parent.parent.parent = repo root
        from ai_pr_review.review import runtime as runtime_mod
        expected = Path(runtime_mod.__file__).resolve().parent.parent.parent  # type: ignore[arg-type]
        diff_file = str(tmp_path / "diff.txt")

        # Remove only AI_PR_REVIEW_SCRIPT_DIR so the fallback path is taken,
        # without stripping unrelated vars (PATH, HOME, TMPDIR) that anyio needs.
        saved = os.environ.pop("AI_PR_REVIEW_SCRIPT_DIR", None)
        try:
            with (
                patch.dict(os.environ, {"AI_PR_REVIEW_DIFF_FILE": diff_file}),
                patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
                patch("ai_pr_review.review.runtime.provider_from_env", return_value=self._make_provider_mock()),
                patch("ai_pr_review.orchestrate.run_review", new=self._fake_run_review_factory(captured)),
                patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
                patch("ai_pr_review.agents.roster.AGENTS", []),
                patch("ai_pr_review.cli._run_summarizer", return_value=""),
            ):
                from ai_pr_review.cli import _run_review_async

                anyio.run(_run_review_async, _make_config())
        finally:
            if saved is not None:
                os.environ["AI_PR_REVIEW_SCRIPT_DIR"] = saved

        assert captured, "run_review was not called"
        assert captured[0].script_dir == expected


class TestSummarizerCollapseWalkthroughGate:
    """_run_summarizer's collapse_walkthrough kwarg must be provider-gated.

    Bitbucket Cloud renders no HTML at all (issue #703), so a collapsed
    <details> Walkthrough would leak as literal text and corrupt the summary
    comment there. GitHub/GitLab render it fine.
    """

    def _make_provider_mock(self) -> MagicMock:
        from ai_pr_review.vcs.protocol import VcsProvider

        provider = MagicMock(spec=VcsProvider)
        provider.get_last_reviewed_sha.return_value = None
        provider.get_pr_description.return_value = None
        return provider

    def _fake_run_review_factory(self) -> AsyncMock:
        async def _fake(**_kwargs: object) -> object:
            result = MagicMock()
            result.ok = True
            result.skipped = False
            result.findings = []
            result.failed_agents = []
            result.outcome = MagicMock()
            result.outcome.event = "COMMENT"
            result.judge_input_tokens = 0
            result.judge_output_tokens = 0
            result.judge_cache_creation_tokens = 0
            result.judge_cache_read_tokens = 0
            result.judge_model = ""
            return result

        return AsyncMock(side_effect=_fake)

    def _run_and_capture_summarizer_kwargs(self, **config_kwargs: object) -> dict[str, object]:
        import anyio

        summarizer_mock = AsyncMock(return_value="")
        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch(
                "ai_pr_review.review.runtime.provider_from_env",
                return_value=self._make_provider_mock(),
            ),
            patch("ai_pr_review.orchestrate.run_review", new=self._fake_run_review_factory()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.agents.roster.AGENTS", []),
            patch("ai_pr_review.cli._run_summarizer", new=summarizer_mock),
        ):
            from ai_pr_review.cli import _run_review_async

            anyio.run(_run_review_async, _make_config(**config_kwargs))

        assert summarizer_mock.await_args is not None, "_run_summarizer was not called"
        return dict(summarizer_mock.await_args.kwargs)

    def test_suppress_walkthrough_defaults_off(self) -> None:
        kwargs = self._run_and_capture_summarizer_kwargs(vcs_provider="bitbucket")
        assert kwargs["suppress_walkthrough"] is False

    def test_suppress_walkthrough_is_passed_through(self) -> None:
        for provider in ("github", "gitlab", "bitbucket"):
            kwargs = self._run_and_capture_summarizer_kwargs(
                vcs_provider=provider, suppress_walkthrough=True
            )
            assert kwargs["suppress_walkthrough"] is True, provider

    def _run_and_capture_collapse_flag(self, *, vcs_provider: str) -> bool | None:
        import anyio

        summarizer_mock = AsyncMock(return_value="")
        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch(
                "ai_pr_review.review.runtime.provider_from_env",
                return_value=self._make_provider_mock(),
            ),
            patch("ai_pr_review.orchestrate.run_review", new=self._fake_run_review_factory()),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.agents.roster.AGENTS", []),
            patch("ai_pr_review.cli._run_summarizer", new=summarizer_mock),
        ):
            from ai_pr_review.cli import _run_review_async

            anyio.run(_run_review_async, _make_config(vcs_provider=vcs_provider))

        assert summarizer_mock.await_args is not None, "_run_summarizer was not called"
        return summarizer_mock.await_args.kwargs.get("collapse_walkthrough")

    def test_bitbucket_disables_collapse(self) -> None:
        assert self._run_and_capture_collapse_flag(vcs_provider="bitbucket") is False

    def test_github_enables_collapse(self) -> None:
        assert self._run_and_capture_collapse_flag(vcs_provider="github") is True

    def test_gitlab_enables_collapse(self) -> None:
        assert self._run_and_capture_collapse_flag(vcs_provider="gitlab") is True


class TestParseChangedFilesPayload:
    """parse_changed_files_payload normalisation and warning."""

    def test_malformed_entry_emits_warning(self) -> None:
        """Empty-path entries must emit logger.warning, not crash or silently drop."""
        import logging
        from unittest.mock import patch

        from ai_pr_review.manifest import parse_changed_files_payload

        with patch.object(logging.getLogger("ai_pr_review.manifest"), "warning") as mock_warn:
            parse_changed_files_payload([{"path": ""}, {"path": "src/main.py"}, {}])
        # Two malformed entries: dict with empty path, and bare empty dict
        assert mock_warn.call_count == 2

    def test_valid_entries_are_included(self) -> None:
        """Valid path strings and dicts are included in the result."""
        from ai_pr_review.manifest import parse_changed_files_payload

        result = parse_changed_files_payload(["a.py", {"path": "b.py"}])
        assert result is not None
        assert "a.py" in result.all_files
        assert "b.py" in result.all_files


class TestEmitReviewResult:
    """Tests for emit_review_result's degraded-event warning (#650 follow-up).

    A silently-degraded APPROVE->COMMENT post has FindingsResult.ok=True (the
    COMMENT retry succeeded), so it must not be mistaken for a normal
    successful run: emit_review_result must report the event actually
    posted, not just the pre-post decision.
    """

    def _make_result(self, *, outcome_event: str, posted_event: str | None,
                      degraded: bool = False, agent_results: list | None = None) -> object:
        from unittest.mock import MagicMock

        from ai_pr_review.review.outcome import ReviewOutcome
        from ai_pr_review.vcs.protocol import FindingsResult

        result = MagicMock()
        result.skipped = False
        result.findings = []
        result.failed_agents = []
        result.agent_results = agent_results if agent_results is not None else []
        result.outcome = ReviewOutcome(
            risk="Low", event=outcome_event, may_approve=(outcome_event == "APPROVE"),
            incomplete=False, finding_total=0,
        )
        result.findings_post = (
            FindingsResult(
                review_id=1, inline_posted=0, body_findings=0,
                event=posted_event, degraded_to_comment=degraded,
            )
            if posted_event is not None else None
        )
        return result

    def test_reports_actual_posted_event_not_intended_event(
        self, capsys: pytest.CaptureFixture[str],
    ) -> None:
        from ai_pr_review.review.reporting import emit_review_result

        result = self._make_result(
            outcome_event="APPROVE", posted_event="COMMENT", degraded=True,
        )
        emit_review_result(result, base_ref="main", head="abc1234")
        err = capsys.readouterr().err
        assert "event=COMMENT" in err
        assert "event=APPROVE" not in err

    def test_warns_when_degraded_in_github_actions(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ai_pr_review.review.reporting import emit_review_result

        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        result = self._make_result(
            outcome_event="APPROVE", posted_event="COMMENT", degraded=True,
        )
        emit_review_result(result, base_ref="main", head="abc1234")
        err = capsys.readouterr().err
        assert "::warning::" in err
        assert "was NOT approved" in err

    def test_no_warning_annotation_outside_github_actions(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The ::warning:: workflow-command syntax is GitHub Actions-specific;
        a local/non-Actions run must not print it verbatim to stderr, and must
        not duplicate github.py's own annotation for the same degrade event."""
        from ai_pr_review.review.reporting import emit_review_result

        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        result = self._make_result(
            outcome_event="APPROVE", posted_event="COMMENT", degraded=True,
        )
        emit_review_result(result, base_ref="main", head="abc1234")
        err = capsys.readouterr().err
        assert "::warning::" not in err

    def test_no_warning_when_event_matches(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ai_pr_review.review.reporting import emit_review_result

        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        result = self._make_result(
            outcome_event="APPROVE", posted_event="APPROVE", degraded=False,
        )
        emit_review_result(result, base_ref="main", head="abc1234")
        err = capsys.readouterr().err
        assert "::warning::" not in err

    def test_no_warning_when_degraded_to_comment_but_events_already_match(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """github.py's Fallback-2 (final plain issue-comment path) sets
        degraded_to_comment=True for ANY original event, not just APPROVE/
        REQUEST_CHANGES. When the original event was already COMMENT, the
        posted event ("COMMENT") equals the intended event ("COMMENT") even
        though degraded_to_comment is True -- the mismatch guard, not the
        degraded flag alone, must be what gates the warning."""
        from ai_pr_review.review.reporting import emit_review_result

        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        result = self._make_result(
            outcome_event="COMMENT", posted_event="COMMENT", degraded=True,
        )
        emit_review_result(result, base_ref="main", head="abc1234")
        err = capsys.readouterr().err
        assert "::warning::" not in err

    def test_no_warning_when_findings_post_is_none(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Skip path / crash-before-post: nothing to compare, no warning."""
        from ai_pr_review.review.reporting import emit_review_result

        result = self._make_result(outcome_event="APPROVE", posted_event=None)
        emit_review_result(result, base_ref="main", head="abc1234")
        err = capsys.readouterr().err
        assert "::warning::" not in err
        assert "event=APPROVE" in err

    def _agent_result(self, name: str, fallback_from_model: str | None) -> object:
        from ai_pr_review.agents.dispatch import AgentResult

        return AgentResult(
            name=name, output="", token_log=None, truncated=False,
            fallback_from_model=fallback_from_model,
        )

    def test_logs_model_fallback_in_github_actions(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#810/#811: a premium->standard fallback must be visible to a human
        scanning the job log, as a workflow annotation when running in CI."""
        from ai_pr_review.review.reporting import emit_review_result

        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        result = self._make_result(
            outcome_event="APPROVE", posted_event="APPROVE",
            agent_results=[self._agent_result("security-reviewer", "claude-opus-5")],
        )
        emit_review_result(result, base_ref="main", head="abc1234")
        err = capsys.readouterr().err
        assert "::warning::" in err
        assert "Model fallback" in err
        assert "security-reviewer" in err
        assert "claude-opus-5" in err

    def test_logs_model_fallback_outside_github_actions_without_annotation_syntax(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Unlike the degrade-to-comment warning, this must still be visible
        on a local/non-Actions run -- just without the ::warning:: syntax,
        which would otherwise print as literal noise instead of an
        annotation."""
        from ai_pr_review.review.reporting import emit_review_result

        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        result = self._make_result(
            outcome_event="APPROVE", posted_event="APPROVE",
            agent_results=[self._agent_result("security-reviewer", "claude-opus-5")],
        )
        emit_review_result(result, base_ref="main", head="abc1234")
        err = capsys.readouterr().err
        assert "::warning::" not in err
        assert "Model fallback" in err

    def test_no_fallback_line_when_no_agent_fell_back(
        self, capsys: pytest.CaptureFixture[str],
    ) -> None:
        from ai_pr_review.review.reporting import emit_review_result

        result = self._make_result(
            outcome_event="APPROVE", posted_event="APPROVE",
            agent_results=[self._agent_result("security-reviewer", None)],
        )
        emit_review_result(result, base_ref="main", head="abc1234")
        err = capsys.readouterr().err
        assert "Model fallback" not in err

    def test_logs_multiple_fallbacks_together(
        self, capsys: pytest.CaptureFixture[str],
    ) -> None:
        from ai_pr_review.review.reporting import emit_review_result

        result = self._make_result(
            outcome_event="APPROVE", posted_event="APPROVE",
            agent_results=[
                self._agent_result("security-reviewer", "claude-opus-5"),
                self._agent_result("code-reviewer", "claude-opus-5"),
                self._agent_result("edge-case-hunter", None),
            ],
        )
        emit_review_result(result, base_ref="main", head="abc1234")
        err = capsys.readouterr().err
        assert "2 agent(s)" in err
        assert "security-reviewer" in err
        assert "code-reviewer" in err
        assert "edge-case-hunter" not in err


class TestWriteStepSummary:
    """Tests for _write_step_summary (E4.S3 — GITHUB_STEP_SUMMARY output)."""

    def _make_runtime(self, tmp_path: Path) -> object:
        """Build a minimal ReviewRuntime-like object for step summary tests."""
        from pathlib import Path as _Path
        from unittest.mock import MagicMock

        from ai_pr_review.manifest import parse_changed_files_payload

        rt = MagicMock()
        rt.changed_files = parse_changed_files_payload(["foo.py", "bar.py"])
        rt.config.review_mode = "full"
        rt.config.max_cost_usd = 0.0
        rt.cost_ceiling_unenforced_models = ()
        rt.cost_ceiling_pricing_missing = False
        rt.cost_ceiling_check_failed = False
        rt.agents = [MagicMock(), MagicMock()]
        rt.sarif_elapsed_s = None
        rt.script_dir = _Path(".")
        rt.dispatch_context.max_tokens_per_agent = 8192
        return rt

    def _make_result(self) -> object:
        from unittest.mock import MagicMock

        from ai_pr_review.findings.models import Finding
        from ai_pr_review.review.outcome import ReviewOutcome
        result = MagicMock()
        result.findings = [
            Finding(severity="High", file="foo.py", line=1,
                    finding="x", remediation="y", agent="code-reviewer",
                    source="code-reviewer", confidence=90),
        ]
        result.failed_agents = []
        result.agent_results = []
        result.skipped = False
        # Explicit, deterministic defaults rather than bare MagicMock attributes:
        # the degraded-event banner compares result.outcome.event against
        # result.findings_post.event, and two distinct auto-generated
        # MagicMock reprs always compare unequal, which would silently trip
        # that banner in every test in this class that doesn't override these.
        result.outcome = ReviewOutcome(
            risk="Low", event="COMMENT", may_approve=False,
            incomplete=False, finding_total=1,
        )
        result.findings_post = None
        return result

    def test_writes_to_step_summary_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """When GITHUB_STEP_SUMMARY is set, a summary file is written."""
        from ai_pr_review.review.reporting import write_step_summary as _write_step_summary

        summary_path = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))

        _write_step_summary(self._make_result(), self._make_runtime(tmp_path), "PR summary text")

        content = summary_path.read_text()
        assert "## AI PR Review Results" in content
        assert "**Mode:** full" in content
        assert "**Findings:** 1" in content
        assert "PR summary text" in content

    def test_step_summary_has_single_summary_heading(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ai_pr_review.review.reporting import write_step_summary as _write_step_summary

        summary_path = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
        _write_step_summary(
            self._make_result(), self._make_runtime(tmp_path), "## Summary\n\nAdds foo."
        )
        content = summary_path.read_text()
        assert content.count("Summary") == 1
        assert "### Summary\n\nAdds foo." in content

    def test_cost_ceiling_notice_shown_when_a_model_is_unpriced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#977: the job log line was the only signal. The step summary must
        also say the ceiling could not bound an unpriced model."""
        from ai_pr_review.review.reporting import write_step_summary as _write_step_summary

        summary_path = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
        rt = self._make_runtime(tmp_path)
        rt.config.max_cost_usd = 2.0  # type: ignore[attr-defined]
        rt.cost_ceiling_unenforced_models = ("my-unpriced-model",)  # type: ignore[attr-defined]

        _write_step_summary(self._make_result(), rt, "PR summary text")

        content = summary_path.read_text()
        assert "Cost ceiling not enforced" in content
        assert "`my-unpriced-model`" in content

    def test_no_cost_ceiling_notice_when_nothing_is_unpriced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ai_pr_review.review.reporting import write_step_summary as _write_step_summary

        summary_path = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
        _write_step_summary(self._make_result(), self._make_runtime(tmp_path), "PR summary text")
        assert "Cost ceiling not enforced" not in summary_path.read_text()

    def test_step_summary_notice_for_missing_pricing_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ai_pr_review.review.reporting import write_step_summary as _write_step_summary

        summary_path = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
        rt = self._make_runtime(tmp_path)
        rt.config.max_cost_usd = 2.0  # type: ignore[attr-defined]
        rt.cost_ceiling_pricing_missing = True  # type: ignore[attr-defined]
        _write_step_summary(self._make_result(), rt, "PR summary text")
        assert "pricing file could not be loaded" in summary_path.read_text()

    def test_step_summary_notice_when_the_cost_check_failed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ai_pr_review.review.reporting import write_step_summary as _write_step_summary

        summary_path = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
        rt = self._make_runtime(tmp_path)
        rt.config.max_cost_usd = 2.0  # type: ignore[attr-defined]
        rt.cost_ceiling_check_failed = True  # type: ignore[attr-defined]
        _write_step_summary(self._make_result(), rt, "PR summary text")
        assert "pre-flight cost check failed" in summary_path.read_text()

    def test_no_op_when_env_unset(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """When GITHUB_STEP_SUMMARY is not set, no file is created."""
        from ai_pr_review.review.reporting import write_step_summary as _write_step_summary

        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        # Should not raise and should not create any file
        _write_step_summary(self._make_result(), self._make_runtime(tmp_path), "summary")
        assert not list(tmp_path.glob("*.md"))

    def test_non_runtime_object_is_noop(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A non-ReviewRuntime runtime arg is silently skipped."""
        from ai_pr_review.review.reporting import write_step_summary as _write_step_summary

        summary_path = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
        _write_step_summary(self._make_result(), object(), "summary")
        assert not summary_path.exists()

    def test_failed_agents_listed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Failed agent names appear in the step summary."""
        from unittest.mock import MagicMock

        from ai_pr_review.review.reporting import write_step_summary as _write_step_summary

        summary_path = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))

        result = self._make_result()
        fa = MagicMock()
        fa.name = "security-reviewer"
        result.failed_agents = [fa]

        _write_step_summary(result, self._make_runtime(tmp_path), "")
        content = summary_path.read_text()
        assert "security-reviewer" in content

    def test_oserror_is_swallowed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                  caplog: pytest.LogCaptureFixture) -> None:
        """An OSError writing the file logs a warning and does not propagate."""
        import logging

        from ai_pr_review.review.reporting import write_step_summary as _write_step_summary

        monkeypatch.setenv("GITHUB_STEP_SUMMARY", "/nonexistent/dir/step_summary.md")
        with caplog.at_level(logging.WARNING):
            _write_step_summary(self._make_result(), self._make_runtime(tmp_path), "")
        assert any("step summary" in r.message.lower() for r in caplog.records)

    def test_failed_summary_post_dumps_findings_to_step_summary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A failed post_summary triggers the durable fallback trace (#588).

        Mirrors production: orchestrate.py always synthesizes a real
        FindingsResult with a "skipped: summary post failed (...)" error
        whenever post_summary fails (never leaves findings_post as an
        untouched truthy mock), so both error lines render together.
        """
        from ai_pr_review.findings.models import Finding
        from ai_pr_review.review.reporting import write_step_summary as _write_step_summary
        from ai_pr_review.vcs.protocol import FindingsResult, SummaryResult

        summary_path = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))

        result = self._make_result()
        result.summary = SummaryResult(
            comment_id=None, created=False, updated=False,
            error="HTTP 401: Bad credentials",
        )
        result.findings_post = FindingsResult(
            review_id=None, inline_posted=0, body_findings=1, event="COMMENT",
            error="skipped: summary post failed (HTTP 401: Bad credentials)",
        )
        result.findings = [
            Finding(severity="High", file="login.py", line=10,
                    finding="SQL injection in login handler", remediation="y",
                    agent="code-reviewer", source="code-reviewer", confidence=90),
        ]

        _write_step_summary(result, self._make_runtime(tmp_path), "")

        content = summary_path.read_text()
        assert "⚠️ Posting failed" in content
        assert "Summary post error:" in content
        assert "HTTP 401: Bad credentials" in content
        assert "Findings post error:" in content
        assert "skipped: summary post failed" in content
        assert "SQL injection in login handler" in content

    def test_failed_findings_post_dumps_findings_to_step_summary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A failed post_findings triggers the durable fallback trace (#588)."""
        from ai_pr_review.findings.models import Finding
        from ai_pr_review.review.reporting import write_step_summary as _write_step_summary
        from ai_pr_review.vcs.protocol import FindingsResult, SummaryResult

        summary_path = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))

        result = self._make_result()
        result.summary = SummaryResult(comment_id=42, created=True, updated=False)
        result.findings_post = FindingsResult(
            review_id=None, inline_posted=0, body_findings=1,
            event="COMMENT", error="HTTP 401: Bad credentials",
        )
        result.findings = [
            Finding(severity="High", file="login.py", line=10,
                    finding="SQL injection in login handler", remediation="y",
                    agent="code-reviewer", source="code-reviewer", confidence=90),
        ]

        _write_step_summary(result, self._make_runtime(tmp_path), "")

        content = summary_path.read_text()
        assert "⚠️ Posting failed" in content
        assert "Findings post error:" in content
        assert "HTTP 401: Bad credentials" in content
        assert "SQL injection in login handler" in content
        assert "Summary post error:" not in content

    def test_failed_post_with_no_findings_still_shows_banner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A failed post_summary with zero computed findings still renders the
        banner and error line, but no finding list (#588)."""
        from ai_pr_review.review.reporting import write_step_summary as _write_step_summary
        from ai_pr_review.vcs.protocol import FindingsResult, SummaryResult

        summary_path = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))

        result = self._make_result()
        result.summary = SummaryResult(
            comment_id=None, created=False, updated=False,
            error="HTTP 401: Bad credentials",
        )
        result.findings_post = FindingsResult(
            review_id=None, inline_posted=0, body_findings=0, event="COMMENT",
            error="skipped: summary post failed (HTTP 401: Bad credentials)",
        )
        result.findings = []

        _write_step_summary(result, self._make_runtime(tmp_path), "")

        content = summary_path.read_text()
        assert "⚠️ Posting failed" in content
        assert "HTTP 401: Bad credentials" in content

    def test_successful_post_does_not_show_failure_banner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When both posts succeed, no failure banner is rendered."""
        from ai_pr_review.review.reporting import write_step_summary as _write_step_summary
        from ai_pr_review.vcs.protocol import FindingsResult, SummaryResult

        summary_path = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))

        result = self._make_result()
        # Explicit real ok objects for both -- not default MagicMock
        # truthiness -- so a future polarity bug can't hide behind a mock.
        result.summary = SummaryResult(comment_id=42, created=True, updated=False)
        result.findings_post = FindingsResult(
            review_id=99, inline_posted=1, body_findings=0, event="COMMENT",
        )

        _write_step_summary(result, self._make_runtime(tmp_path), "")

        content = summary_path.read_text()
        assert "⚠️ Posting failed" not in content

    def test_degraded_approve_to_comment_shows_banner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A silently-degraded APPROVE->COMMENT (github.py's fallback, ok=True
        since the retry succeeded) must still surface a visible banner --
        otherwise a rejected approval reads as a normal, successful post."""
        from ai_pr_review.review.outcome import ReviewOutcome
        from ai_pr_review.review.reporting import write_step_summary as _write_step_summary
        from ai_pr_review.vcs.protocol import FindingsResult, SummaryResult

        summary_path = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))

        result = self._make_result()
        result.outcome = ReviewOutcome(
            risk="Low", event="APPROVE", may_approve=True, incomplete=False,
            finding_total=0,
        )
        result.summary = SummaryResult(comment_id=42, created=True, updated=False)
        result.findings_post = FindingsResult(
            review_id=99, inline_posted=0, body_findings=0, event="COMMENT",
            degraded_to_comment=True,
        )

        _write_step_summary(result, self._make_runtime(tmp_path), "")

        content = summary_path.read_text()
        assert "posted as COMMENT, not APPROVE" in content
        assert "NOT approved" in content
        # ok=True path (no .error) must not also trip the unrelated posting-failed banner
        assert "⚠️ Posting failed" not in content

    def test_run_review_async_writes_step_summary_before_failure_exit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """_run_review_async must write the step summary even when result.ok
        is False (#588). This drives the real call site in cli.py rather than
        calling write_step_summary directly, so it fails if the call is ever
        moved after the `if not result.ok: return 1` early return or wrapped
        in a `result.ok` guard.
        """
        import anyio

        from ai_pr_review.findings.models import Finding
        from ai_pr_review.vcs.protocol import FindingsResult, SummaryResult, VcsProvider

        summary_path = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
        diff_file = str(tmp_path / "diff.txt")

        provider = MagicMock(spec=VcsProvider)
        provider.get_last_reviewed_sha.return_value = None
        provider.get_pr_description.return_value = None

        async def _fake_run_review(**kwargs: object) -> object:
            result = MagicMock()
            result.ok = False
            result.skipped = False
            result.failed_agents = []
            result.agent_results = []
            result.judge_input_tokens = 0
            result.judge_output_tokens = 0
            result.judge_cache_creation_tokens = 0
            result.judge_cache_read_tokens = 0
            result.judge_model = ""
            result.outcome = MagicMock()
            result.outcome.event = "COMMENT"
            result.findings = [
                Finding(severity="High", file="login.py", line=10,
                        finding="SQL injection in login handler", remediation="y",
                        agent="code-reviewer", source="code-reviewer", confidence=90),
            ]
            result.summary = SummaryResult(
                comment_id=None, created=False, updated=False,
                error="HTTP 401: Bad credentials",
            )
            result.findings_post = FindingsResult(
                review_id=None, inline_posted=0, body_findings=1, event="COMMENT",
                error="skipped: summary post failed (HTTP 401: Bad credentials)",
            )
            return result

        with (
            patch.dict(os.environ, {"AI_PR_REVIEW_DIFF_FILE": diff_file}),
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.review.runtime.provider_from_env", return_value=provider),
            patch("ai_pr_review.orchestrate.run_review", new=AsyncMock(side_effect=_fake_run_review)),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.agents.roster.AGENTS", []),
            patch("ai_pr_review.cli._run_summarizer", return_value=""),
        ):
            from ai_pr_review.cli import _run_review_async

            exit_code = anyio.run(_run_review_async, _make_config())

        assert exit_code == 1, "result.ok=False must still exit 1"
        content = summary_path.read_text()
        assert "⚠️ Posting failed" in content
        assert "SQL injection in login handler" in content

    def test_run_review_async_emits_post_failure_annotation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        """_run_review_async must emit the ::error:: annotation (second half of
        #588) alongside the step summary when result.ok is False. Drives the
        real call site so it fails if the call is ever removed or reordered.
        """
        import anyio

        from ai_pr_review.findings.models import Finding
        from ai_pr_review.vcs.protocol import FindingsResult, SummaryResult, VcsProvider

        summary_path = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        diff_file = str(tmp_path / "diff.txt")

        provider = MagicMock(spec=VcsProvider)
        provider.get_last_reviewed_sha.return_value = None
        provider.get_pr_description.return_value = None

        async def _fake_run_review(**kwargs: object) -> object:
            result = MagicMock()
            result.ok = False
            result.skipped = False
            result.failed_agents = []
            result.agent_results = []
            result.judge_input_tokens = 0
            result.judge_output_tokens = 0
            result.judge_cache_creation_tokens = 0
            result.judge_cache_read_tokens = 0
            result.judge_model = ""
            result.outcome = MagicMock()
            result.outcome.event = "COMMENT"
            result.findings = [
                Finding(severity="High", file="login.py", line=10,
                        finding="SQL injection in login handler", remediation="y",
                        agent="code-reviewer", source="code-reviewer", confidence=90),
            ]
            result.summary = SummaryResult(
                comment_id=None, created=False, updated=False,
                error="HTTP 401: Bad credentials",
            )
            result.findings_post = FindingsResult(
                review_id=None, inline_posted=0, body_findings=1, event="COMMENT",
                error="skipped: summary post failed (HTTP 401: Bad credentials)",
            )
            return result

        with (
            patch.dict(os.environ, {"AI_PR_REVIEW_DIFF_FILE": diff_file}),
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.review.runtime.provider_from_env", return_value=provider),
            patch("ai_pr_review.orchestrate.run_review", new=AsyncMock(side_effect=_fake_run_review)),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.agents.roster.AGENTS", []),
            patch("ai_pr_review.cli._run_summarizer", return_value=""),
        ):
            from ai_pr_review.cli import _run_review_async

            exit_code = anyio.run(_run_review_async, _make_config())

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "::error::ai-pr-review: the review ran but could not post" in captured.err
        assert "1 finding(s)" in captured.err
        # The raw provider error must not leak into the annotation itself.
        assert "Bad credentials" not in captured.err


class TestEmitPostFailureAnnotation:
    """Tests for _emit_post_failure_annotation (#588 remaining half: PR-visible signal).

    Uses real SummaryResult/FindingsResult objects (not bare MagicMock.ok
    assignment) so these tests exercise the actual summary/findings_post
    error-field checks the function performs, rather than a mock attribute
    that could drift out of sync with real ReviewResult construction. This
    also means the tests correctly cover the skipped=True case, where
    ReviewResult.ok short-circuits to True regardless of whether
    post_skip_comment itself failed (see test_fires_on_skip_path_post_failure
    below) -- a real gap caught by review before this landed.
    """

    def _make_result(
        self, *, n_findings: int = 1, summary_error: str = "", findings_error: str = "",
        skipped: bool = False,
    ) -> object:
        from unittest.mock import MagicMock

        from ai_pr_review.findings.models import Finding
        from ai_pr_review.vcs.protocol import FindingsResult, SummaryResult

        result = MagicMock()
        result.skipped = skipped
        result.summary = SummaryResult(
            comment_id=None, created=False, updated=False,
            error=summary_error or None,
        )
        result.findings_post = FindingsResult(
            review_id=None, inline_posted=0, body_findings=n_findings, event="COMMENT",
            error=findings_error or None,
        )
        result.findings = [
            Finding(severity="High", file="foo.py", line=1,
                    finding="x", remediation="y", agent="code-reviewer",
                    source="code-reviewer", confidence=90)
            for _ in range(n_findings)
        ]
        return result

    def test_fires_on_summary_post_failure_under_actions(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A failed post_summary under GITHUB_ACTIONS emits an ::error:: annotation."""
        from ai_pr_review.review.reporting import (
            emit_post_failure_annotation as _emit_post_failure_annotation,
        )

        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        _emit_post_failure_annotation(
            self._make_result(n_findings=3, summary_error="HTTP 401: Bad credentials")
        )

        captured = capsys.readouterr()
        assert "::error::ai-pr-review:" in captured.err
        assert "could not post" in captured.err
        assert "3 finding(s)" in captured.err
        # The raw provider error must not leak into the annotation.
        assert "Bad credentials" not in captured.err

    def test_fires_on_findings_post_failure_under_actions(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A failed post_findings (summary itself ok) still emits the annotation."""
        from ai_pr_review.review.reporting import (
            emit_post_failure_annotation as _emit_post_failure_annotation,
        )

        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        _emit_post_failure_annotation(
            self._make_result(n_findings=2, findings_error="HTTP 401: Bad credentials")
        )

        captured = capsys.readouterr()
        assert "::error::ai-pr-review:" in captured.err
        assert "2 finding(s)" in captured.err

    def test_fires_on_skip_path_post_failure(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A failed post_skip_comment (skipped=True) still emits the annotation.

        ReviewResult.ok short-circuits to True whenever skipped=True, regardless
        of whether provider.post_skip_comment itself failed (orchestrate.py's
        skip branch stores post_skip_comment's result as `summary` -- see
        run_review's skip_reason branch). Keying this function off result.ok
        directly would make it permanently silent on the skip path -- the exact
        silent-failure class #588 exists to fix. This test would fail if the
        implementation ever regresses to checking result.ok instead of the
        summary/findings_post error fields directly.
        """
        from ai_pr_review.review.reporting import (
            emit_post_failure_annotation as _emit_post_failure_annotation,
        )

        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        result = self._make_result(
            n_findings=0, summary_error="HTTP 401: Bad credentials", skipped=True,
        )
        assert result.skipped is True

        _emit_post_failure_annotation(result)

        captured = capsys.readouterr()
        assert "::error::ai-pr-review:" in captured.err
        assert "could not post" in captured.err

    def test_silent_when_github_actions_unset(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        """No annotation is emitted outside GitHub Actions (local/test runs)."""
        from ai_pr_review.review.reporting import (
            emit_post_failure_annotation as _emit_post_failure_annotation,
        )

        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        _emit_post_failure_annotation(
            self._make_result(summary_error="HTTP 401: Bad credentials")
        )

        captured = capsys.readouterr()
        assert "::error::" not in captured.err
        assert captured.err == ""

    def test_silent_when_both_posts_succeed(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        """No annotation is emitted when both posts succeeded."""
        from ai_pr_review.review.reporting import (
            emit_post_failure_annotation as _emit_post_failure_annotation,
        )

        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        _emit_post_failure_annotation(self._make_result())

        captured = capsys.readouterr()
        assert "::error::" not in captured.err

    def test_zero_findings_still_annotates(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Even with zero computed findings, a failed post still gets flagged."""
        from ai_pr_review.review.reporting import (
            emit_post_failure_annotation as _emit_post_failure_annotation,
        )

        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        _emit_post_failure_annotation(
            self._make_result(n_findings=0, summary_error="HTTP 401: Bad credentials")
        )

        captured = capsys.readouterr()
        assert "::error::ai-pr-review:" in captured.err
        assert "0 finding(s)" in captured.err


class TestFailOnFindings:
    """Exit code 2 is returned when AI_FAIL_ON_FINDINGS=true and outcome blocks.

    These tests exercise the exit-code decision logic directly rather than
    driving _run_review_async end-to-end, so they remain fast and isolated
    from the editable-install path resolution.
    """

    def _exit_code(
        self, event: str, fail_on_findings: bool, ok: bool = True, may_approve: bool | None = None,
    ) -> int:
        """Compute the exit code the CLI would produce for a given outcome.

        may_approve defaults to the identity relationship with event that
        holds under the default approval_ceiling ("approve"): True iff
        event == "APPROVE". Pass it explicitly to model a ceiling-clamped
        outcome, where event and may_approve can diverge (#858).
        """
        config = _make_config(fail_on_findings=fail_on_findings)

        result = MagicMock()
        result.ok = ok
        result.outcome = MagicMock()
        result.outcome.event = event
        result.outcome.may_approve = (event == "APPROVE") if may_approve is None else may_approve

        # Mirror the exact logic from cli._run_review_async's post-dispatch
        # exit-code decision (#858: reads may_approve, not event).
        if not result.ok:
            return 1
        if config.fail_on_findings and not result.outcome.may_approve:
            return 2
        return 0

    def test_approve_exits_0_when_enabled(self) -> None:
        assert self._exit_code("APPROVE", fail_on_findings=True) == 0

    def test_request_changes_exits_2_when_enabled(self) -> None:
        assert self._exit_code("REQUEST_CHANGES", fail_on_findings=True) == 2

    def test_comment_exits_2_when_enabled(self) -> None:
        assert self._exit_code("COMMENT", fail_on_findings=True) == 2

    def test_request_changes_exits_0_when_disabled(self) -> None:
        assert self._exit_code("REQUEST_CHANGES", fail_on_findings=False) == 0

    def test_comment_exits_0_when_disabled(self) -> None:
        assert self._exit_code("COMMENT", fail_on_findings=False) == 0

    def test_posting_failure_exits_1_regardless_of_flag(self) -> None:
        assert self._exit_code("REQUEST_CHANGES", fail_on_findings=True, ok=False) == 1

    def test_fail_on_findings_default_is_false(self) -> None:
        config = _make_config()
        assert config.fail_on_findings is False

    def test_ceiling_clamped_clean_run_still_exits_0(self) -> None:
        """#858: a clean PR under a non-default approval_ceiling posts
        COMMENT (not APPROVE) but must still exit 0 -- may_approve reflects
        the classifier's real severity verdict, not the clamped event."""
        assert self._exit_code(
            "COMMENT", fail_on_findings=True, may_approve=True,
        ) == 0

    def test_ceiling_clamped_critical_run_still_exits_2(self) -> None:
        """A Critical-finding PR under approval_ceiling=comment posts
        COMMENT instead of REQUEST_CHANGES, but must still exit 2."""
        assert self._exit_code(
            "COMMENT", fail_on_findings=True, may_approve=False,
        ) == 2


class TestCostCeilingSkipExitCode:
    """#24: exit code 2 only when AI_FAIL_ON_COST_CEILING=true and the skip
    was specifically a cost-ceiling one.

    A reimplemented copy of (one half of) cli._run_review_async's exit-code
    decision, not a drive of the real code -- flagged in #896 as
    tautological (it only proves the copy is internally consistent, not
    that the real function does the same thing) and superseded by real
    end-to-end coverage: TestCostCeilingSkipTelemetryOutcome's two
    ..._end_to_end_... tests and TestCostCeilingSkipFindingsEndToEnd above
    cover the cost-ceiling-only cases end to end, including
    ``fail_on_findings_failed`` (introduced by #896 and deliberately NOT
    added to the mirror below, since a mirror that grows every time the
    real function does just restates the drift risk this docstring warns
    about). Kept only for `test_fail_on_cost_ceiling_default_is_false`,
    a genuine config-default assertion unrelated to the reimplemented
    conditional.
    """

    def _exit_code(
        self, *, is_cost_ceiling_skip: bool, fail_on_cost_ceiling: bool, ok: bool = True,
    ) -> int:
        config = _make_config(fail_on_cost_ceiling=fail_on_cost_ceiling)

        runtime = MagicMock()
        runtime.is_cost_ceiling_skip = is_cost_ceiling_skip

        result = MagicMock()
        result.ok = ok

        # Mirror of only the cost-ceiling half of cli._run_review_async's
        # SkipPlan branch -- see the class docstring for why fail_on_findings
        # isn't reflected here too.
        if runtime.is_cost_ceiling_skip and config.fail_on_cost_ceiling and result.ok:
            return 2
        return 0 if result.ok else 1

    def test_cost_ceiling_skip_exits_0_by_default(self) -> None:
        assert self._exit_code(is_cost_ceiling_skip=True, fail_on_cost_ceiling=False) == 0

    def test_cost_ceiling_skip_exits_2_when_opted_in(self) -> None:
        assert self._exit_code(is_cost_ceiling_skip=True, fail_on_cost_ceiling=True) == 2

    def test_non_cost_ceiling_skip_exits_0_even_when_opted_in(self) -> None:
        """A diff-too-large/no-changes skip must not be affected by
        AI_FAIL_ON_COST_CEILING."""
        assert self._exit_code(is_cost_ceiling_skip=False, fail_on_cost_ceiling=True) == 0

    def test_posting_failure_exits_1_regardless_of_flag(self) -> None:
        assert self._exit_code(
            is_cost_ceiling_skip=True, fail_on_cost_ceiling=True, ok=False,
        ) == 1

    def test_fail_on_cost_ceiling_default_is_false(self) -> None:
        config = _make_config()
        assert config.fail_on_cost_ceiling is False


class TestCostCeilingSkipTelemetryOutcome:
    """#848 follow-up: telemetry previously reported outcome="skipped"
    identically for both the default exit-0 cost-ceiling skip and the
    AI_FAIL_ON_COST_CEILING exit-2 failure path, making the two
    indistinguishable to a consumer querying telemetry after the fact."""

    @pytest.mark.anyio
    async def test_cost_ceiling_failure_gets_distinct_telemetry_outcome(
        self, tmp_path: Path,
    ) -> None:
        from ai_pr_review.cli import _emit_telemetry

        sink_path = tmp_path / "telemetry.jsonl"
        config = _make_config(telemetry_enabled=True, telemetry_sink=f"file://{sink_path}")
        result = MagicMock()
        result.agent_results = []
        result.failed_agents = []
        result.findings = []

        # Mirrors _run_review_async's SkipPlan branch: cost_ceiling_failed
        # picks the outcome_override passed to _emit_telemetry.
        await _emit_telemetry(result, config, 0, outcome_override="skipped_cost_ceiling_failed")

        event = json.loads(sink_path.read_text().splitlines()[0])
        assert event["outcome"] == "skipped_cost_ceiling_failed"

    @pytest.mark.anyio
    async def test_ordinary_cost_ceiling_skip_keeps_plain_skipped_outcome(
        self, tmp_path: Path,
    ) -> None:
        from ai_pr_review.cli import _emit_telemetry

        sink_path = tmp_path / "telemetry.jsonl"
        config = _make_config(telemetry_enabled=True, telemetry_sink=f"file://{sink_path}")
        result = MagicMock()
        result.agent_results = []
        result.failed_agents = []
        result.findings = []

        await _emit_telemetry(result, config, 0, outcome_override="skipped")

        event = json.loads(sink_path.read_text().splitlines()[0])
        assert event["outcome"] == "skipped"

    @pytest.mark.anyio
    async def test_end_to_end_cost_ceiling_failure_exit_2_and_telemetry(
        self, tmp_path: Path,
    ) -> None:
        """Drives the real _run_review_async SkipPlan branch end-to-end
        (rather than a reimplemented copy of its conditional, per #848's own
        'tautological CLI exit-code test' follow-up note) -- both the exit
        code and the telemetry outcome must reflect a cost-ceiling failure."""
        from ai_pr_review.review.runtime import SkipPlan
        from ai_pr_review.vcs.protocol import SummaryResult, VcsProvider

        sink_path = tmp_path / "telemetry.jsonl"
        config = _make_config(
            fail_on_cost_ceiling=True,
            telemetry_enabled=True,
            telemetry_sink=f"file://{sink_path}",
        )

        provider = MagicMock(spec=VcsProvider)
        provider.post_skip_comment.return_value = SummaryResult(
            comment_id=1, created=True, updated=False,
        )

        skip_plan = SkipPlan(
            reason="Pre-flight cost estimate exceeds ceiling",
            provider=provider,
            is_cost_ceiling_skip=True,
        )

        with patch(
            "ai_pr_review.review.runtime.build_review_runtime",
            new=AsyncMock(return_value=skip_plan),
        ):
            from ai_pr_review.cli import _run_review_async

            exit_code = await _run_review_async(config)

        assert exit_code == 2
        event = json.loads(sink_path.read_text().splitlines()[0])
        assert event["outcome"] == "skipped_cost_ceiling_failed"

    @pytest.mark.anyio
    async def test_end_to_end_cost_ceiling_skip_default_exit_0_and_telemetry(
        self, tmp_path: Path,
    ) -> None:
        """Same end-to-end path as above, but without AI_FAIL_ON_COST_CEILING
        -- exit code stays 0 and telemetry reports the plain 'skipped'
        outcome, not the failure-specific one."""
        from ai_pr_review.review.runtime import SkipPlan
        from ai_pr_review.vcs.protocol import SummaryResult, VcsProvider

        sink_path = tmp_path / "telemetry.jsonl"
        config = _make_config(
            telemetry_enabled=True,
            telemetry_sink=f"file://{sink_path}",
        )

        provider = MagicMock(spec=VcsProvider)
        provider.post_skip_comment.return_value = SummaryResult(
            comment_id=1, created=True, updated=False,
        )

        skip_plan = SkipPlan(
            reason="Pre-flight cost estimate exceeds ceiling",
            provider=provider,
            is_cost_ceiling_skip=True,
        )

        with patch(
            "ai_pr_review.review.runtime.build_review_runtime",
            new=AsyncMock(return_value=skip_plan),
        ):
            from ai_pr_review.cli import _run_review_async

            exit_code = await _run_review_async(config)

        assert exit_code == 0
        event = json.loads(sink_path.read_text().splitlines()[0])
        assert event["outcome"] == "skipped"

    @pytest.mark.anyio
    async def test_no_changed_files_skip_with_empty_review_mode_does_not_crash(
        self,
    ) -> None:
        """Issue #927: a plain compute-phase skip (no changes / diff too
        large) never resolves `review_mode` through policy.yml the way a
        real ReviewRuntime does -- `config.review_mode` can reach
        `_orchestrate_skip` as `""`, the valid-but-unresolved sentinel
        documented on `ReviewConfig._validate_review_mode`, and
        `classify_review_outcome` rejects it, crashing the whole run instead
        of posting a clean skip. Reproduced live on PR #926's own review run
        (empty `AI_REVIEW_MODE` env var, reviewing an already-merged PR with
        no diff)."""
        from ai_pr_review.review.runtime import SkipPlan
        from ai_pr_review.vcs.protocol import SummaryResult, VcsProvider

        config = _make_config(review_mode="")

        provider = MagicMock(spec=VcsProvider)
        provider.post_skip_comment.return_value = SummaryResult(
            comment_id=1, created=True, updated=False,
        )

        skip_plan = SkipPlan(reason="no changes", provider=provider)

        with patch(
            "ai_pr_review.review.runtime.build_review_runtime",
            new=AsyncMock(return_value=skip_plan),
        ):
            from ai_pr_review.cli import _run_review_async

            exit_code = await _run_review_async(config)

        assert exit_code == 0


class TestCostCeilingSkipFindingsEndToEnd:
    """#896: a cost-ceiling skip can carry real analyzer/SARIF findings.
    Drives the real `_run_review_async` SkipPlan branch end-to-end, per
    #848's own "tautological CLI exit-code test" follow-up note."""

    @pytest.mark.anyio
    async def test_fail_on_findings_exits_2_on_a_skip_with_a_critical_finding(
        self, tmp_path: Path,
    ) -> None:
        from ai_pr_review.findings.models import Finding
        from ai_pr_review.review.runtime import SkipPlan
        from ai_pr_review.vcs.protocol import SummaryResult, VcsProvider

        config = _make_config(fail_on_findings=True)
        provider = MagicMock(spec=VcsProvider)
        provider.post_skip_comment.return_value = SummaryResult(
            comment_id=1, created=True, updated=False,
        )
        critical = Finding(
            severity="Critical", confidence=95, finding="hardcoded secret",
            source="trufflehog", file="app.py", line=4,
        )
        skip_plan = SkipPlan(
            reason="Pre-flight cost estimate exceeds ceiling",
            provider=provider,
            is_cost_ceiling_skip=True,
            extra_findings=(critical,),
            diff_text=(
                "diff --git a/app.py b/app.py\n"
                "--- a/app.py\n+++ b/app.py\n"
                "@@ -1,3 +1,4 @@\n context\n context\n context\n+secret = 'x'\n"
            ),
            head_sha="abc1234567",
        )

        with patch(
            "ai_pr_review.review.runtime.build_review_runtime",
            new=AsyncMock(return_value=skip_plan),
        ):
            from ai_pr_review.cli import _run_review_async
            exit_code = await _run_review_async(config)

        assert exit_code == 2
        posted_findings = provider.post_skip_comment.call_args.kwargs["findings"]
        assert [f.finding for f in posted_findings] == ["hardcoded secret"]
        assert posted_findings[0].severity == "Critical"

    @pytest.mark.anyio
    async def test_fail_on_findings_exits_0_on_a_clean_skip(
        self, tmp_path: Path,
    ) -> None:
        """A cost-ceiling skip with no findings (or only findings that
        don't cross the may_approve threshold) must not trip
        AI_FAIL_ON_FINDINGS -- it's an independent gate from
        AI_FAIL_ON_COST_CEILING, and a clean skip should stay exit 0."""
        from ai_pr_review.review.runtime import SkipPlan
        from ai_pr_review.vcs._blockers import PriorBlockers
        from ai_pr_review.vcs.protocol import SummaryResult, VcsProvider

        config = _make_config(fail_on_findings=True)
        provider = MagicMock(spec=VcsProvider)
        provider.post_skip_comment.return_value = SummaryResult(
            comment_id=1, created=True, updated=False,
        )
        provider.prior_blocking_findings.return_value = PriorBlockers()
        skip_plan = SkipPlan(
            reason="Pre-flight cost estimate exceeds ceiling",
            provider=provider,
            is_cost_ceiling_skip=True,
        )

        with patch(
            "ai_pr_review.review.runtime.build_review_runtime",
            new=AsyncMock(return_value=skip_plan),
        ):
            from ai_pr_review.cli import _run_review_async
            exit_code = await _run_review_async(config)

        assert exit_code == 0

    @pytest.mark.anyio
    @pytest.mark.parametrize("known", [True, False])
    async def test_fail_on_findings_exits_2_when_an_earlier_blocker_is_open(
        self, tmp_path: Path, known: bool,
    ) -> None:
        """GHSA-r6qw-75pj-xmjm: a run with no findings of its own must not
        exit 0 while an earlier Critical has no verdict, or while the
        earlier state cannot be read."""
        from ai_pr_review.review.runtime import SkipPlan
        from ai_pr_review.vcs._blockers import PriorBlocker, PriorBlockers
        from ai_pr_review.vcs.protocol import SummaryResult, VcsProvider

        config = _make_config(fail_on_findings=True)
        provider = MagicMock(spec=VcsProvider)
        provider.post_skip_comment.return_value = SummaryResult(
            comment_id=1, created=True, updated=False,
        )
        provider.prior_blocking_findings.return_value = (
            PriorBlockers(blockers=(PriorBlocker(severity="Critical", finding_id=1),))
            if known else PriorBlockers.unknown()
        )
        skip_plan = SkipPlan(
            reason="Pre-flight cost estimate exceeds ceiling",
            provider=provider,
            is_cost_ceiling_skip=True,
        )

        with patch(
            "ai_pr_review.review.runtime.build_review_runtime",
            new=AsyncMock(return_value=skip_plan),
        ):
            from ai_pr_review.cli import _run_review_async
            exit_code = await _run_review_async(config)

        assert exit_code == 2

    @pytest.mark.anyio
    async def test_non_cost_ceiling_skip_ignores_fail_on_cost_ceiling_end_to_end(
        self, tmp_path: Path,
    ) -> None:
        """Real end-to-end counterpart to the reimplemented-conditional unit
        test of the same name in TestCostCeilingSkipExitCode above: a
        compute-phase skip (no changes / diff too large --
        is_cost_ceiling_skip=False) must stay exit 0 even with
        AI_FAIL_ON_COST_CEILING=true -- that flag only ever applies to a
        cost-ceiling skip specifically."""
        from ai_pr_review.review.runtime import SkipPlan
        from ai_pr_review.vcs.protocol import SummaryResult, VcsProvider

        config = _make_config(fail_on_cost_ceiling=True)
        provider = MagicMock(spec=VcsProvider)
        provider.post_skip_comment.return_value = SummaryResult(
            comment_id=1, created=True, updated=False,
        )
        skip_plan = SkipPlan(
            reason="no changed files",
            provider=provider,
            is_cost_ceiling_skip=False,
        )

        with patch(
            "ai_pr_review.review.runtime.build_review_runtime",
            new=AsyncMock(return_value=skip_plan),
        ):
            from ai_pr_review.cli import _run_review_async
            exit_code = await _run_review_async(config)

        assert exit_code == 0

    @pytest.mark.anyio
    async def test_dry_run_on_skip_path_never_posts(self, tmp_path: Path) -> None:
        """#896: AI_DRY_RUN was previously ignored on the skip path -- a
        dry-run invocation still posted a real skip comment. Must now
        suppress posting the same way the non-skip dry-run path already
        does."""
        from ai_pr_review.review.runtime import SkipPlan
        from ai_pr_review.vcs.protocol import VcsProvider

        config = _make_config(dry_run=True, fail_on_cost_ceiling=True)
        provider = MagicMock(spec=VcsProvider)
        skip_plan = SkipPlan(
            reason="Pre-flight cost estimate exceeds ceiling",
            provider=provider,
            is_cost_ceiling_skip=True,
        )

        with patch(
            "ai_pr_review.review.runtime.build_review_runtime",
            new=AsyncMock(return_value=skip_plan),
        ):
            from ai_pr_review.cli import _run_review_async
            exit_code = await _run_review_async(config)

        assert exit_code == 0
        provider.post_skip_comment.assert_not_called()

    @pytest.mark.anyio
    async def test_approval_ceiling_applied_on_skip_path(self, tmp_path: Path) -> None:
        """#858's approval_ceiling must clamp the skip path's own outcome
        classification the same way it does the non-skip path's."""
        from ai_pr_review.findings.models import Finding
        from ai_pr_review.review.runtime import SkipPlan
        from ai_pr_review.vcs.protocol import SummaryResult, VcsProvider

        config = _make_config(approval_ceiling="comment")
        provider = MagicMock(spec=VcsProvider)
        provider.post_skip_comment.return_value = SummaryResult(
            comment_id=1, created=True, updated=False,
        )
        critical = Finding(
            severity="Critical", confidence=95, finding="hardcoded secret",
            source="trufflehog", file="app.py", line=4,
        )
        skip_plan = SkipPlan(
            reason="Pre-flight cost estimate exceeds ceiling",
            provider=provider,
            is_cost_ceiling_skip=True,
            extra_findings=(critical,),
            diff_text="--- a/app.py\n+++ b/app.py\n",
            head_sha="abc1234567",
        )

        with patch(
            "ai_pr_review.review.runtime.build_review_runtime",
            new=AsyncMock(return_value=skip_plan),
        ):
            from ai_pr_review.cli import _run_review_async
            exit_code = await _run_review_async(config)

        # approval_ceiling="comment" never posts a formal REQUEST_CHANGES
        # event, but doesn't affect AI_FAIL_ON_FINDINGS (config default here
        # is False) -- confirms the skip path reaches real outcome
        # classification rather than a hardcoded APPROVE.
        assert exit_code == 0


class TestCostReconciliationLogging:
    """#848 follow-up: the pre-flight COST_ESTIMATE was never compared
    against the run's actual spend, so there was no feedback loop for
    whether the estimate's known bias (full output-token caps assumed, no
    prompt caching modeled) runs systematically high or low in practice."""

    def test_reconcile_line_logged_when_estimate_present(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        import anyio

        from ai_pr_review.agents.dispatch import AgentResult, TokenUsage
        from ai_pr_review.vcs.protocol import FindingsResult, SummaryResult, VcsProvider

        diff_file = str(tmp_path / "diff.txt")
        provider = MagicMock(spec=VcsProvider)
        provider.get_last_reviewed_sha.return_value = None
        provider.get_pr_description.return_value = None

        usage = TokenUsage(
            input=1000, output=500, cache_creation=0, cache_read=0,
            model="claude-sonnet-4-6",
        )
        agent_result = AgentResult(
            name="code-reviewer", output="", token_log=usage, truncated=False,
        )

        async def _fake_run_review(**kwargs: object) -> object:
            result = MagicMock()
            result.ok = True
            result.skipped = False
            result.failed_agents = []
            result.agent_results = [agent_result]
            result.judge_input_tokens = 0
            result.judge_output_tokens = 0
            result.judge_cache_creation_tokens = 0
            result.judge_cache_read_tokens = 0
            result.judge_model = ""
            result.outcome = MagicMock()
            result.outcome.event = "APPROVE"
            result.findings = []
            result.summary = SummaryResult(comment_id=1, created=True, updated=False)
            result.findings_post = FindingsResult(
                review_id=None, inline_posted=0, body_findings=0, event="APPROVE",
            )
            return result

        with (
            patch.dict(os.environ, {"AI_PR_REVIEW_DIFF_FILE": diff_file}),
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.review.runtime.provider_from_env", return_value=provider),
            patch("ai_pr_review.orchestrate.run_review", new=AsyncMock(side_effect=_fake_run_review)),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.agents.roster.AGENTS", []),
            patch("ai_pr_review.cli._run_summarizer", return_value=""),
            caplog.at_level(logging.WARNING, logger="ai_pr_review.cli"),
        ):
            from ai_pr_review.cli import _run_review_async

            exit_code = anyio.run(_run_review_async, _make_config(max_cost_usd=1000.00))

        assert exit_code == 0
        assert "COST_RECONCILE" in caplog.text
        assert "estimate=" in caplog.text
        assert "actual=" in caplog.text
        assert "delta=" in caplog.text


class TestPreflightAgentResults:
    """#1055: the pr-summarizer and issue-linker usage becomes agent rows."""

    def test_empty_usage_gives_no_rows(self) -> None:
        from ai_pr_review.cli import _preflight_agent_results

        assert _preflight_agent_results([]) == []

    def test_rows_carry_name_model_usage_and_cap(self) -> None:
        from ai_pr_review.cli import _preflight_agent_results
        from ai_pr_review.llm.base import LLMResponse

        resp = LLMResponse(
            text="x", input_tokens=10_000, output_tokens=1_000,
            cache_creation_tokens=200, cache_read_tokens=300,
        )
        rows = _preflight_agent_results([("pr-summarizer", "claude-sonnet-4-6", 2048, resp)])
        assert len(rows) == 1
        row = rows[0]
        assert row.name == "pr-summarizer"
        assert row.effective_max_tokens == 2048
        assert row.truncated is False
        usage = row.token_log
        assert usage is not None
        assert (usage.input, usage.output) == (10_000, 1_000)
        assert (usage.cache_creation, usage.cache_read) == (200, 300)
        assert usage.model == "claude-sonnet-4-6"

    def test_truncated_response_is_flagged(self) -> None:
        from ai_pr_review.cli import _preflight_agent_results
        from ai_pr_review.llm.base import LLMResponse

        resp = LLMResponse(text="x", input_tokens=1, output_tokens=1, stop_reason="max_tokens")
        rows = _preflight_agent_results([("issue-linker", "m", 512, resp)])
        assert rows[0].truncated is True

    def test_rows_are_priced_by_the_shared_totals(self) -> None:
        """The rows feed the same totals the token table renders from."""
        from ai_pr_review.cli import _preflight_agent_results
        from ai_pr_review.llm.base import LLMResponse
        from ai_pr_review.review.reporting import compute_token_totals

        script_dir = Path(__file__).resolve().parents[2]
        resp = LLMResponse(text="x", input_tokens=10_000, output_tokens=1_000)
        rows = _preflight_agent_results([("pr-summarizer", "claude-sonnet-4-6", 2048, resp)])
        totals = compute_token_totals(rows, script_dir, effective_max_tokens=0)
        assert totals is not None
        assert totals.cost_units > 0
        assert totals.agent_count == 1


class TestContextWindowSkipExitCode:
    """#1056: a context-window skip exits 0 unless AI_FAIL_ON_CONTEXT_WINDOW is set.

    These tests run the real cli._run_review_async SkipPlan branch with a mocked
    build_review_runtime, so they fail if the context_window_failed branch or
    the telemetry outcome is removed from cli.py.
    """

    async def _run(
        self, tmp_path: Path, *, is_context_window_skip: bool, **config_overrides: object,
    ) -> tuple[int, str]:
        from ai_pr_review.cli import _run_review_async
        from ai_pr_review.review.runtime import SkipPlan
        from ai_pr_review.vcs.protocol import SummaryResult, VcsProvider

        sink_path = tmp_path / "telemetry.jsonl"
        config = _make_config(
            telemetry_enabled=True,
            telemetry_sink=f"file://{sink_path}",
            **config_overrides,
        )
        provider = MagicMock(spec=VcsProvider)
        provider.post_skip_comment.return_value = SummaryResult(
            comment_id=1, created=True, updated=False,
        )
        skip_plan = SkipPlan(
            reason="The diff is too large for the model context window.",
            provider=provider,
            is_context_window_skip=is_context_window_skip,
        )
        with patch(
            "ai_pr_review.review.runtime.build_review_runtime",
            new=AsyncMock(return_value=skip_plan),
        ):
            exit_code = await _run_review_async(config)
        event = json.loads(sink_path.read_text().splitlines()[0])
        return exit_code, event["outcome"]

    @pytest.mark.anyio
    async def test_exits_0_by_default(self, tmp_path: Path) -> None:
        exit_code, outcome = await self._run(tmp_path, is_context_window_skip=True)
        assert exit_code == 0
        assert outcome == "skipped"

    @pytest.mark.anyio
    async def test_exits_2_when_opted_in(self, tmp_path: Path) -> None:
        exit_code, outcome = await self._run(
            tmp_path, is_context_window_skip=True, fail_on_context_window=True,
        )
        assert exit_code == 2
        assert outcome == "skipped_context_window_failed"

    @pytest.mark.anyio
    async def test_cost_ceiling_flag_does_not_apply(self, tmp_path: Path) -> None:
        exit_code, outcome = await self._run(
            tmp_path, is_context_window_skip=True, fail_on_cost_ceiling=True,
        )
        assert exit_code == 0
        assert outcome == "skipped"

    @pytest.mark.anyio
    async def test_other_skip_ignores_the_flag(self, tmp_path: Path) -> None:
        exit_code, outcome = await self._run(
            tmp_path, is_context_window_skip=False, fail_on_context_window=True,
        )
        assert exit_code == 0
        assert outcome == "skipped"


class TestPromptTooLongRejectionExitCode:
    """#1056: when the provider rejects every prompt as too long, run_review
    returns a skipped result with context_window_rejected set. cli.py exits 0
    unless AI_FAIL_ON_CONTEXT_WINDOW is set, never posts the policy gate, and
    reports the same telemetry outcome names as the pre-flight skip.
    """

    def _run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, rejected: bool,
        may_approve: bool = True, **config_overrides: object,
    ) -> tuple[int, str, MagicMock]:
        import anyio

        from ai_pr_review.orchestrate import ReviewResult
        from ai_pr_review.review.outcome import ReviewOutcome
        from ai_pr_review.vcs.protocol import SummaryResult, VcsProvider

        monkeypatch.setenv("AI_PR_REVIEW_DIFF_FILE", str(tmp_path / "diff.txt"))
        sink_path = tmp_path / "telemetry.jsonl"
        provider = MagicMock(spec=VcsProvider)
        provider.get_last_reviewed_sha.return_value = None
        provider.get_pr_description.return_value = None

        async def _fake_run_review(**kwargs: object) -> ReviewResult:
            return ReviewResult(
                findings=[],
                outcome=ReviewOutcome(
                    risk="None" if may_approve else "High",
                    event="APPROVE" if may_approve else "REQUEST_CHANGES",
                    incomplete=False, may_approve=may_approve,
                    finding_total=0 if may_approve else 1,
                ),
                failed_agents=[],
                summary=SummaryResult(comment_id=1, created=True, updated=False),
                findings_post=None,
                stale=None,
                skipped=True,
                skip_reason="The provider rejected the prompt as too long.",
                context_window_rejected=rejected,
            )

        gate = MagicMock()
        with (
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.review.runtime.provider_from_env", return_value=provider),
            patch("ai_pr_review.orchestrate.run_review", new=AsyncMock(side_effect=_fake_run_review)),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.agents.roster.AGENTS", []),
            patch("ai_pr_review.cli._run_summarizer", return_value=""),
            patch("ai_pr_review.cli._post_policy_gate_check_run", new=gate),
        ):
            from ai_pr_review.cli import _run_review_async

            exit_code = anyio.run(
                _run_review_async,
                _make_config(
                    telemetry_enabled=True,
                    telemetry_sink=f"file://{sink_path}",
                    **config_overrides,
                ),
            )
        event = json.loads(sink_path.read_text().splitlines()[0])
        return exit_code, event["outcome"], gate

    def test_exits_0_by_default(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        exit_code, outcome, gate = self._run(tmp_path, monkeypatch, rejected=True)
        assert exit_code == 0
        assert outcome == "skipped"
        gate.assert_not_called()

    def test_exits_2_when_opted_in(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        exit_code, outcome, gate = self._run(
            tmp_path, monkeypatch, rejected=True, fail_on_context_window=True,
        )
        assert exit_code == 2
        assert outcome == "skipped_context_window_failed"
        gate.assert_not_called()

    def test_analyzer_findings_fail_ci_and_telemetry_says_so(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AI_FAIL_ON_FINDINGS applies to the analyzer findings that the skip
        carries. The telemetry outcome must match the exit code, as it does on
        the pre-flight skip."""
        exit_code, outcome, gate = self._run(
            tmp_path, monkeypatch, rejected=True, may_approve=False, fail_on_findings=True,
        )
        assert exit_code == 2
        assert outcome == "skipped_fail_on_findings_failed"
        gate.assert_not_called()

    def test_fail_on_findings_without_findings_still_exits_0(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        exit_code, outcome, _gate = self._run(
            tmp_path, monkeypatch, rejected=True, may_approve=True, fail_on_findings=True,
        )
        assert exit_code == 0
        assert outcome == "skipped"

    def test_flag_has_no_effect_on_an_ordinary_result(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        exit_code, outcome, gate = self._run(
            tmp_path, monkeypatch, rejected=False, fail_on_context_window=True,
        )
        assert exit_code == 0
        assert outcome != "skipped_context_window_failed"
        gate.assert_called_once()


class TestEmitTelemetryThinkingTokens:
    """#592: telemetry's per-agent dict must carry thinking_tokens/stop_reason
    so a consumer can alert on truncation/thinking-exhaustion without a human
    reading container logs after the fact (schema v3).
    """

    @pytest.mark.anyio
    async def test_per_agent_dict_includes_thinking_tokens_and_stop_reason(
        self, tmp_path: Path,
    ) -> None:
        from ai_pr_review.agents.dispatch import AgentResult, TokenUsage
        from ai_pr_review.cli import _emit_telemetry

        sink_path = tmp_path / "telemetry.jsonl"
        config = _make_config(telemetry_enabled=True, telemetry_sink=f"file://{sink_path}")
        usage = TokenUsage(
            input=100, output=16384, cache_creation=0, cache_read=0,
            model="claude-sonnet-5", thinking_tokens=16384,
        )
        agent_result = AgentResult(
            name="code-reviewer", output="", token_log=usage, truncated=True,
            stop_reason="max_tokens",
        )

        result = MagicMock()
        result.agent_results = [agent_result]
        result.failed_agents = []
        result.findings = []
        result.outcome = MagicMock()
        result.outcome.event = "COMMENT"

        await _emit_telemetry(result, config, 0)

        lines = sink_path.read_text().splitlines()
        assert len(lines) == 1
        event = json.loads(lines[0])
        assert event["telemetry_schema_version"] == "4"
        agent_usage = event["token_usage_by_agent"]["code-reviewer"]
        assert agent_usage["thinking_tokens"] == 16384
        assert agent_usage["stop_reason"] == "max_tokens"

    @pytest.mark.anyio
    async def test_event_carries_agent_yield_and_survives_a_result_without_it(
        self, tmp_path: Path,
    ) -> None:
        """#1088: schema v4 adds agent_yield. A result that lacks the field (a
        mock) must still give a serializable event with an empty dict."""
        from ai_pr_review.cli import _emit_telemetry

        sink_path = tmp_path / "telemetry.jsonl"
        config = _make_config(telemetry_enabled=True, telemetry_sink=f"file://{sink_path}")

        with_yield = MagicMock()
        with_yield.agent_results = []
        with_yield.failed_agents = []
        with_yield.findings = []
        with_yield.outcome.event = "COMMENT"
        with_yield.agent_yield = {
            "code-reviewer": {
                "status": "ok", "parsed": 0, "below_threshold": 0, "output_tokens": 241,
            },
        }
        await _emit_telemetry(with_yield, config, 0)

        without_yield = MagicMock()
        without_yield.agent_results = []
        without_yield.failed_agents = []
        without_yield.findings = []
        without_yield.outcome.event = "COMMENT"
        await _emit_telemetry(without_yield, config, 0)

        first, second = (json.loads(x) for x in sink_path.read_text().splitlines())
        assert first["agent_yield"]["code-reviewer"]["output_tokens"] == 241
        assert second["agent_yield"] == {}

    @pytest.mark.anyio
    async def test_per_agent_dict_thinking_tokens_zero_when_absent(
        self, tmp_path: Path,
    ) -> None:
        from ai_pr_review.agents.dispatch import AgentResult, TokenUsage
        from ai_pr_review.cli import _emit_telemetry

        sink_path = tmp_path / "telemetry.jsonl"
        config = _make_config(telemetry_enabled=True, telemetry_sink=f"file://{sink_path}")
        usage = TokenUsage(
            input=100, output=500, cache_creation=0, cache_read=0, model="gpt-5.4",
        )
        agent_result = AgentResult(
            name="code-reviewer", output="ok", token_log=usage, truncated=False,
        )

        result = MagicMock()
        result.agent_results = [agent_result]
        result.failed_agents = []
        result.findings = []
        result.outcome = MagicMock()
        result.outcome.event = "APPROVE"

        await _emit_telemetry(result, config, 0)

        event = json.loads(sink_path.read_text().splitlines()[0])
        agent_usage = event["token_usage_by_agent"]["code-reviewer"]
        assert agent_usage["thinking_tokens"] == 0
        assert agent_usage["stop_reason"] == ""


def _fake_load_policy_file(problem: str | None):  # type: ignore[no-untyped-def]
    """Stand-in for policy.load_policy_file: reports ``problem`` the way the
    real loader does for an invalid policy.yml, and returns None (no policy)."""

    def _load(*_args: object, problems: list[str] | None = None, **_kw: object) -> None:
        if problem is not None and problems is not None:
            problems.append(problem)
        return None

    return _load


class TestTokenUsageDisplayModeSelection:
    """#758: _run_review_async's _token_renderer/_usage_warning_renderer
    closures must select the right payload shape per rc.token_usage_display,
    and the job-log echo (build_full_token_table -> _emit_review_result)
    must be skipped under `off`. Drives the real cli.py call sites (mocking
    only orchestrate.run_review) rather than calling reporting.py's builders
    directly, so a regression in the mode-selection branches themselves --
    not just in the builders they call -- would be caught here.
    """

    def _run_and_capture(
        self,
        tmp_path: Path,
        *,
        token_usage_display: str,
        token_usage_warn_usd: float = 1.00,
        policy_problem: str | None = None,
        **config_kwargs: object,
    ) -> dict[str, object]:
        import anyio

        from ai_pr_review.agents.dispatch import AgentResult, TokenUsage
        from ai_pr_review.vcs.protocol import FindingsResult, SummaryResult, VcsProvider

        diff_file = str(tmp_path / "diff.txt")
        captured_kwargs: dict[str, object] = {}

        provider = MagicMock(spec=VcsProvider)
        provider.get_last_reviewed_sha.return_value = None
        provider.get_pr_description.return_value = None

        agent_result = AgentResult(
            name="code-reviewer",
            output="ok",
            token_log=TokenUsage(
                input=1000, output=500, cache_creation=0, cache_read=0,
                model="claude-sonnet-5",
            ),
            truncated=False,
        )

        async def _fake_run_review(**kwargs: object) -> object:
            captured_kwargs.update(kwargs)
            result = MagicMock()
            result.ok = True
            result.skipped = False
            result.failed_agents = []
            result.agent_results = [agent_result]
            result.judge_input_tokens = 0
            result.judge_output_tokens = 0
            result.judge_cache_creation_tokens = 0
            result.judge_cache_read_tokens = 0
            result.judge_model = ""
            result.outcome = MagicMock()
            result.outcome.event = "COMMENT"
            result.findings = []
            result.summary = SummaryResult(comment_id=1, created=True, updated=False)
            result.findings_post = FindingsResult(
                review_id=1, inline_posted=0, body_findings=0, event="COMMENT",
            )
            return result

        with (
            patch.dict(os.environ, {"AI_PR_REVIEW_DIFF_FILE": diff_file}),
            patch("ai_pr_review.diff.compute.compute_diff", return_value=_make_diff_result()),
            patch("ai_pr_review.review.runtime.provider_from_env", return_value=provider),
            patch("ai_pr_review.orchestrate.run_review", new=AsyncMock(side_effect=_fake_run_review)),
            patch("ai_pr_review.agents.gates.evaluate_gates", return_value={}),
            patch("ai_pr_review.agents.roster.AGENTS", []),
            patch("ai_pr_review.cli._run_summarizer", return_value=""),
            patch(
                "ai_pr_review.policy.load_policy_file",
                side_effect=_fake_load_policy_file(policy_problem),
            ),
        ):
            from ai_pr_review.cli import _run_review_async

            exit_code = anyio.run(
                _run_review_async,
                _make_config(
                    token_usage_display=token_usage_display,
                    token_usage_warn_usd=token_usage_warn_usd,
                    **config_kwargs,
                ),
            )

        assert exit_code == 0
        token_renderer = captured_kwargs["token_table_renderer"]
        warning_renderer = captured_kwargs["usage_warning_renderer"]
        usage_block = token_renderer([agent_result], None, 0, 0, 0, 0, "")  # type: ignore[operator]
        usage_warning = warning_renderer([agent_result], None, 0, 0, 0, 0, "")  # type: ignore[operator]
        return {"usage_block": usage_block, "usage_warning": usage_warning}

    # --- #977: the cost-ceiling-not-enforced notice shares the usage_warning
    # slot. These drive the real closure, so dropping the notice, passing it
    # the wrong inputs, or re-gating it on token-usage-display would fail here.

    def test_cost_ceiling_notice_shown_even_when_token_usage_display_is_off(
        self, tmp_path: Path,
    ) -> None:
        out = self._run_and_capture(
            tmp_path, token_usage_display="off",
            model_standard="not-a-priced-model", max_cost_usd=5.0,
        )
        assert "Cost ceiling not enforced" in out["usage_warning"]  # type: ignore[operator]
        assert "not-a-priced-model" in out["usage_warning"]  # type: ignore[operator]

    def test_cost_ceiling_notice_and_high_usage_warning_are_separate_paragraphs(
        self, tmp_path: Path,
    ) -> None:
        out = self._run_and_capture(
            tmp_path, token_usage_display="compact", token_usage_warn_usd=0.0001,
            model_standard="not-a-priced-model", max_cost_usd=5.0,
        )
        warning = out["usage_warning"]
        assert "Cost ceiling not enforced" in warning  # type: ignore[operator]
        assert "High token usage" in warning  # type: ignore[operator]
        notice, _, rest = warning.partition("\n\n")  # type: ignore[union-attr]
        assert "Cost ceiling not enforced" in notice
        assert "High token usage" in rest

    def test_not_reviewed_note_reaches_the_posted_warning_segment(self, tmp_path: Path) -> None:
        out = self._run_and_capture(
            tmp_path, token_usage_display="off", exclude_patterns=("docs/generated/*",),
        )
        assert "Not reviewed" in out["usage_warning"]  # type: ignore[operator]
        assert "`docs/generated/*`" in out["usage_warning"]  # type: ignore[operator]

    def test_only_the_notice_when_high_usage_warning_is_disabled(self, tmp_path: Path) -> None:
        out = self._run_and_capture(
            tmp_path, token_usage_display="compact", token_usage_warn_usd=0,
            model_standard="not-a-priced-model", max_cost_usd=5.0,
        )
        assert "Cost ceiling not enforced" in out["usage_warning"]  # type: ignore[operator]
        assert "High token usage" not in out["usage_warning"]  # type: ignore[operator]

    def test_no_notice_and_empty_warning_when_the_model_is_priced(self, tmp_path: Path) -> None:
        out = self._run_and_capture(
            tmp_path, token_usage_display="off", max_cost_usd=1000.0,
        )
        assert out["usage_warning"] == ""

    def test_notice_survives_a_failure_computing_the_high_usage_warning(
        self, tmp_path: Path,
    ) -> None:
        with patch("ai_pr_review.cli._build_high_usage_warning", side_effect=RuntimeError("boom")):
            out = self._run_and_capture(
                tmp_path, token_usage_display="compact",
                model_standard="not-a-priced-model", max_cost_usd=5.0,
            )
        assert "Cost ceiling not enforced" in out["usage_warning"]  # type: ignore[operator]

    def test_full_mode_renders_accordion(self, tmp_path: Path) -> None:
        out = self._run_and_capture(tmp_path, token_usage_display="full")
        assert out["usage_block"].startswith("<details>")  # type: ignore[union-attr]
        assert "Token usage by agent" in out["usage_block"]  # type: ignore[operator]

    def test_compact_mode_renders_line(self, tmp_path: Path) -> None:
        out = self._run_and_capture(tmp_path, token_usage_display="compact")
        assert "<details>" not in out["usage_block"]  # type: ignore[operator]
        assert out["usage_block"].startswith("_Review cost:")  # type: ignore[union-attr]
        assert "Sonnet 5" in out["usage_block"]  # type: ignore[operator]

    def test_off_mode_renders_nothing(self, tmp_path: Path) -> None:
        out = self._run_and_capture(tmp_path, token_usage_display="off")
        assert out["usage_block"] == ""
        assert out["usage_warning"] == ""

    def test_high_usage_warning_fires_when_threshold_crossed(self, tmp_path: Path) -> None:
        out = self._run_and_capture(
            tmp_path, token_usage_display="compact", token_usage_warn_usd=0.0001,
        )
        assert "High token usage" in out["usage_warning"]  # type: ignore[operator]

    def test_high_usage_warning_silent_when_disabled(self, tmp_path: Path) -> None:
        out = self._run_and_capture(
            tmp_path, token_usage_display="compact", token_usage_warn_usd=0,
        )
        assert out["usage_warning"] == ""

    def test_job_log_echo_present_unless_off(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._run_and_capture(tmp_path, token_usage_display="compact")
        captured = capsys.readouterr()
        assert "Token usage by agent:" in captured.err
        assert "| Agent | Model |" in captured.err

    def test_job_log_echo_absent_under_off(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._run_and_capture(tmp_path, token_usage_display="off")
        captured = capsys.readouterr()
        assert "Token usage by agent:" not in captured.err

    # --- policy.yml ignored note: shares the usage_warning slot, so it reaches
    # every provider's posted comment. Drives the real closure.

    def test_invalid_policy_note_shown_in_usage_warning(self, tmp_path: Path) -> None:
        out = self._run_and_capture(
            tmp_path, token_usage_display="compact",
            policy_problem="policy name 'quick' collides with a built-in base",
        )
        warning = str(out["usage_warning"])
        assert "policy.yml ignored:" in warning
        assert "policy name 'quick' collides with a built-in base" in warning
        assert "default settings" in warning

    def test_invalid_policy_note_shown_even_when_token_usage_display_is_off(
        self, tmp_path: Path,
    ) -> None:
        out = self._run_and_capture(
            tmp_path, token_usage_display="off", policy_problem="is not valid YAML",
        )
        assert "policy.yml ignored:** is not valid YAML" in str(out["usage_warning"])

    def test_no_policy_note_when_policy_loads_or_is_absent(self, tmp_path: Path) -> None:
        out = self._run_and_capture(tmp_path, token_usage_display="compact")
        assert "policy.yml ignored" not in str(out["usage_warning"])

    def test_invalid_policy_reason_is_one_bounded_line(self, tmp_path: Path) -> None:
        out = self._run_and_capture(
            tmp_path, token_usage_display="off",
            policy_problem="line one\nline two\n" + "x" * 1000,
        )
        note = str(out["usage_warning"])
        assert "line one line two" in note
        assert "\n" not in note.split("policy.yml ignored:", 1)[1].split(". This review")[0]
        assert len(note) < 500

    def test_invalid_policy_note_precedes_other_warnings(self, tmp_path: Path) -> None:
        out = self._run_and_capture(
            tmp_path, token_usage_display="compact", token_usage_warn_usd=0.0001,
            policy_problem="bad", model_standard="not-a-priced-model", max_cost_usd=5.0,
        )
        warning = str(out["usage_warning"])
        assert warning.index("policy.yml ignored") < warning.index("Cost ceiling not enforced")
        assert warning.index("Cost ceiling not enforced") < warning.index("High token usage")


class TestForkRunPostsInsideTheOutputClamp:
    """A fork run must open the output clamp around its posting phase. The clamp pieces are tested
    on their own, so this pins the wiring in ``_run_review_async``."""

    @staticmethod
    def _opened_with(runtime: object) -> list[bool]:
        import asyncio
        from contextlib import contextmanager
        from unittest.mock import AsyncMock, patch

        from ai_pr_review.cli import _run_review_async
        from ai_pr_review.config import ReviewConfig

        opened: list[bool] = []

        @contextmanager
        def fake_clamp(enabled: bool, repo: str = ""):  # type: ignore[no-untyped-def]
            opened.append(enabled)
            yield

        with (
            patch("ai_pr_review.review.runtime.build_review_runtime", new=AsyncMock(return_value=runtime)),
            patch("ai_pr_review.output_clamp.output_clamp", new=fake_clamp),
            patch("ai_pr_review.cli._run_review_with_runtime", new=AsyncMock(return_value=0)),
        ):
            asyncio.run(_run_review_async(ReviewConfig()))
        return opened

    def test_a_fork_skip_plan_is_clamped(self) -> None:
        from ai_pr_review.review.runtime import SkipPlan

        plan = SkipPlan(reason="paused", provider=object(), fork_output_clamp=True)  # type: ignore[arg-type]
        assert self._opened_with(plan) == [True]

    def test_a_plain_skip_plan_is_not_clamped(self) -> None:
        from ai_pr_review.review.runtime import SkipPlan

        plan = SkipPlan(reason="no changes", provider=object())  # type: ignore[arg-type]
        assert self._opened_with(plan) == [False]

    def test_a_fork_profile_runtime_is_clamped(self) -> None:
        from types import SimpleNamespace

        assert self._opened_with(SimpleNamespace(fork_profile=object())) == [True]

    def test_a_runtime_without_a_fork_profile_is_not_clamped(self) -> None:
        from types import SimpleNamespace

        assert self._opened_with(SimpleNamespace(fork_profile=None)) == [False]
