"""Structural tests for .github/workflows/e2e.yml.

The workflow's release-eligibility and gate logic is inline bash inside YAML,
so it has no unit tests of its own. These tests pin the properties the
required `e2e-gate` check on `stable` depends on, by reading the YAML directly.
No network calls, no real credentials.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "e2e.yml"

# `${{ contains(fromJSON('["pull_request","merge_group"]'), github.event_name) && 'A' || 'B' }}`
_TERNARY = re.compile(
    r"^\$\{\{\s*contains\(fromJSON\('(?P<events>\[[^']*\])'\),\s*github\.event_name\)"
    r"\s*&&\s*'(?P<yes>[^']*)'\s*\|\|\s*'(?P<no>[^']*)'\s*\}\}$"
)


@pytest.fixture(scope="module")
def wf() -> dict[str, Any]:
    loaded = yaml.safe_load(WORKFLOW.read_text())
    assert isinstance(loaded, dict)
    return loaded


def _resolve_gate_name(expr: str, event_name: str) -> str:
    """Resolve the gate job's `name:` for a given trigger event."""
    match = _TERNARY.match(expr)
    if match is None:
        return expr
    return match["yes"] if event_name in json.loads(match["events"]) else match["no"]


def _run_scripts(job: dict[str, Any]) -> str:
    return "\n".join(step.get("run", "") for step in job["steps"])


def test_pull_request_types_include_synchronize_and_ready_for_review(wf: dict[str, Any]) -> None:
    # YAML 1.1 parses the bare key `on` as boolean True.
    types = wf[True]["pull_request"]["types"]
    assert "synchronize" in types
    assert "ready_for_review" in types


def test_gate_reports_required_context_only_for_pull_request_and_merge_group(wf: dict[str, Any]) -> None:
    expr = wf["jobs"]["e2e-gate"]["name"]
    assert _resolve_gate_name(expr, "pull_request") == "e2e-gate"
    assert _resolve_gate_name(expr, "merge_group") == "e2e-gate"
    for event in ("workflow_dispatch", "schedule"):
        resolved = _resolve_gate_name(expr, event)
        assert resolved != "e2e-gate"
        assert resolved == "e2e-gate (manual)"


def test_gate_always_evaluates_and_needs_every_upstream_job(wf: dict[str, Any]) -> None:
    gate = wf["jobs"]["e2e-gate"]
    assert gate["if"] == "always()"
    assert set(gate["needs"]) == {"decide", "eligibility", "build", "e2e"}


def test_concurrency_cancels_in_progress(wf: dict[str, Any]) -> None:
    assert wf["concurrency"]["cancel-in-progress"] is True


def test_concurrency_has_no_sync_live_split(wf: dict[str, Any]) -> None:
    group = wf["concurrency"]["group"]
    assert "'sync'" not in group
    assert "'live'" not in group
    assert "synchronize" not in group


def test_concurrency_separates_pull_request_queue_and_manual_runs(wf: dict[str, Any]) -> None:
    group = " ".join(wf["concurrency"]["group"].split())
    assert "github.event_name == 'pull_request' && 'pr'" in group
    assert "github.event_name == 'merge_group' && 'queue'" in group
    assert "|| 'manual'" in group
    assert "github.event.pull_request.number || github.head_ref || github.ref_name" in group


def test_eligibility_has_no_synchronize_skip_path(wf: dict[str, Any]) -> None:
    script = _run_scripts(wf["jobs"]["eligibility"])
    assert "synchronize" not in script
    assert "EVENT_ACTION" not in script


def test_gate_script_has_no_release_push_pass_path(wf: dict[str, Any]) -> None:
    script = _run_scripts(wf["jobs"]["e2e-gate"])
    assert "synchronize" not in script
    assert "is_release_ref" not in script
    assert "NOT been live-validated" not in script


def test_gate_fails_unless_eligibility_build_and_e2e_all_succeeded(wf: dict[str, Any]) -> None:
    script = _run_scripts(wf["jobs"]["e2e-gate"])
    for job in ("decide", "eligibility", "build", "e2e"):
        assert f'needs.{job}.result }}}}" != "success"' in script


def test_merge_group_trigger_runs_the_checks_requested_event(wf: dict[str, Any]) -> None:
    assert wf[True]["merge_group"]["types"] == ["checks_requested"]


def test_live_legs_never_run_for_a_pull_request_event(wf: dict[str, Any]) -> None:
    """The paid legs run once per release in the queue. No pull_request path may reach them."""
    script = wf["jobs"]["decide"]["steps"]
    check = next(step for step in script if step.get("id") == "check")["run"]
    assert "HEAD_REF" not in check
    assert "IS_SAME_REPO" not in check
    assert 'EVENT_NAME" = "merge_group" ] && [ "$QUEUE_ELIGIBLE" = "true"' in check
    assert "release/*" in check  # workflow_dispatch on a release/* branch still counts
    assert '"$REF_NAME" = "stable"' in check


def test_queue_step_runs_only_for_merge_group_and_fails_closed(wf: dict[str, Any]) -> None:
    step = next(s for s in wf["jobs"]["decide"]["steps"] if s.get("id") == "queue")
    assert step["if"] == "github.event_name == 'merge_group'"
    assert "continue-on-error" not in step
    # The script is run from the base (stable) commit, never from the merge group commit.
    assert step["run"].startswith("python3 trusted-base/scripts/merge_queue_gate.py eligibility")
    assert set(step["env"]) == {"GH_TOKEN", "REPO", "BASE_REF", "HEAD_REF", "BASE_SHA", "HEAD_SHA"}
    trusted = next(s for s in wf["jobs"]["decide"]["steps"] if s.get("path") is None and "with" in s and s["with"].get("path") == "trusted-base")
    assert trusted["if"] == "github.event_name == 'merge_group'"
    assert trusted["with"]["ref"] == "${{ github.event.merge_group.base_sha }}"
    assert trusted["with"]["persist-credentials"] is False
    assert wf["jobs"]["decide"]["permissions"] == {"contents": "read", "pull-requests": "read"}


def test_secrets_reach_only_jobs_gated_on_the_decision(wf: dict[str, Any]) -> None:
    for name in ("build", "e2e"):
        assert wf["jobs"][name]["if"] == "needs.decide.outputs.is_release == 'true'"


def test_the_decide_job_runs_no_code_from_the_commit_under_test(wf: dict[str, Any]) -> None:
    """The queued commit's code (pip install, pytest) can write $GITHUB_ENV and take over later
    steps of its own job. The release decision therefore lives in a job that never installs or
    runs it: the only checkout is the trusted base commit."""
    steps = wf["jobs"]["decide"]["steps"]
    scripts = " ".join(str(step.get("run", "")) for step in steps)
    assert "pip install" not in scripts and "pytest" not in scripts and "tests.e2e" not in scripts
    checkouts = [step for step in steps if "checkout" in str(step.get("uses", ""))]
    assert len(checkouts) == 1 and checkouts[0]["with"]["path"] == "trusted-base"
    assert wf["jobs"]["eligibility"]["needs"] == "decide"
    assert "outputs" not in wf["jobs"]["eligibility"]


def test_the_policy_gate_lookup_sees_every_run_not_only_the_latest() -> None:
    from pathlib import Path

    text = (Path(__file__).parents[3] / "scripts" / "merge_queue_gate.py").read_text()
    assert "check_name=ai-pr-review%2Fpolicy-gate&filter=all" in text
