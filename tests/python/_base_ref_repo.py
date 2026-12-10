"""A real git repo with a base ref, for the analyzer config tests (GHSA-8f3w-g3p7-w3vj).

``make_repo`` commits *base_files* and pushes them to a bare remote, so they
exist at ``refs/remotes/origin/main``, the way a CI checkout sets it up. It
then writes *pr_files* in the working tree only. Those files stand in for the
pull request's own changes. The caller changes into the returned directory.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

from ai_pr_review.analyzers.native import _base_config


def _git(cwd: Path, *args: str) -> None:
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(cwd), "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=env)


def make_repo(tmp_path: Path, base_files: Mapping[str, str], pr_files: Mapping[str, str] | None = None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("base\n")
    for name, text in base_files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "fetch", "-q", "origin")
    for name, text in (pr_files or {}).items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return repo


@pytest.fixture
def base_ref_main() -> Iterator[None]:
    """Set the run-wide base ref to ``main`` for one test."""
    _base_config.configure_base_ref("main")
    yield
    _base_config.configure_base_ref("")
