"""shellcheck, hadolint and kube-linter never read config from the pull request tree.

GHSA-8f3w-g3p7-w3vj: each tool gets its config by an explicit path or flags, built
from the base ref only. A config file in the working tree stands in for the PR.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ai_pr_review.analyzers.native import hadolint, kube_linter, shellcheck
from ai_pr_review.manifest import ChangedFiles

from ._base_ref_repo import base_ref_main, make_repo  # noqa: F401

_K8S = "apiVersion: v1\nkind: Pod\nmetadata:\n  name: p\n"


def _argv(module: Any, fn: Any, cf: ChangedFiles, repo: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Run one analyzer in *repo* and return the tool's argv. git still runs for the base-ref read."""
    monkeypatch.chdir(repo)
    real_run = subprocess.run
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        if argv[0] == "git":
            return real_run(argv, **kwargs)
        calls.append(list(argv))
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch.object(module.shutil, "which", return_value="/usr/bin/tool"),
        patch.object(module.subprocess, "run", side_effect=fake_run),
    ):
        fn(cf, repo / "diff.txt")
    return calls[-1]


def _config_text(argv: list[str], repo: Path) -> str:
    path = Path(argv[argv.index("--config") + 1])
    assert not path.resolve().is_relative_to(repo.resolve())
    return path.read_text()


# --- shellcheck ------------------------------------------------------------------------------------


@pytest.mark.usefixtures("base_ref_main")
def test_shellcheck_ignores_the_pr_shellcheckrc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_repo(tmp_path, {}, {".shellcheckrc": "disable=SC2086\n", "a.sh": "echo $x\n"})
    argv = _argv(shellcheck, shellcheck._run_shellcheck, ChangedFiles(shell=["a.sh"]), repo, monkeypatch)
    assert "--norc" in argv
    assert not any(a.startswith(("--exclude", "--enable", "--rcfile")) for a in argv)


@pytest.mark.usefixtures("base_ref_main")
def test_shellcheck_uses_the_base_shellcheckrc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rc = "# comment\ndisable=SC2086,1090\nenable=require-variable-braces\nshell=bash\nsource-path=/etc\n"
    repo = make_repo(tmp_path, {".shellcheckrc": rc}, {".shellcheckrc": "disable=SC2034\n", "a.sh": "echo\n"})
    argv = _argv(shellcheck, shellcheck._run_shellcheck, ChangedFiles(shell=["a.sh"]), repo, monkeypatch)
    flags = argv[1:argv.index("-f")]
    assert flags == ["--norc", "--exclude=SC2086,1090", "--enable=require-variable-braces", "--shell=bash"]


@pytest.mark.usefixtures("base_ref_main")
def test_shellcheck_drops_values_that_are_not_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_repo(tmp_path, {".shellcheckrc": "disable=SC2086 --rcfile=/x\nshell=zsh\n"}, {"a.sh": "echo\n"})
    argv = _argv(shellcheck, shellcheck._run_shellcheck, ChangedFiles(shell=["a.sh"]), repo, monkeypatch)
    assert argv[1:argv.index("-f")] == ["--norc"]


# --- hadolint --------------------------------------------------------------------------------------


@pytest.mark.usefixtures("base_ref_main")
def test_hadolint_ignores_the_pr_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_repo(tmp_path, {}, {".hadolint.yaml": "ignored: [DL3008]\n", "Dockerfile": "FROM x\n"})
    argv = _argv(hadolint, hadolint._run_hadolint, ChangedFiles(dockerfile=["Dockerfile"]), repo, monkeypatch)
    assert _config_text(argv, repo) == hadolint._DEFAULT_CONFIG


@pytest.mark.usefixtures("base_ref_main")
def test_hadolint_uses_the_base_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = "ignored: [DL3007]\n"
    repo = make_repo(tmp_path, {".hadolint.yml": base}, {".hadolint.yaml": "ignored: [DL3008]\n", "Dockerfile": "FROM x\n"})
    argv = _argv(hadolint, hadolint._run_hadolint, ChangedFiles(dockerfile=["Dockerfile"]), repo, monkeypatch)
    assert _config_text(argv, repo) == base


# --- kube-linter -----------------------------------------------------------------------------------


@pytest.mark.usefixtures("base_ref_main")
def test_kube_linter_ignores_the_pr_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_repo(tmp_path, {}, {".kube-linter.yaml": "checks:\n  doNotAutoAddDefaults: true\n", "pod.yaml": _K8S})
    argv = _argv(kube_linter, kube_linter._run_kube_linter, ChangedFiles(iac=["pod.yaml"]), repo, monkeypatch)
    assert _config_text(argv, repo) == kube_linter._DEFAULT_CONFIG


@pytest.mark.usefixtures("base_ref_main")
def test_kube_linter_uses_the_base_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = "checks:\n  exclude: [no-read-only-root-fs]\n"
    repo = make_repo(tmp_path, {".kube-linter.yaml": base}, {".kube-linter.yaml": "checks: {}\n", "pod.yaml": _K8S})
    argv = _argv(kube_linter, kube_linter._run_kube_linter, ChangedFiles(iac=["pod.yaml"]), repo, monkeypatch)
    assert _config_text(argv, repo) == base
