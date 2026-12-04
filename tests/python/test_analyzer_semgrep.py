"""Tests for the native semgrep analyzer."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ai_pr_review.analyzers.native.semgrep import _resolve_config, _run_semgrep
from ai_pr_review.manifest import ChangedFiles

from ._base_ref_repo import base_ref_main, make_repo  # noqa: F401

_FIXTURE_DIR = Path(__file__).parent.parent / "fixtures" / "semgrep"


def _load_fixture(name: str) -> str:
    return (_FIXTURE_DIR / name).read_text()


def _make_cf(files: list[str]) -> ChangedFiles:
    return ChangedFiles(all_files=files)


class TestResolveConfig:
    def test_semgrep_rules_env_var(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SEMGREP_RULES", "p/ci")
        monkeypatch.chdir(tmp_path)
        assert _resolve_config() == ["--config", "p/ci"]

    # GHSA-8f3w-g3p7-w3vj: rules come from the base ref, never from the pull request tree.
    _BASE_RULE = "rules:\n  - id: base-rule\n    languages: [generic]\n    severity: ERROR\n    message: base\n    pattern: x\n"
    _PR_RULE = "rules:\n  - id: pr-rule\n    languages: [generic]\n    severity: ERROR\n    message: pr\n    pattern: y\n"

    @staticmethod
    def _config_texts(args: list[str], repo: Path) -> list[str]:
        paths = [Path(a) for a in args[1::2]]
        assert all(a == "--config" for a in args[0::2])
        assert all(not p.resolve().is_relative_to(repo.resolve()) for p in paths)
        return [p.read_text() for p in paths]

    @pytest.mark.usefixtures("base_ref_main")
    def test_pr_rule_files_are_not_used(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SEMGREP_RULES", raising=False)
        repo = make_repo(tmp_path, {}, {".semgrep/rules.yml": self._PR_RULE, "semgrep.yml": self._PR_RULE})
        monkeypatch.chdir(repo)
        assert _resolve_config() == ["--config=auto"]

    @pytest.mark.usefixtures("base_ref_main")
    def test_semgrep_dir_on_the_base_ref(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SEMGREP_RULES", raising=False)
        repo = make_repo(
            tmp_path,
            {".semgrep/rules.yml": self._BASE_RULE, ".semgrep/notes.txt": "x\n"},
            {".semgrep/rules.yml": self._PR_RULE, ".semgrep/extra.yml": self._PR_RULE},
        )
        monkeypatch.chdir(repo)
        assert self._config_texts(_resolve_config(), repo) == [self._BASE_RULE]

    @pytest.mark.usefixtures("base_ref_main")
    def test_semgrep_yml_on_the_base_ref(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SEMGREP_RULES", raising=False)
        repo = make_repo(tmp_path, {"semgrep.yml": self._BASE_RULE}, {"semgrep.yml": self._PR_RULE})
        monkeypatch.chdir(repo)
        assert self._config_texts(_resolve_config(), repo) == [self._BASE_RULE]

    def test_auto_fallback(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("SEMGREP_RULES", raising=False)
        assert _resolve_config() == ["--config=auto"]

    def test_env_var_takes_priority_over_semgrep_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("SEMGREP_RULES", "p/security-audit")
        semgrep_dir = tmp_path / ".semgrep"
        semgrep_dir.mkdir()
        (semgrep_dir / "rules.yml").write_text("rules: []\n")
        assert _resolve_config() == ["--config", "p/security-audit"]


class TestRunSemgrep:
    def test_no_files_returns_empty(self) -> None:
        cf = ChangedFiles()
        result = _run_semgrep(cf, Path("/dev/null"))
        assert result == []

    def test_binary_absent_returns_empty(self, tmp_path: Path) -> None:
        f = tmp_path / "app.py"
        f.write_text("x = 1\n")
        cf = _make_cf([str(f)])
        with patch("ai_pr_review.analyzers.native.semgrep.shutil.which", return_value=None):
            result = _run_semgrep(cf, Path("/dev/null"))
        assert result == []

    def test_binary_absent_logs_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        f = tmp_path / "app.py"
        f.write_text("x = 1\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.semgrep.shutil.which", return_value=None),
            caplog.at_level("WARNING"),
        ):
            _run_semgrep(cf, Path("/dev/null"))
        assert "semgrep not found" in caplog.text


class TestRunSemgrepFindings:
    def _run_with_fixture(self, fixture_name: str, tmp_path: Path) -> list:
        fixture = _load_fixture(fixture_name)
        f = tmp_path / "app.py"
        f.write_text("x = 1\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.semgrep.shutil.which", return_value="/usr/bin/semgrep"),
            patch("ai_pr_review.analyzers.native.semgrep._resolve_config", return_value=["--config=auto"]),
            patch("ai_pr_review.analyzers.native.semgrep.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout=fixture, stderr="")
            return _run_semgrep(cf, Path("/dev/null"))

    def test_warning_finding_maps_to_medium(self, tmp_path: Path) -> None:
        findings = self._run_with_fixture("semgrep-warning.json", tmp_path)
        assert len(findings) == 1
        f = findings[0]
        assert f.severity == "Medium"
        assert f.confidence == 90
        assert f.source == "semgrep"
        assert "python.lang.maintainability.useless-comparison" in f.finding
        assert f.line == 10

    def test_error_finding_maps_to_high(self, tmp_path: Path) -> None:
        findings = self._run_with_fixture("semgrep-error.json", tmp_path)
        assert len(findings) == 1
        assert findings[0].severity == "High"
        assert "subprocess-shell-true" in findings[0].finding

    def test_category_falls_back_to_other_when_unclassified(self, tmp_path: Path) -> None:
        # Neither fixture's check_id matches a _CHECK_ID_CATEGORY_HINTS fragment,
        # and neither carries a mappable metadata.category, so both fall through
        # to the "other" default.
        findings = self._run_with_fixture("semgrep-error.json", tmp_path)
        assert findings[0].category == "other"

    def _run_with_check_id(
        self, tmp_path: Path, check_id: str, metadata: dict | None = None
    ) -> list:
        payload = json.dumps({
            "results": [{
                "check_id": check_id,
                "path": "app/db.py", "start": {"line": 7, "col": 1}, "end": {"line": 7, "col": 20},
                "extra": {"severity": "ERROR", "message": "finding", "metadata": metadata or {}},
            }],
            "errors": [],
        })
        f = tmp_path / "app.py"
        f.write_text("x = 1\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.semgrep.shutil.which", return_value="/usr/bin/semgrep"),
            patch("ai_pr_review.analyzers.native.semgrep._resolve_config", return_value=["--config=auto"]),
            patch("ai_pr_review.analyzers.native.semgrep.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout=payload, stderr="")
            return _run_semgrep(cf, Path("/dev/null"))

    def test_category_maps_sql_injection_check_id_to_injection(self, tmp_path: Path) -> None:
        findings = self._run_with_check_id(
            tmp_path, "python.lang.security.audit.sql-injection"
        )
        assert findings[0].category == "injection"

    def test_category_maps_metadata_correctness_to_lint(self, tmp_path: Path) -> None:
        findings = self._run_with_check_id(
            tmp_path, "python.lang.some-generic-rule", {"category": "correctness"}
        )
        assert findings[0].category == "lint"

    def test_category_maps_secret_check_id_to_secret(self, tmp_path: Path) -> None:
        findings = self._run_with_check_id(
            tmp_path, "generic.secrets.security.detected-private-key"
        )
        assert findings[0].category == "secret"

    def test_category_maps_authz_check_id_to_authz(self, tmp_path: Path) -> None:
        findings = self._run_with_check_id(
            tmp_path, "python.lang.security.audit.unauthenticated-endpoint"
        )
        assert findings[0].category == "authz"

    @pytest.mark.parametrize(
        ("check_id", "expected_category"),
        [
            ("generic.secrets.gitleaks.aws-access-key", "secret"),
            ("generic.secrets.security.hardcoded-credentials", "secret"),
            ("python.lang.security.audit.exposed-credentials", "secret"),
            ("python.django.security.audit.authorization-bypass", "authz"),
            ("java.lang.security.audit.authentication-bypass", "authz"),
            ("java.spring.security.audit.authn-bypass", "authz"),
            ("python.flask.security.unauthenticated-access", "authz"),
            ("python.flask.security.unauthorized-access", "authz"),
            ("kubernetes.security.excessive-privileges", "authz"),
            ("dockerfile.security.privileged-container", "authz"),
            ("python.lang.security.audit.oauth-token-leak", "authz"),
            ("spring.security.authz-check", "authz"),
        ],
    )
    def test_category_maps_inflected_secret_and_authz_forms(
        self, tmp_path: Path, check_id: str, expected_category: str
    ) -> None:
        """Regression for #585 follow-up: the delimiter-anchored 'secret' and
        'auth'/'privilege' fragments must still match the plural/inflected
        forms (secrets, credentials, authorization, authentication, authn,
        authz, oauth, unauthenticated, unauthorized, privileges, privileged)
        that real semgrep rule IDs conventionally use -- anchoring must not
        narrow these stems down to only their bare, undecorated form."""
        findings = self._run_with_check_id(tmp_path, check_id)
        assert findings[0].category == expected_category

    def test_category_author_metadata_does_not_false_positive_as_authz(
        self, tmp_path: Path
    ) -> None:
        """'auth' must not match as a prefix of unrelated words like 'author'
        -- confirms the fix doesn't reopen the substring false-positive class
        by over-widening the auth fragment."""
        findings = self._run_with_check_id(tmp_path, "python.lang.author-metadata-check")
        assert findings[0].category == "other"

    @pytest.mark.parametrize(
        "check_id",
        [
            "php.lang.security.exec-use.exec-use",
            "php.lang.security.unserialize-use.unserialize-use",
            "php.lang.security.system-use.system-use",
            "php.lang.security.backticks-use.backticks-use",
            "php.lang.security.eval-use.eval-use",
        ],
    )
    def test_category_maps_php_dangerous_function_rules_to_injection(
        self, tmp_path: Path, check_id: str
    ) -> None:
        """#1074: these PHP rules carry the function name, not the class name.
        They used to fall through to "other", the category that matches all."""
        findings = self._run_with_check_id(tmp_path, check_id, {"category": "security"})
        assert findings[0].category == "injection"

    @pytest.mark.parametrize(
        "check_id",
        [
            "go.lang.security.audit.crypto.use_of_weak_crypto.use-of-md5",
            "go.lang.security.audit.crypto.math_random.math-random-used",
            "python.lang.security.insecure-hash-algorithms-md5.insecure-hash-algorithm-md5",
            "javascript.lang.security.audit.weak-hash.sha1-hash",
        ],
    )
    def test_category_maps_weak_crypto_rules_to_crypto(self, tmp_path: Path, check_id: str) -> None:
        findings = self._run_with_check_id(tmp_path, check_id, {"category": "security"})
        assert findings[0].category == "crypto"

    def test_category_md5_needs_whole_token(self, tmp_path: Path) -> None:
        findings = self._run_with_check_id(tmp_path, "python.lang.md5ification-config")
        assert findings[0].category == "other"

    def test_finding_text_starts_with_the_rule_id(self, tmp_path: Path) -> None:
        """findings/scope.py reads the rule id from this prefix to roll up repeated
        rules (#1081). Change the format and the rollup stops working."""
        findings = self._run_with_check_id(tmp_path, "python.lang.security.audit.sql-injection")
        assert findings[0].finding.startswith("python.lang.security.audit.sql-injection: ")

    def test_category_exec_use_needs_whole_token(self, tmp_path: Path) -> None:
        findings = self._run_with_check_id(tmp_path, "python.lang.flexec-user-config")
        assert findings[0].category == "other"

    def test_category_secretary_does_not_false_positive_as_secret(
        self, tmp_path: Path
    ) -> None:
        findings = self._run_with_check_id(tmp_path, "python.lang.secretary-service-config")
        assert findings[0].category == "other"

    def test_category_maps_metadata_security_to_other(self, tmp_path: Path) -> None:
        findings = self._run_with_check_id(
            tmp_path, "python.lang.some-generic-rule", {"category": "security"}
        )
        assert findings[0].category == "other"

    def test_category_check_id_hint_wins_over_conflicting_metadata(self, tmp_path: Path) -> None:
        """A check_id fragment match must win even when metadata.category
        disagrees -- locks in the current lookup order (check_id first, then
        metadata fallback) against an accidental future reordering."""
        findings = self._run_with_check_id(
            tmp_path,
            "python.lang.security.audit.sql-injection",
            {"category": "correctness"},
        )
        assert findings[0].category == "injection"

    def test_category_sqlite_rule_does_not_false_positive_as_injection(self, tmp_path: Path) -> None:
        """Regression for #585: 'sqli' (intended for sql-injection rules) is a
        substring of 'sqlite', but a delimiter-bounded check_id like
        'python.lang.sqlite-config' must not match the 'sqli' hint fragment."""
        findings = self._run_with_check_id(tmp_path, "python.lang.sqlite-config")
        assert findings[0].category == "other"

    def test_empty_results_returns_empty(self, tmp_path: Path) -> None:
        findings = self._run_with_fixture("semgrep-empty.json", tmp_path)
        assert findings == []

    def test_malformed_json_returns_empty(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        fixture = _load_fixture("semgrep-malformed.json")
        f = tmp_path / "app.py"
        f.write_text("x = 1\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.semgrep.shutil.which", return_value="/usr/bin/semgrep"),
            patch("ai_pr_review.analyzers.native.semgrep._resolve_config", return_value=["--config=auto"]),
            patch("ai_pr_review.analyzers.native.semgrep.subprocess.run") as mock_run,
            caplog.at_level("WARNING"),
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout=fixture, stderr="")
            findings = _run_semgrep(cf, Path("/dev/null"))
        assert findings == []
        assert "non-JSON" in caplog.text

    def test_reference_present_in_remediation(self, tmp_path: Path) -> None:
        findings = self._run_with_fixture("semgrep-error.json", tmp_path)
        assert "https://semgrep.dev" in findings[0].remediation

    def test_no_reference_uses_check_id(self, tmp_path: Path) -> None:
        findings = self._run_with_fixture("semgrep-warning.json", tmp_path)
        assert "python.lang.maintainability.useless-comparison" in findings[0].remediation

    def test_info_severity_maps_to_low(self, tmp_path: Path) -> None:
        payload = json.dumps({
            "results": [{
                "check_id": "python.lang.style.info-check",
                "path": "a.py", "start": {"line": 1, "col": 1}, "end": {"line": 1, "col": 5},
                "extra": {"severity": "INFO", "message": "style note", "metadata": {}},
            }],
            "errors": [],
        })
        f = tmp_path / "a.py"
        f.write_text("x = 1\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.semgrep.shutil.which", return_value="/usr/bin/semgrep"),
            patch("ai_pr_review.analyzers.native.semgrep._resolve_config", return_value=["--config=auto"]),
            patch("ai_pr_review.analyzers.native.semgrep.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout=payload, stderr="")
            findings = _run_semgrep(cf, Path("/dev/null"))
        assert len(findings) == 1
        assert findings[0].severity == "Low"

    def test_empty_stdout_logs_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        f = tmp_path / "a.py"
        f.write_text("x = 1\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.semgrep.shutil.which", return_value="/usr/bin/semgrep"),
            patch("ai_pr_review.analyzers.native.semgrep._resolve_config", return_value=["--config=auto"]),
            patch("ai_pr_review.analyzers.native.semgrep.subprocess.run") as mock_run,
            caplog.at_level("WARNING"),
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="network error")
            findings = _run_semgrep(cf, Path("/dev/null"))
        assert findings == []
        assert "no output" in caplog.text

    def test_non_zero_non_one_returncode_skipped(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        f = tmp_path / "a.py"
        f.write_text("x = 1\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.semgrep.shutil.which", return_value="/usr/bin/semgrep"),
            patch("ai_pr_review.analyzers.native.semgrep._resolve_config", return_value=["--config=auto"]),
            patch("ai_pr_review.analyzers.native.semgrep.subprocess.run") as mock_run,
            caplog.at_level("WARNING"),
        ):
            mock_run.return_value = MagicMock(returncode=2, stdout="", stderr="fatal error")
            findings = _run_semgrep(cf, Path("/dev/null"))
        assert findings == []
        assert "exited 2" in caplog.text

    def test_timeout_returns_empty(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        import subprocess as sp
        f = tmp_path / "a.py"
        f.write_text("x = 1\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.semgrep.shutil.which", return_value="/usr/bin/semgrep"),
            patch("ai_pr_review.analyzers.native.semgrep._resolve_config", return_value=["--config=auto"]),
            patch("ai_pr_review.analyzers.native.semgrep.subprocess.run",
                  side_effect=sp.TimeoutExpired(cmd="semgrep", timeout=120)),
            caplog.at_level("WARNING"),
        ):
            findings = _run_semgrep(cf, Path("/dev/null"))
        assert findings == []
        assert "timed out" in caplog.text

    def test_oserror_returns_empty(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        f = tmp_path / "a.py"
        f.write_text("x = 1\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.semgrep.shutil.which", return_value="/usr/bin/semgrep"),
            patch("ai_pr_review.analyzers.native.semgrep._resolve_config", return_value=["--config=auto"]),
            patch("ai_pr_review.analyzers.native.semgrep.subprocess.run", side_effect=OSError("not found")),
            caplog.at_level("WARNING"),
        ):
            findings = _run_semgrep(cf, Path("/dev/null"))
        assert findings == []

    def test_non_dict_items_skipped(self, tmp_path: Path) -> None:
        payload = json.dumps({
            "results": [
                "not-a-dict",
                {"check_id": "rule.x", "path": "a.py", "start": {"line": 1, "col": 1},
                 "end": {"line": 1, "col": 5}, "extra": {"severity": "WARNING", "message": "x", "metadata": {}}},
            ],
            "errors": [],
        })
        f = tmp_path / "a.py"
        f.write_text("x = 1\n")
        cf = _make_cf([str(f)])
        with (
            patch("ai_pr_review.analyzers.native.semgrep.shutil.which", return_value="/usr/bin/semgrep"),
            patch("ai_pr_review.analyzers.native.semgrep._resolve_config", return_value=["--config=auto"]),
            patch("ai_pr_review.analyzers.native.semgrep.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout=payload, stderr="")
            findings = _run_semgrep(cf, Path("/dev/null"))
        assert len(findings) == 1


class TestBridgeIntegration:
    @pytest.mark.anyio
    async def test_semgrep_uses_native_fn(self, tmp_path: Path) -> None:
        from ai_pr_review.analyzers import bridge
        from ai_pr_review.analyzers.bridge import run_analyzers

        cf = ChangedFiles(all_files=["app.py"])
        called = []

        def fake_native(changed_files: ChangedFiles, diff_file: Path) -> list:
            called.append(True)
            return []

        patched = [
            spec._replace(native_fn=fake_native) if spec.name == "semgrep" else spec
            for spec in bridge._ANALYZERS
        ]
        with patch.object(bridge, "_ANALYZERS", patched):
            await run_analyzers(cf, "/dev/null")

        assert called, "Native fn was not called"


def test_symlinks_are_not_semgrep_targets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "real.py").write_text("x = 1\n")
    (tmp_path / "link.py").symlink_to("real.py")
    with (
        patch("ai_pr_review.analyzers.native.semgrep.shutil.which", return_value="/usr/bin/semgrep"),
        patch("ai_pr_review.analyzers.native.semgrep._resolve_config", return_value=["--config=auto"]),
        patch("ai_pr_review.analyzers.native.semgrep.subprocess.run") as mock_run,
    ):
        mock_run.return_value = MagicMock(returncode=0, stdout='{"results": []}', stderr="")
        _run_semgrep(_make_cf(["real.py", "link.py"]), Path("/dev/null"))
    argv = mock_run.call_args[0][0]
    assert argv[argv.index("--") + 1:] == ["real.py"]
