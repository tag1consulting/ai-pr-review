"""Tests for scripts/merge_queue_gate.py and scripts/move_major_tag.py (pure logic, no network)."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SHA = "a" * 40


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


queue = _load("merge_queue_gate")
mover = _load("move_major_tag")


# --- merge queue ref parsing and eligibility -------------------------------------


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        (f"refs/heads/gh-readonly-queue/stable/pr-1156-{SHA}", ("stable", 1156)),
        (f"gh-readonly-queue/stable/pr-7-{SHA}", ("stable", 7)),
        (f"refs/heads/gh-readonly-queue/release/v2.27.0/pr-12-{SHA}", ("release/v2.27.0", 12)),
        ("refs/heads/stable", None),
        (f"refs/heads/gh-readonly-queue/stable/pr-x-{SHA}", None),
        (f"refs/heads/gh-readonly-queue/stable/pr-1-{'g' * 40}", None),
        (f"refs/heads/gh-readonly-queue/stable/pr-1-{SHA[:39]}", None),
        ("", None),
    ],
)
def test_parse_queue_ref(ref, expected):
    assert queue.parse_queue_ref(ref) == expected


def _pr(number=5, base="stable", head_repo="tag1consulting/ai-pr-review"):
    return {"number": number, "base": {"ref": base}, "head": {"repo": {"full_name": head_repo}, "sha": SHA}}


REPO = "tag1consulting/ai-pr-review"
HEAD = f"refs/heads/gh-readonly-queue/stable/pr-5-{SHA}"


def test_a_same_repo_pr_into_stable_is_eligible():
    assert queue.evaluate_queue_entry("refs/heads/stable", HEAD, _pr(), REPO)[0] is True


def test_a_fork_pr_is_not_eligible():
    eligible, reason = queue.evaluate_queue_entry("refs/heads/stable", HEAD, _pr(head_repo="someone/fork"), REPO)
    assert eligible is False
    assert "someone/fork" in reason


def test_a_missing_head_repo_is_not_eligible():
    pr = _pr()
    pr["head"]["repo"] = None
    assert queue.evaluate_queue_entry("refs/heads/stable", HEAD, pr, REPO)[0] is False


@pytest.mark.parametrize("base_ref", ["refs/heads/main", "refs/heads/release/v2.27.0", "stable", ""])
def test_another_base_is_not_eligible(base_ref):
    assert queue.evaluate_queue_entry(base_ref, HEAD, _pr(), REPO)[0] is False


def test_a_pr_number_that_does_not_match_the_ref_is_not_eligible():
    assert queue.evaluate_queue_entry("refs/heads/stable", HEAD, _pr(number=6), REPO)[0] is False


def test_a_pr_whose_base_is_not_stable_is_not_eligible():
    assert queue.evaluate_queue_entry("refs/heads/stable", HEAD, _pr(base="main"), REPO)[0] is False


def test_an_unreadable_queue_ref_is_not_eligible():
    assert queue.evaluate_queue_entry("refs/heads/stable", "refs/heads/feature", _pr(), REPO)[0] is False


# --- one PR per queue entry -----------------------------------------------------

BASE = "b" * 40


def _commit(*parents: str):
    return {"parents": [{"sha": p} for p in parents]}


def test_a_single_merge_of_the_pr_onto_the_base_is_a_single_entry():
    assert queue.is_single_pr_entry(_commit(BASE, SHA), BASE, SHA)[0] is True


@pytest.mark.parametrize(
    "commit",
    [
        _commit("c" * 40, SHA),  # first parent is a previous queue entry, so this is a batch
        _commit(BASE),  # a fast-forward style commit with one parent
        _commit(BASE, SHA, "d" * 40),  # an octopus merge
        _commit(SHA, BASE),  # wrong order
        _commit(BASE, "e" * 40),  # the second parent is not the queued PR head
        {},
    ],
)
def test_anything_else_is_not_a_single_entry(commit):
    assert queue.is_single_pr_entry(commit, BASE, SHA)[0] is False


# --- policy gate ----------------------------------------------------------------


def _run(name="ai-pr-review/policy-gate", status="completed", conclusion="success", slug="github-actions"):
    return {"name": name, "status": status, "conclusion": conclusion, "app": {"slug": slug}}


def test_gate_is_satisfied_by_a_success_from_github_actions():
    assert queue.gate_satisfied([_run()]) is True


@pytest.mark.parametrize(
    "run",
    [
        _run(conclusion="action_required"),
        _run(conclusion="failure"),
        _run(conclusion="neutral"),
        _run(status="in_progress", conclusion=None),
        _run(slug="some-other-app"),
        _run(name="another/check"),
    ],
)
def test_gate_is_not_satisfied_by_anything_else(run):
    assert queue.gate_satisfied([run]) is False


def test_gate_is_not_satisfied_without_check_runs():
    assert queue.gate_satisfied([]) is False


def test_a_missing_app_does_not_satisfy_the_gate():
    run = _run()
    run["app"] = None
    assert queue.gate_satisfied([run]) is False


# --- major tag mover guards -----------------------------------------------------


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("v2.27.0", (2, 27, 0)),
        ("v10.0.1", (10, 0, 1)),
        ("v2.99.0-rc1", None),
        ("v2", None),
        ("v2.27", None),
        ("2.27.0", None),
        ("v2.27.0.1", None),
        ("", None),
    ],
)
def test_parse_release_tag(tag, expected):
    assert mover.parse_release_tag(tag) == expected


def test_highest_release_tag_compares_numbers_not_text():
    tags = ["v2.9.0", "v2.10.0", "v2.26.0", "v2.26.1", "v3.0.0", "v2.99.0-rc1", "v2"]
    assert mover.highest_release_tag(tags, 2) == "v2.26.1"
    assert mover.highest_release_tag(tags, 3) == "v3.0.0"
    assert mover.highest_release_tag(tags, 4) is None


TAGS = ["v2.25.0", "v2.26.0", "v2.27.0", "v2.28.0-rc1", "v2"]


def test_a_new_highest_release_tag_on_stable_moves_the_major_tag():
    assert mover.decide("v2.27.0", TAGS, True) == (True, "v2.27.0 passes all three guards")


def test_a_prerelease_tag_does_not_move_the_major_tag():
    assert mover.decide("v2.28.0-rc1", TAGS, True)[0] is False


def test_an_older_tag_does_not_move_the_major_tag_backward():
    move, reason = mover.decide("v2.26.0", TAGS, True)
    assert move is False
    assert "highest is v2.27.0" in reason


def test_a_tag_that_is_not_on_stable_does_not_move_the_major_tag():
    move, reason = mover.decide("v2.27.0", TAGS, False)
    assert move is False
    assert "stable" in reason


def test_the_major_tag_itself_never_moves_itself():
    assert mover.decide("v2", TAGS, True)[0] is False


# --- the mover script against a real throwaway git repository --------------------


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "tag.gpgsign=false",
         "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull},
    ).stdout.strip()


def _run_mover(cwd: Path, tag: str) -> dict[str, str]:
    out = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "move_major_tag.py"), tag, "--stable-ref", "stable"],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def test_mover_script_decisions_in_a_real_repository(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "stable")
    (tmp_path / "f").write_text("1")
    _git(tmp_path, "add", "f")
    _git(tmp_path, "commit", "-q", "-m", "one")
    _git(tmp_path, "tag", "v2.26.0")
    _git(tmp_path, "checkout", "-q", "-b", "side")
    (tmp_path / "f").write_text("2")
    _git(tmp_path, "commit", "-q", "-am", "two")
    _git(tmp_path, "tag", "v2.27.0")  # on a branch that is not stable
    _git(tmp_path, "tag", "v2.99.0-rc1")

    ok = _run_mover(tmp_path, "v2.26.0")
    assert ok["move"] == "false"  # v2.27.0 is higher, so v2.26.0 is not the highest
    assert _run_mover(tmp_path, "v2.99.0-rc1")["move"] == "false"
    off_stable = _run_mover(tmp_path, "v2.27.0")
    assert off_stable["move"] == "false"
    assert "ancestor" in off_stable["reason"]
    _git(tmp_path, "checkout", "-q", "stable")
    _git(tmp_path, "merge", "-q", "--no-ff", "side", "-m", "release")
    moved = _run_mover(tmp_path, "v2.27.0")
    assert moved["move"] == "true"
    assert moved["major_tag"] == "v2"
    assert moved["sha"] == _git(tmp_path, "rev-parse", "v2.27.0^{commit}")
