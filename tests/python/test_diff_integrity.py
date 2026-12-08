"""The reviewed diff must hold every change the PR makes (GHSA-7qgj-qpm8-2hfc).

Each test builds a small real git repo with one base commit and an
``refs/remotes/origin/main`` ref, then calls ``compute_diff`` on it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import anyio
import pytest

from ai_pr_review.diff import compute as compute_mod
from ai_pr_review.diff.compute import compute_diff
from ai_pr_review.orchestrate import OrchestrationConfig, run_review
from ai_pr_review.vcs.protocol import DiffContext
from tests.python.test_orchestrate import (
    _FakeProvider,
    _llm_call_factory,
    _make_dispatch_context,
)


class _Repo:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Tester")
        self.git("config", "commit.gpgSign", "false")

    def git(self, *args: str, input_text: str | None = None) -> str:
        r = subprocess.run(
            ["git", "-C", str(self.path), *args],
            capture_output=True,
            text=True,
            input=input_text,
        )
        assert r.returncode == 0, f"git {args} failed:\n{r.stderr}"
        return r.stdout.strip()

    def write(self, name: str, data: str | bytes) -> None:
        p = self.path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            p.write_bytes(data)
        else:
            p.write_text(data)

    def commit(self, msg: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", msg)
        return self.git("rev-parse", "HEAD")

    def set_origin_main(self, sha: str) -> None:
        self.git("update-ref", "refs/remotes/origin/main", sha)


@pytest.fixture()
def repo(tmp_path: Path) -> _Repo:
    r = _Repo(tmp_path / "repo")
    r.write("a.txt", "base\n")
    base = r.commit("base")
    r.set_origin_main(base)
    r.git("checkout", "-q", "-b", "feature")
    return r


def _diff(r: _Repo, head: str, **kw: object) -> compute_mod.DiffResult:
    return compute_diff("main", head, workspace=str(r.path), **kw)  # type: ignore[arg-type]


# --- merge commits ----------------------------------------------------------


def _merge_with_payload(r: _Repo, second_parent: str) -> str:
    """A merge commit whose own tree adds a file neither parent has."""
    r.write("payload.sh", "echo marker-payload\n")
    r.git("add", "payload.sh")
    tree = r.git("write-tree")
    first = r.git("rev-parse", "HEAD")
    merge = r.git(
        "commit-tree", "-p", first, "-p", second_parent, "-m", "merge", tree
    )
    r.git("reset", "-q", "--hard", merge)
    return merge


def test_merge_with_extra_changes_is_reviewed_in_full(repo: _Repo) -> None:
    """Advisory variant 1: second parent is a base commit, payload in the merge tree."""
    repo.write("a.txt", "base\nchange A\n")
    repo.commit("A")
    head = _merge_with_payload(repo, repo.git("rev-parse", "main"))

    for flag in (True, False):
        result = _diff(repo, head, ignore_merge_commits=flag)
        assert "payload.sh" in result.changed_files, flag
        assert "marker-payload" in result.diff_text, flag
    filtered = _diff(repo, head, ignore_merge_commits=True)
    assert filtered.fallback_reason != ""


def test_merge_with_extra_changes_after_real_upstream_merge(repo: _Repo) -> None:
    """A payload merge next to a real upstream merge is not dropped by the filter."""
    repo.write("a.txt", "base\nchange A\n")
    repo.commit("A")
    repo.git("checkout", "-q", "main")
    repo.write("up.txt", "upstream v2\n")
    up = repo.commit("upstream")
    repo.set_origin_main(up)
    repo.git("checkout", "-q", "feature")
    repo.git("merge", "-q", "--no-edit", "main")
    # A side branch merged into the PR, with a payload in the merge tree.
    side_base = repo.git("rev-parse", "HEAD")
    repo.git("checkout", "-q", "-b", "side")
    repo.write("side.txt", "side\n")
    side = repo.commit("side")
    repo.git("checkout", "-q", "feature")
    head = _merge_with_payload(repo, side)
    assert side_base != head

    result = _diff(repo, head, ignore_merge_commits=True)
    assert "payload.sh" in result.changed_files
    assert "marker-payload" in result.diff_text


def test_clean_upstream_merge_is_still_filtered(repo: _Repo) -> None:
    repo.write("a.txt", "base\nchange A\n")
    repo.commit("A")
    repo.git("checkout", "-q", "main")
    repo.write("up.txt", "upstream v2\n")
    up = repo.commit("upstream")
    repo.set_origin_main(up)
    repo.git("checkout", "-q", "feature")
    repo.git("merge", "-q", "--no-edit", "main")
    repo.write("b.txt", "dev B\n")
    head = repo.commit("B")

    result = _diff(repo, head, ignore_merge_commits=True)
    assert result.fallback_reason == ""
    assert "upstream v2" not in result.diff_text
    assert "up.txt" not in result.changed_files
    assert sorted(result.changed_files) == ["a.txt", "b.txt"]


# --- attributes and submodules ---------------------------------------------


@pytest.mark.parametrize(
    "attributes",
    ["* -diff\n", "* binary\n", "*.sh diff=hidden\n", "* -text -diff\n"],
)
def test_pr_gitattributes_cannot_hide_hunks(repo: _Repo, attributes: str) -> None:
    """Advisory variant 2: a PR .gitattributes must not turn text into 'Binary files differ'."""
    repo.git("config", "diff.hidden.textconv", "true")
    repo.write(".gitattributes", attributes)
    repo.write("run.sh", "echo marker-hidden\n")
    head = repo.commit("pr")

    result = _diff(repo, head, ignore_merge_commits=False)
    assert "marker-hidden" in result.diff_text
    assert "Binary files" not in result.diff_text
    assert result.unreviewed_text_files == []


def test_textconv_from_base_attributes_is_not_applied(repo: _Repo) -> None:
    """--no-textconv: a textconv driver cannot replace the file content."""
    repo.git("checkout", "-q", "main")
    repo.write(".gitattributes", "*.sh diff=hidden\n")
    base = repo.commit("base attrs")
    repo.set_origin_main(base)
    repo.git("checkout", "-q", "feature")
    repo.git("reset", "-q", "--hard", base)
    repo.git("config", "diff.hidden.textconv", "true")
    repo.write("run.sh", "echo marker-hidden\n")
    head = repo.commit("pr")

    result = _diff(repo, head, ignore_merge_commits=False)
    assert "marker-hidden" in result.diff_text


def test_submodule_ignore_all_does_not_hide_pointer_bump(repo: _Repo) -> None:
    repo.write(".gitmodules", '[submodule "sub"]\n\tpath = sub\n\turl = ./sub\n\tignore = all\n')
    repo.git("add", ".gitmodules")
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},sub")
    repo.git("commit", "-q", "-m", "add sub")
    repo.set_origin_main(repo.git("rev-parse", "HEAD"))
    repo.git("update-index", "--cacheinfo", f"160000,{'2' * 40},sub")
    repo.git("commit", "-q", "-m", "bump sub")
    head = repo.git("rev-parse", "HEAD")

    result = _diff(repo, head, ignore_merge_commits=False)
    assert "sub" in result.changed_files
    assert "Subproject commit " + "2" * 40 in result.diff_text


def test_old_git_without_attr_source_fails_closed(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No --attr-source support: the hidden file is reported as unreviewed."""
    monkeypatch.setattr(compute_mod, "_git_version", lambda git: (2, 39))
    repo.write(".gitattributes", "* -diff\n")
    repo.write("run.sh", "echo marker-hidden\n")
    head = repo.commit("pr")

    result = _diff(repo, head, ignore_merge_commits=False)
    assert "run.sh" in result.unreviewed_text_files
    assert ".gitattributes" in result.unreviewed_text_files


# --- the no-hunks guard ------------------------------------------------------


def test_text_file_seen_as_binary_is_unreviewed(repo: _Repo) -> None:
    repo.write("app.js", b"console.log('x');\n//\x00\n")
    repo.write("tool", b"#!/bin/sh\necho x\n\xff\x00\n")
    head = repo.commit("pr")

    result = _diff(repo, head, ignore_merge_commits=False)
    assert sorted(result.unreviewed_text_files) == ["app.js", "tool"]


def test_real_binary_and_header_only_changes_are_not_flagged(repo: _Repo) -> None:
    repo.write("logo.png", b"\x89PNG\r\n\x1a\n\x00\xff\xfe\x00")
    repo.write("empty.py", "")
    repo.git("mv", "a.txt", "renamed.txt")
    head = repo.commit("pr")

    result = _diff(repo, head, ignore_merge_commits=False)
    assert result.unreviewed_text_files == []


def test_text_named_like_an_image_is_unreviewed(repo: _Repo) -> None:
    repo.write("logo.png", b"echo x\n\x00\n")
    head = repo.commit("pr")

    result = _diff(repo, head, ignore_merge_commits=False)
    assert result.unreviewed_text_files == ["logo.png"]


def _run(
    diff: DiffContext, tmp_path: Path, cfg: OrchestrationConfig | None = None
) -> tuple[str, bool, str]:
    provider = _FakeProvider()
    ctx = _make_dispatch_context(tmp_path)
    out: dict[str, object] = {}

    async def _go() -> None:
        result = await run_review(
            diff=diff,
            summary_text="## Some summary",
            agents=[],
            llm_call=_llm_call_factory({}),
            dispatch_context=ctx,
            provider=provider,
            config=cfg or OrchestrationConfig(),
        )
        out["event"] = result.outcome.event
        out["may_approve"] = result.outcome.may_approve
        out["posted"] = provider.findings_calls[0]["event"]

    anyio.run(_go)
    return str(out["event"]), bool(out["may_approve"]), str(out["posted"])


def test_unreviewed_text_file_blocks_approval(tmp_path: Path) -> None:
    diff = DiffContext(
        diff_text="diff text", head_sha="abc1234567", unreviewed_text_files=("run.sh",)
    )
    assert _run(diff, tmp_path) == ("COMMENT", False, "COMMENT")


def test_unreviewed_text_file_clears_may_approve_under_comment_ceiling(tmp_path: Path) -> None:
    diff = DiffContext(
        diff_text="diff text", head_sha="abc1234567", unreviewed_text_files=("run.sh",)
    )
    cfg = OrchestrationConfig(approval_ceiling="comment")
    assert _run(diff, tmp_path, cfg) == ("COMMENT", False, "COMMENT")


def test_clean_run_without_unreviewed_files_still_approves(tmp_path: Path) -> None:
    diff = DiffContext(diff_text="diff text", head_sha="abc1234567")
    assert _run(diff, tmp_path) == ("APPROVE", True, "APPROVE")


def test_run_compute_passes_unreviewed_files(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_pr_review.config import ReviewConfig
    from ai_pr_review.review.compute import run_compute

    repo.write("app.js", b"console.log('x');\n//\x00\n")
    head = repo.commit("pr")
    monkeypatch.chdir(repo.path)
    cfg = ReviewConfig.model_construct(
        base_ref="main",
        head_sha=head,
        ignore_merge_commits=False,
        review_target="pr",
        force_full_diff=True,
        exclude_patterns=(),
        exclude_patterns_mode="append",
        max_diff_lines=0,
    )
    payload = run_compute(cfg)
    assert payload["unreviewed_text_files"] == ["app.js"]


# --- follow-ups from the automated review of the first fix --------------------


def test_unreviewed_file_stays_flagged_on_a_later_incremental_run(repo: _Repo) -> None:
    """The guard must not depend on the watermark.

    The first run saw the hidden file and did not approve. A later push moves the
    watermark past it, so an incremental diff no longer holds the file. The guard
    reads the whole PR range, so the file still blocks approval.
    """
    repo.write("app.js", b"console.log('x');\n//\x00\n")
    first = repo.commit("pr: hidden text file")
    repo.write("notes.txt", "a later, harmless change\n")
    second = repo.commit("pr: trivial push")

    result = _diff(repo, second, last_reviewed_sha=first, ignore_merge_commits=False)
    assert result.is_incremental is True
    assert "app.js" not in result.diff_text  # the incremental diff alone cannot show it
    assert result.unreviewed_text_files == ["app.js"]


def test_clean_pr_has_no_unreviewed_files_on_an_incremental_run(repo: _Repo) -> None:
    repo.write("b.txt", "one\n")
    first = repo.commit("pr")
    repo.write("c.txt", "two\n")
    second = repo.commit("pr 2")

    result = _diff(repo, second, last_reviewed_sha=first, ignore_merge_commits=False)
    assert result.is_incremental is True
    assert result.unreviewed_text_files == []


_BLOCK = (
    "diff --git a/{p} b/{p}\n"
    "index 1111111..2222222 100644\n"
    "Binary files a/{p} and b/{p} differ\n"
)


def test_block_and_file_count_mismatch_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A parser disagreement must not turn into 'nothing is unreviewed'."""
    diff_text = _BLOCK.format(p="a.js") + _BLOCK.format(p="b.js")
    real = compute_mod.parse_diff
    monkeypatch.setattr(compute_mod, "parse_diff", lambda text: real(text)[:1])
    monkeypatch.setattr(compute_mod, "_blob_size", lambda git, oid: 10)
    monkeypatch.setattr(compute_mod, "_blob_head", lambda git, oid: None)

    result = compute_mod._unreviewed_text_files(["git"], diff_text)
    assert sorted(result) == ["a.js", "b.js"], "every block must be reported, not only the parsed ones"


def test_changed_block_without_a_new_path_is_not_taken_for_a_deletion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    diff_text = _BLOCK.format(p="a.js")
    real = compute_mod.parse_diff

    def _no_new_path(text: str) -> list:
        files = real(text)
        for fd in files:
            fd.new_path = None
        return files

    monkeypatch.setattr(compute_mod, "parse_diff", _no_new_path)
    monkeypatch.setattr(compute_mod, "_blob_size", lambda git, oid: 10)
    monkeypatch.setattr(compute_mod, "_blob_head", lambda git, oid: None)

    assert compute_mod._unreviewed_text_files(["git"], diff_text) == ["a.js"]


def test_a_real_deletion_is_still_not_flagged(repo: _Repo) -> None:
    (repo.path / "a.txt").unlink()
    head = repo.commit("pr: delete a file")

    assert _diff(repo, head, ignore_merge_commits=False).unreviewed_text_files == []


def test_a_dotfile_named_like_an_extension_is_not_exempt(repo: _Repo) -> None:
    """``.png`` is a file name with no extension. It is not an image."""
    repo.write(".png", b"echo x\n\x00\xff\xfe\n")
    head = repo.commit("pr")

    assert _diff(repo, head, ignore_merge_commits=False).unreviewed_text_files == [".png"]


@pytest.mark.parametrize("name", ["lib.so", "tool.dll", "x.dylib", "run.exe", "app.jar", "app.war", "app.ear", "A.class", "m.pyc", "m.wasm", "x.o", "x.a"])
def test_runnable_binary_formats_block_approval(repo: _Repo, name: str) -> None:
    repo.write(name, b"\x7fELF\x00\xff\xfe\x00")
    head = repo.commit("pr")

    assert _diff(repo, head, ignore_merge_commits=False).unreviewed_text_files == [name]


def test_a_local_branch_named_like_the_remote_ref_does_not_hide_the_change(repo: _Repo) -> None:
    """Git resolves a bare ``origin/main`` to ``refs/heads/origin/main`` first. A PR branch
    with that name, pointing at its own head, would make the diff against the base empty."""
    repo.write("a.txt", "base\nchange\n")
    head = repo.commit("change")
    repo.git("branch", "origin/main", head)
    result = _diff(repo, head)
    assert "+change" in result.diff_text
