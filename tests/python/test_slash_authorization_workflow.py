"""GHSA-w78g-2cr2-mhpm: the slash-command workflow gates match the documented rule.

OWNER and MEMBER pass on ``author_association``. Any other commenter needs write, maintain or
admin from the collaborator permission API (the ``authorize`` job). The example caller workflow
keeps a prefilter only.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _ROOT / ".github" / "workflows" / "slash-commands.yml"
_EXAMPLE = _ROOT / "examples" / "workflows" / "comment-triggers.yml"


def _jobs() -> dict[str, Any]:
    return yaml.safe_load(_WORKFLOW.read_text())["jobs"]


def _needs(job: dict[str, Any]) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


@pytest.mark.parametrize("name", ["handle-command", "dismiss-body-finding"])
def test_issue_comment_jobs_trust_only_owner_and_member_on_the_event_field(name: str) -> None:
    job = _jobs()[name]
    gate = job["if"]
    assert "COLLABORATOR" not in gate, gate
    assert """contains(fromJSON('["OWNER","MEMBER"]'), inputs.comment-author-association)""" in gate
    assert "needs.authorize.outputs.is_collab == 'true'" in gate
    assert "authorize" in _needs(job)


def test_no_job_trusts_collaborator_on_the_event_field() -> None:
    for name, job in _jobs().items():
        assert "COLLABORATOR" not in str(job.get("if", "")), name


def _authorize_script() -> str:
    return _jobs()["authorize"]["steps"][0]["run"]


def _run_authorize(tmp_path: Path, *, member: bool, permission: str | None, actor: str = "alice") -> dict[str, str]:
    """Run the authorize step with a fake ``gh`` on PATH. ``permission=None`` makes the lookup fail."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "gh"
    fake.write_text(
        "#!/bin/sh\n"
        'case "$2" in\n'
        '  orgs/*) [ "$FAKE_MEMBER" = "1" ] && exit 0 || exit 1 ;;\n'
        '  */permission) [ -n "$FAKE_PERM" ] && { echo "$FAKE_PERM"; exit 0; } || exit 1 ;;\n'
        "esac\n"
        "exit 1\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    out = tmp_path / "out"
    out.write_text("")
    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "GITHUB_OUTPUT": str(out), "ORG": "o", "REPO": "o/r", "ACTOR": actor, "GH_TOKEN": "x",
        "FAKE_MEMBER": "1" if member else "0", "FAKE_PERM": permission or "",
    }
    subprocess.run(["bash", "-c", _authorize_script()], env=env, check=True, capture_output=True, timeout=30)
    return dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)


@pytest.mark.parametrize("permission", ["write", "maintain", "admin"])
def test_authorize_admits_write_or_higher(tmp_path: Path, permission: str) -> None:
    assert _run_authorize(tmp_path, member=False, permission=permission) == {"is_member": "false", "is_collab": "true"}


@pytest.mark.parametrize("permission", ["read", "triage", "none", None])
def test_authorize_denies_read_triage_and_a_failed_lookup(tmp_path: Path, permission: str | None) -> None:
    assert _run_authorize(tmp_path, member=False, permission=permission) == {"is_member": "false", "is_collab": "false"}


def test_authorize_keeps_org_members(tmp_path: Path) -> None:
    assert _run_authorize(tmp_path, member=True, permission=None) == {"is_member": "true", "is_collab": "true"}


def test_authorize_denies_an_empty_actor(tmp_path: Path) -> None:
    assert _run_authorize(tmp_path, member=True, permission="admin", actor="") == {
        "is_member": "false", "is_collab": "false"}


def test_the_approve_flag_comes_from_api_membership() -> None:
    step_env = {}
    for step in _jobs()["dismiss-finding"]["steps"]:
        step_env.update(step.get("env") or {})
    assert step_env["SLASH_APPROVE_ALLOWED"] == "${{ needs.authorize.outputs.is_member }}"


def test_the_example_header_states_the_real_rule() -> None:
    text = _EXAMPLE.read_text()
    assert "Only users with write access to this repo can trigger commands" not in text
    assert "GHSA-w78g-2cr2-mhpm" in text
