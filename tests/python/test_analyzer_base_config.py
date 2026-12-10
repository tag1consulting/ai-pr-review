"""Reading analyzer config from the base ref (GHSA-8f3w-g3p7-w3vj)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ai_pr_review.analyzers.native import _base_config

from ._base_ref_repo import _git, base_ref_main, make_repo  # noqa: F401


@pytest.mark.usefixtures("base_ref_main")


def test_reads_the_base_ref_and_not_the_working_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, {"cfg.yml": "base\n", "dir/a.yml": "a\n"}, {"cfg.yml": "pr\n", "dir/b.yml": "b\n"})
    monkeypatch.chdir(repo)
    assert _base_config.read_base_file("cfg.yml") == "base\n"
    assert _base_config.list_base_dir("dir") == ["a.yml"]
    assert _base_config.read_base_file("dir/b.yml") is None


@pytest.mark.usefixtures("base_ref_main")
def test_a_local_branch_named_like_the_remote_ref_does_not_shadow_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GHSA-7qgj: git resolves a bare ``origin/main`` to ``refs/heads/origin/main``
    first, so a PR branch with that name would swap in its own config."""
    repo = make_repo(tmp_path, {"cfg.yml": "base\n", "dir/a.yml": "a\n"})
    monkeypatch.chdir(repo)
    _git(repo, "checkout", "-q", "-b", "origin/main")
    (repo / "cfg.yml").write_text("attacker\n")
    (repo / "dir" / "evil.yml").write_text("evil\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "look-alike local branch")
    _git(repo, "checkout", "-q", "main")
    assert _base_config.read_base_file("cfg.yml") == "base\n"
    assert _base_config.list_base_dir("dir") == ["a.yml"]


def test_no_base_ref_reads_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_repo(tmp_path, {"cfg.yml": "base\n"})
    monkeypatch.chdir(repo)
    _base_config.configure_base_ref("")
    assert _base_config.read_base_file("cfg.yml") is None
    assert _base_config.list_base_dir(".") == []


@pytest.mark.usefixtures("base_ref_main")


def test_a_symlink_on_the_base_ref_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, {"real.yml": "x\n"})
    os.symlink("real.yml", repo / "link.yml")
    _git(repo, "add", "link.yml")
    _git(repo, "commit", "-q", "-m", "link")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "fetch", "-q", "origin")
    monkeypatch.chdir(repo)
    assert _base_config.read_base_file("link.yml") is None
    assert _base_config.list_base_dir(".") == ["README.md", "real.yml"]


@pytest.mark.usefixtures("base_ref_main")


def test_an_oversized_file_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, {"big.yml": "x" * (_base_config.MAX_CONFIG_BYTES + 1)})
    monkeypatch.chdir(repo)
    assert _base_config.read_base_file("big.yml") is None


def test_materialize_writes_outside_the_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    path = _base_config.materialize("t", "c.yml", "data\n")
    assert path.read_text() == "data\n"
    assert not path.resolve().is_relative_to(tmp_path.resolve())


def test_a_missing_base_ref_warns_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo = make_repo(tmp_path, {"cfg.yml": "x\n"})
    monkeypatch.chdir(repo)
    _base_config.configure_base_ref("no-such-branch")
    with caplog.at_level("WARNING"):
        assert _base_config.read_base_file("cfg.yml") is None
        assert _base_config.read_base_file("other.yml") is None
    assert caplog.text.count("could not list") == 1
