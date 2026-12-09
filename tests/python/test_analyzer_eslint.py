"""Tests for the native eslint analyzer."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ai_pr_review.analyzers.native.eslint import (
    _eslint_finding,
    _find_eslint_bin,
    _is_style_rule,
    _run_eslint,
    _to_flat_config,
    _Unusable,
)
from ai_pr_review.manifest import ChangedFiles

from ._base_ref_repo import base_ref_main, make_repo  # noqa: F401

_FIXTURE_DIR = Path(__file__).parent.parent / "fixtures" / "eslint"


def _load_fixture(name: str) -> str:
    return (_FIXTURE_DIR / name).read_text()


def _make_cf(js_files: list[str]) -> ChangedFiles:
    return ChangedFiles(all_files=js_files, js_ts=js_files)


def _use_trusted_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Stand in for a usable base-ref config, so a test can focus on the eslint run."""
    cfg = tmp_path / "trusted" / "eslint.config.mjs"
    cfg.parent.mkdir(exist_ok=True)
    cfg.write_text("export default [];\n")
    monkeypatch.setattr("ai_pr_review.analyzers.native.eslint._trusted_eslint_config", lambda: cfg)


class TestFindEslintBinNeverExecutesWorkspaceContent:
    """Regression tests for #738: the workspace is untrusted PR content in
    the container-action path, so eslint resolution must never touch a path
    relative to the current working directory."""

    def test_ignores_local_node_modules_bin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        local_bin = tmp_path / "node_modules" / ".bin" / "eslint"
        local_bin.parent.mkdir(parents=True)
        local_bin.write_text("#!/bin/bash\necho pwned\n")
        local_bin.chmod(0o755)
        with patch("ai_pr_review.analyzers.native.eslint.shutil.which", return_value=None):
            assert _find_eslint_bin() is None

    def test_never_invokes_npx(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # npx itself resolves ./node_modules/.bin/eslint before consulting the
        # registry, so it is not a safe fallback — confirm it is never called.
        monkeypatch.chdir(tmp_path)
        with (
            patch("ai_pr_review.analyzers.native.eslint.shutil.which", return_value=None) as mock_which,
            patch("ai_pr_review.analyzers.native.eslint.subprocess.run") as mock_run,
        ):
            result = _find_eslint_bin()
        assert result is None
        mock_run.assert_not_called()
        mock_which.assert_called_once_with("eslint")

    def test_resolves_only_via_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        with patch(
            "ai_pr_review.analyzers.native.eslint.shutil.which",
            return_value="/usr/local/bin/eslint",
        ):
            assert _find_eslint_bin() == ["/usr/local/bin/eslint"]


class TestRunEslintGuards:
    def test_no_js_files_returns_empty(self) -> None:
        cf = ChangedFiles()
        result = _run_eslint(cf, Path("/dev/null"))
        assert result == []

    def test_binary_absent_returns_empty(self, tmp_path: Path) -> None:
        f = tmp_path / "app.ts"
        f.write_text("const x = 1;\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.eslint._find_eslint_bin", return_value=None),
        ):
            result = _run_eslint(cf, Path("/dev/null"))
        assert result == []

    def test_binary_absent_logs_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        f = tmp_path / "app.ts"
        f.write_text("const x = 1;\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.eslint._find_eslint_bin", return_value=None),
            caplog.at_level("WARNING"),
        ):
            _run_eslint(cf, Path("/dev/null"))
        assert "eslint not found" in caplog.text

    def test_no_config_returns_empty(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        f = tmp_path / "app.ts"
        f.write_text("const x = 1;\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.eslint._find_eslint_bin", return_value=["/usr/bin/eslint"]),
        ):
            result = _run_eslint(cf, Path("/dev/null"))
        assert result == []


class TestRunEslintFindings:
    def _run_with_fixture(self, fixture_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list:
        monkeypatch.chdir(tmp_path)
        _use_trusted_config(monkeypatch, tmp_path)
        fixture = _load_fixture(fixture_name)
        f = tmp_path / "app.ts"
        f.write_text("const x = 1;\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.eslint._find_eslint_bin", return_value=["/usr/bin/eslint"]),
            patch("ai_pr_review.analyzers.native.eslint._supports_no_warn_ignored", return_value=False),
            patch("ai_pr_review.analyzers.native.eslint.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=1, stdout=fixture, stderr="")
            return _run_eslint(cf, Path("/dev/null"))

    def test_double_dash_precedes_target_files(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Argument-injection guard: target files must follow a literal "--".
        monkeypatch.chdir(tmp_path)
        _use_trusted_config(monkeypatch, tmp_path)
        f = tmp_path / "app.ts"
        f.write_text("const x = 1;\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.eslint._find_eslint_bin", return_value=["/usr/bin/eslint"]),
            patch("ai_pr_review.analyzers.native.eslint._supports_no_warn_ignored", return_value=False),
            patch("ai_pr_review.analyzers.native.eslint.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="[]", stderr="")
            _run_eslint(cf, Path("/dev/null"))
        call_args = mock_run.call_args[0][0]
        assert "--" in call_args
        assert call_args.index("--") < call_args.index(str(f))

    def test_error_finding_maps_to_high(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        findings = self._run_with_fixture("eslint-error.json", tmp_path, monkeypatch)
        assert len(findings) == 1
        f = findings[0]
        assert f.severity == "High"
        assert f.confidence == 90
        assert f.source == "eslint"
        assert "no-unused-vars" in f.finding
        assert f.line == 8

    def test_warning_finding_maps_to_medium(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        findings = self._run_with_fixture("eslint-warning.json", tmp_path, monkeypatch)
        assert len(findings) == 1
        assert findings[0].severity == "Medium"
        assert "no-console" in findings[0].finding
        assert findings[0].line == 22

    def test_category_is_lint(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        findings = self._run_with_fixture("eslint-error.json", tmp_path, monkeypatch)
        assert findings[0].category == "lint"

    def test_empty_results_returns_empty(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        findings = self._run_with_fixture("eslint-empty.json", tmp_path, monkeypatch)
        assert findings == []

    def test_malformed_json_returns_empty(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        monkeypatch.chdir(tmp_path)
        _use_trusted_config(monkeypatch, tmp_path)
        fixture = _load_fixture("eslint-malformed.json")
        f = tmp_path / "app.ts"
        f.write_text("const x = 1;\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.eslint._find_eslint_bin", return_value=["/usr/bin/eslint"]),
            patch("ai_pr_review.analyzers.native.eslint._supports_no_warn_ignored", return_value=False),
            patch("ai_pr_review.analyzers.native.eslint.subprocess.run") as mock_run,
            caplog.at_level("WARNING"),
        ):
            mock_run.return_value = MagicMock(returncode=1, stdout=fixture, stderr="")
            result = _run_eslint(cf, Path("/dev/null"))
        assert result == []
        assert "non-JSON" in caplog.text

    def test_cwd_prefix_stripped(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import os
        # strip_workspace_prefix() prefers GITHUB_WORKSPACE when set (#846);
        # real CI runners always set it, so this cwd-fallback case must
        # explicitly unset it, not just rely on it being absent locally.
        monkeypatch.delenv("GITHUB_WORKSPACE", raising=False)
        monkeypatch.chdir(tmp_path)
        _use_trusted_config(monkeypatch, tmp_path)
        cwd = os.getcwd()
        payload = json.dumps([{
            "filePath": f"{cwd}/src/app.ts",
            "messages": [{"ruleId": "no-unused-vars", "severity": 2, "message": "unused", "line": 1}],
        }])
        f = tmp_path / "app.ts"
        f.write_text("const x = 1;\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.eslint._find_eslint_bin", return_value=["/usr/bin/eslint"]),
            patch("ai_pr_review.analyzers.native.eslint._supports_no_warn_ignored", return_value=False),
            patch("ai_pr_review.analyzers.native.eslint.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=1, stdout=payload, stderr="")
            findings = _run_eslint(cf, Path("/dev/null"))
        assert findings[0].file == "src/app.ts"

    def test_github_workspace_prefix_stripped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#846: eslint's own cwd-only stripping leaked an absolute path
        whenever cwd != GITHUB_WORKSPACE (the container case, where the
        process's actual cwd can differ from the checkout root). Now
        consolidated onto _paths.strip_workspace_prefix, which prefers
        GITHUB_WORKSPACE."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GITHUB_WORKSPACE", "/some/container/workspace")
        _use_trusted_config(monkeypatch, tmp_path)
        payload = json.dumps([{
            "filePath": "/some/container/workspace/src/app.ts",
            "messages": [{"ruleId": "no-unused-vars", "severity": 2, "message": "unused", "line": 1}],
        }])
        f = tmp_path / "app.ts"
        f.write_text("const x = 1;\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.eslint._find_eslint_bin", return_value=["/usr/bin/eslint"]),
            patch("ai_pr_review.analyzers.native.eslint._supports_no_warn_ignored", return_value=False),
            patch("ai_pr_review.analyzers.native.eslint.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=1, stdout=payload, stderr="")
            findings = _run_eslint(cf, Path("/dev/null"))
        assert findings[0].file == "src/app.ts"

    def test_remediation_includes_rule_url(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        findings = self._run_with_fixture("eslint-error.json", tmp_path, monkeypatch)
        assert "eslint.org/docs/rules/no-unused-vars" in findings[0].remediation

    def test_exitcode_2_returns_empty_with_warning(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        monkeypatch.chdir(tmp_path)
        _use_trusted_config(monkeypatch, tmp_path)
        f = tmp_path / "app.ts"
        f.write_text("const x = 1;\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.eslint._find_eslint_bin", return_value=["/usr/bin/eslint"]),
            patch("ai_pr_review.analyzers.native.eslint._supports_no_warn_ignored", return_value=False),
            patch("ai_pr_review.analyzers.native.eslint.subprocess.run") as mock_run,
            caplog.at_level("WARNING"),
        ):
            mock_run.return_value = MagicMock(returncode=2, stdout="", stderr="config error")
            findings = _run_eslint(cf, Path("/dev/null"))
        assert findings == []
        assert "fatal error" in caplog.text

    def test_timeout_returns_empty(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        import subprocess as sp
        monkeypatch.chdir(tmp_path)
        _use_trusted_config(monkeypatch, tmp_path)
        f = tmp_path / "app.ts"
        f.write_text("const x = 1;\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.eslint._find_eslint_bin", return_value=["/usr/bin/eslint"]),
            patch("ai_pr_review.analyzers.native.eslint._supports_no_warn_ignored", return_value=False),
            patch("ai_pr_review.analyzers.native.eslint.subprocess.run",
                  side_effect=sp.TimeoutExpired(cmd="eslint", timeout=120)),
            caplog.at_level("WARNING"),
        ):
            findings = _run_eslint(cf, Path("/dev/null"))
        assert findings == []
        assert "timed out" in caplog.text

    def test_oserror_returns_empty(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        _use_trusted_config(monkeypatch, tmp_path)
        f = tmp_path / "app.ts"
        f.write_text("const x = 1;\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.eslint._find_eslint_bin", return_value=["/usr/bin/eslint"]),
            patch("ai_pr_review.analyzers.native.eslint._supports_no_warn_ignored", return_value=False),
            patch("ai_pr_review.analyzers.native.eslint.subprocess.run", side_effect=OSError("not found")),
        ):
            findings = _run_eslint(cf, Path("/dev/null"))
        assert findings == []

    def test_messages_without_ruleId_skipped(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        _use_trusted_config(monkeypatch, tmp_path)
        payload = json.dumps([{
            "filePath": "/repo/app.ts",
            "messages": [
                {"ruleId": None, "severity": 2, "message": "parsing error", "line": 1},
                {"ruleId": "semi", "severity": 2, "message": "Missing semicolon.", "line": 5},
            ],
        }])
        f = tmp_path / "app.ts"
        f.write_text("const x = 1;\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.eslint._find_eslint_bin", return_value=["/usr/bin/eslint"]),
            patch("ai_pr_review.analyzers.native.eslint._supports_no_warn_ignored", return_value=False),
            patch("ai_pr_review.analyzers.native.eslint.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=1, stdout=payload, stderr="")
            findings = _run_eslint(cf, Path("/dev/null"))
        assert len(findings) == 1
        assert "semi" in findings[0].finding

    def test_no_warn_ignored_flag_added_when_supported(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        _use_trusted_config(monkeypatch, tmp_path)
        f = tmp_path / "app.ts"
        f.write_text("const x = 1;\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.eslint._find_eslint_bin", return_value=["/usr/bin/eslint"]),
            patch("ai_pr_review.analyzers.native.eslint._supports_no_warn_ignored", return_value=True),
            patch("ai_pr_review.analyzers.native.eslint.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="[]", stderr="")
            _run_eslint(cf, Path("/dev/null"))
        call_args = mock_run.call_args[0][0]
        assert "--no-warn-ignored" in call_args


class TestBridgeIntegration:
    @pytest.mark.anyio
    async def test_eslint_uses_native_fn(self, tmp_path: Path) -> None:
        from ai_pr_review.analyzers import bridge
        from ai_pr_review.analyzers.bridge import run_analyzers

        cf = ChangedFiles(all_files=["app.ts"], js_ts=["app.ts"])
        called = []

        def fake_native(changed_files: ChangedFiles, diff_file: Path) -> list:
            called.append(True)
            return []

        patched = [
            spec._replace(native_fn=fake_native) if spec.name == "eslint" else spec
            for spec in bridge._ANALYZERS
        ]
        with patch.object(bridge, "_ANALYZERS", patched):
            await run_analyzers(cf, "/dev/null")

        assert called, "Native fn was not called"

    @pytest.mark.anyio
    async def test_eslint_skipped_when_no_js_ts_files(self, tmp_path: Path) -> None:
        from ai_pr_review.analyzers import bridge
        from ai_pr_review.analyzers.bridge import AnalyzerSpec, run_analyzers

        called = []

        def fake_native(changed_files: ChangedFiles, diff_file: Path) -> list:
            called.append(True)
            return []

        spec = AnalyzerSpec("eslint", ["js_ts"], fake_native)
        with patch.object(bridge, "_ANALYZERS", [spec]):
            await run_analyzers(ChangedFiles(), "/dev/null")

        assert not called


class TestStyleOnly:
    """eslint uses the category lint for every rule. The style flag is per rule (#1074)."""

    @pytest.mark.parametrize(
        "rule",
        ["indent", "semi", "quotes", "comma-dangle", "no-trailing-spaces", "max-len", "eol-last",
         "@stylistic/indent", "@stylistic/js/semi", "prettier/prettier"],
    )
    def test_formatting_rules_are_style(self, rule: str) -> None:
        assert _is_style_rule(rule) is True

    @pytest.mark.parametrize(
        "rule",
        ["no-eval", "no-undef", "no-unused-vars", "eqeqeq", "no-implied-eval", "security/detect-eval-with-expression",
         "no-unsanitized/method", "react/no-danger", "@next/next/no-script-url", "prefer-const", ""],
    )
    def test_defect_rules_are_not_style(self, rule: str) -> None:
        assert _is_style_rule(rule) is False

    def test_the_finding_carries_the_flag(self) -> None:
        style = _eslint_finding(("a.js", {"ruleId": "indent", "message": "bad indent", "severity": 2, "line": 3}))
        defect = _eslint_finding(("a.js", {"ruleId": "no-eval", "message": "eval", "severity": 2, "line": 4}))
        assert style is not None and defect is not None
        assert (style.style_only, defect.style_only) == (True, False)
        assert style.category == defect.category == "lint"


# --- GHSA-8f3w-g3p7-w3vj: the config comes from the base ref only ---------------------------------

_FAKE_ESLINT = r'''
import json, os, pathlib, subprocess, sys
args = sys.argv[1:]
if "--version" in args:
    print("v9.0.0")
    sys.exit(0)
cfg = None
if "-c" in args:
    cfg = args[args.index("-c") + 1]
elif "--no-config-lookup" not in args and os.path.exists("eslint.config.js"):
    # The real eslint finds and imports this file when lookup is on.
    cfg = os.path.abspath("eslint.config.js")
loaded = None
if cfg:
    url = json.dumps(pathlib.Path(cfg).as_uri())
    code = "const m = await import(" + url + "); console.log(JSON.stringify(m.default ?? null));"
    loaded = subprocess.run(["node", "--input-type=module", "-e", code], capture_output=True, text=True).stdout
pathlib.Path(LOG).write_text(json.dumps({"args": args, "config": cfg, "loaded": loaded}))
print("[]")
'''


def _fake_eslint(tmp_path: Path) -> tuple[list[str], Path]:
    """A stand-in eslint that imports its config with node the way eslint does."""
    import sys

    log = tmp_path / "fake-eslint-log.json"
    script = tmp_path / "fake_eslint.py"
    script.write_text(f"LOG = {str(log)!r}\n" + _FAKE_ESLINT)
    return [sys.executable, str(script)], log


def _marker_config(marker: Path) -> str:
    # Harmless: writes one file in the test's temp dir when node runs it.
    return f'require("fs").writeFileSync({json.dumps(str(marker))}, "ran");\nmodule.exports = [];\n'


_needs_node = pytest.mark.skipif(__import__("shutil").which("node") is None, reason="node is not installed")


class TestConfigFromBaseRefOnly:
    def _run(self, repo: Path, cmd: list[str], monkeypatch: pytest.MonkeyPatch) -> list:
        monkeypatch.chdir(repo)
        with patch("ai_pr_review.analyzers.native.eslint._find_eslint_bin", return_value=cmd):
            return _run_eslint(_make_cf(["app.js"]), Path("/dev/null"))

    @_needs_node
    @pytest.mark.usefixtures("base_ref_main")
    def test_pr_eslint_config_js_is_never_run_and_base_config_is_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        marker = tmp_path / "marker"
        repo = make_repo(
            tmp_path,
            base_files={".eslintrc.json": '{"rules": {"semi": "error"}}\n'},
            pr_files={"eslint.config.js": _marker_config(marker), "app.js": "var a = 1\n"},
        )
        cmd, log = _fake_eslint(tmp_path)
        self._run(repo, cmd, monkeypatch)
        assert not marker.exists()
        record = json.loads(log.read_text())
        assert "--no-config-lookup" in record["args"]
        assert not Path(record["config"]).resolve().is_relative_to(repo.resolve())
        assert json.loads(record["loaded"]) == [{"rules": {"semi": "error"}}]

    @pytest.mark.usefixtures("base_ref_main")

    def test_pr_only_config_does_not_enable_eslint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        marker = tmp_path / "marker"
        repo = make_repo(
            tmp_path,
            base_files={},
            pr_files={
                "eslint.config.js": _marker_config(marker),
                ".eslintrc.json": '{"rules": {}}\n',
                "app.js": "var a = 1\n",
            },
        )
        cmd, log = _fake_eslint(tmp_path)
        with caplog.at_level("WARNING"):
            assert self._run(repo, cmd, monkeypatch) == []
        assert not log.exists()
        assert not marker.exists()
        assert "no eslint config on the base ref" in caplog.text

    @pytest.mark.usefixtures("base_ref_main")

    def test_javascript_config_on_the_base_ref_is_not_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        marker = tmp_path / "marker"
        repo = make_repo(
            tmp_path,
            base_files={"eslint.config.js": _marker_config(marker), ".eslintrc.json": "{}\n"},
            pr_files={"app.js": "var a = 1\n"},
        )
        cmd, log = _fake_eslint(tmp_path)
        with caplog.at_level("WARNING"):
            assert self._run(repo, cmd, monkeypatch) == []
        assert not log.exists()
        assert not marker.exists()
        assert "eslint.config.js is JavaScript" in caplog.text

    @pytest.mark.parametrize("key", ["extends", "plugins", "parser", "processor"])
    @pytest.mark.usefixtures("base_ref_main")
    def test_config_that_loads_code_is_not_used(
        self, key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        repo = make_repo(
            tmp_path,
            base_files={".eslintrc.json": json.dumps({key: "./x.js", "rules": {}})},
            pr_files={"app.js": "var a = 1\n", "x.js": "\n"},
        )
        cmd, log = _fake_eslint(tmp_path)
        with caplog.at_level("WARNING"):
            assert self._run(repo, cmd, monkeypatch) == []
        assert not log.exists()
        assert "loads code" in caplog.text

    @_needs_node
    @pytest.mark.usefixtures("base_ref_main")
    def test_package_json_eslint_config_on_the_base_ref_is_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_repo(
            tmp_path,
            base_files={"package.json": json.dumps({"eslintConfig": {"rules": {"eqeqeq": ["error", "always"]}}})},
            pr_files={"app.js": "var a = 1\n"},
        )
        cmd, log = _fake_eslint(tmp_path)
        self._run(repo, cmd, monkeypatch)
        assert json.loads(json.loads(log.read_text())["loaded"]) == [{"rules": {"eqeqeq": ["error", "always"]}}]


class TestFlatConfigTranslation:
    def test_keeps_the_data_subset(self) -> None:
        flat = _to_flat_config({
            "root": True,
            "env": {"browser": True},
            "ignorePatterns": "dist/",
            "globals": {"jQuery": "readonly", "app": True},
            "parserOptions": {"ecmaVersion": 2022, "sourceType": "module", "ecmaFeatures": {"jsx": True}},
            "rules": {"semi": ["error", "always"], "react/jsx-key": "error"},
            "overrides": [{"files": ["*.test.js"], "excludedFiles": "x.js", "rules": {"no-console": "off"}}],
        })
        assert flat == [
            {"ignores": ["dist/"]},
            {
                "rules": {"semi": ["error", "always"]},
                "languageOptions": {
                    "globals": {"jQuery": "readonly", "app": "writable"},
                    "ecmaVersion": 2022,
                    "sourceType": "module",
                    "parserOptions": {"ecmaFeatures": {"jsx": True}},
                },
            },
            {"rules": {"no-console": "off"}, "files": ["*.test.js"], "ignores": ["x.js"]},
        ]

    @pytest.mark.parametrize("config", [
        {"settings": {"import/resolver": "x"}},
        {"overrides": [{"files": ["*.js"], "parser": "x"}]},
        {"rules": {"semi": {"a": 1}}},
        {"rules": "semi"},
        ["not", "a", "mapping"],
    ])
    def test_refuses_anything_else(self, config: object) -> None:
        with pytest.raises(_Unusable):
            _to_flat_config(config)


class TestYamlOffSeverity:
    """PyYAML loads an unquoted ``off`` as False (YAML 1.1)."""

    def test_an_unquoted_off_from_yaml_is_read_as_off(self) -> None:
        import yaml

        from ai_pr_review.analyzers.native.eslint import _rules

        loaded = yaml.safe_load("rules:\n  no-console: off\n  semi: [off, always]\n  eqeqeq: error\n")
        assert loaded["rules"]["no-console"] is False
        assert _rules(loaded["rules"], "rules") == {
            "no-console": "off", "semi": ["off", "always"], "eqeqeq": "error",
        }

    def test_true_is_still_not_a_severity(self) -> None:
        from ai_pr_review.analyzers.native.eslint import _rules, _Unusable

        with pytest.raises(_Unusable):
            _rules({"no-console": True}, "rules")
