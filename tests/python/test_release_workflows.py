"""Structural tests for the release-model workflows (merge queue and major tag mover).

These read the YAML directly. They pin the properties that protect the deploy key and
that keep the merge queue from stalling. No network, no credentials.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


def _load(name: str) -> dict[str, Any]:
    loaded = yaml.safe_load((WORKFLOWS / name).read_text())
    assert isinstance(loaded, dict)
    return loaded


def _triggers(wf: dict[str, Any]) -> dict[str, Any]:
    # YAML 1.1 parses the bare key `on` as boolean True.
    return wf[True]


@pytest.fixture(scope="module")
def mover() -> dict[str, Any]:
    return _load("move-major-tag.yml")


@pytest.fixture(scope="module")
def review() -> dict[str, Any]:
    return _load("ai-review.yml")


def test_lint_runs_in_the_merge_queue():
    assert _triggers(_load("lint.yml"))["merge_group"]["types"] == ["checks_requested"]


def test_ai_review_has_a_merge_group_trigger(review):
    assert _triggers(review)["merge_group"]["types"] == ["checks_requested"]


def test_review_jobs_do_not_run_for_the_merge_queue(review):
    """`review` then reports `skipped`, which passes the required check. No LLM spend in the queue."""
    for name in ("sarif-prep", "review"):
        assert "merge_group" not in review["jobs"][name]["if"]
        assert "github.event_name == 'pull_request_target'" in review["jobs"][name]["if"]


def test_queue_policy_gate_job_runs_only_for_merge_group_with_least_privilege(review):
    job = review["jobs"]["queue-policy-gate"]
    assert job["if"] == "github.event_name == 'merge_group'"
    assert job["permissions"] == {"contents": "read", "checks": "write", "pull-requests": "read"}
    script = next(step["run"] for step in job["steps"] if "run" in step)
    assert script == "python3 scripts/merge_queue_gate.py policy-gate"
    # The script is checked out from the base (stable) commit, not the merge group commit.
    checkout = next(step for step in job["steps"] if "uses" in step)
    assert checkout["with"] == {
        "ref": "${{ github.event.merge_group.base_sha }}",
        "persist-credentials": False,
    }
    step_env = next(step["env"] for step in job["steps"] if "run" in step)
    assert {"BASE_SHA", "HEAD_SHA", "HEAD_REF", "REPO", "GH_TOKEN"} == set(step_env)


def test_mover_never_runs_for_a_pull_request(mover):
    """The deploy key must never be reachable from PR code."""
    triggers = _triggers(mover)
    assert set(triggers) == {"push", "workflow_dispatch"}
    assert triggers["push"] == {"tags": ["v*.*.*"]}


def test_mover_is_inert_until_it_is_enabled(mover):
    assert mover["jobs"]["decide"]["if"] == "vars.MAJOR_TAG_MOVER_ENABLED == 'true'"


def test_only_the_move_job_has_the_environment_and_the_secret(mover):
    text = (WORKFLOWS / "move-major-tag.yml").read_text()
    assert re.findall(r"\$\{\{\s*secrets\.(\w+)", text) == ["MAJOR_TAG_DEPLOY_KEY"]
    assert "environment" not in mover["jobs"]["decide"]
    assert mover["jobs"]["move"]["environment"] == "major-tag-mover"
    move_secrets = str(mover["jobs"]["move"])
    assert "MAJOR_TAG_DEPLOY_KEY" in move_secrets
    assert "MAJOR_TAG_DEPLOY_KEY" not in str(mover["jobs"]["decide"])


def test_a_dispatch_run_never_moves_a_tag(mover):
    assert mover["jobs"]["move"]["if"] == "github.event_name == 'push' && needs.decide.outputs.move == 'true'"


def test_mover_decision_script_comes_from_stable_not_from_the_tag(mover):
    """The tag is only data. The script and the history come from the reviewed branch."""
    checkout = next(step for step in mover["jobs"]["decide"]["steps"] if "uses" in step)
    assert checkout["with"]["ref"] == "stable"
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["persist-credentials"] is False


def test_mover_checks_out_full_history_without_persisting_credentials(mover):
    checkout = next(step for step in mover["jobs"]["decide"]["steps"] if "uses" in step)
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["persist-credentials"] is False


def test_mover_passes_event_values_through_env_not_into_the_shell(mover):
    for job in mover["jobs"].values():
        for step in job["steps"]:
            assert "${{" not in step.get("run", ""), step.get("name")


def test_mover_has_read_only_default_permissions(mover):
    assert mover["permissions"] == {"contents": "read"}


def test_mover_ancestor_guard_uses_the_checked_out_stable_branch(mover):
    step = next(s for s in mover["jobs"]["decide"]["steps"] if s.get("id") == "decide")
    assert step["run"].startswith('python3 scripts/move_major_tag.py "$TAG" --stable-ref HEAD')
