"""GHSA-w78g-2cr2-mhpm: the slash-command workflow gates match the documented rule.

Every commenter needs write, maintain or admin from the collaborator permission API (the
``authorize`` job). The event field ``author_association`` is not trusted for any role. The example
caller workflow keeps a prefilter only.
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


@pytest.mark.parametrize(
    ("name", "required", "forbidden"),
    [
        ("handle-command", "is_collab", "is_member"),
        ("dismiss-body-finding", "is_collab", "is_member"),
        ("dismiss-finding", "is_collab", "is_member"),
        # The learning store is persistent, so it needs the stricter flag.
        ("feedback-command", "is_member", "is_collab"),
    ],
)
def test_every_command_job_needs_the_api_check(name: str, required: str, forbidden: str) -> None:
    job = _jobs()[name]
    gate = job["if"]
    assert f"needs.authorize.outputs.{required} == 'true'" in gate
    assert f"needs.authorize.outputs.{forbidden}" not in gate
    assert "authorize" in _needs(job)


def test_no_job_reads_the_event_field_for_access() -> None:
    # Scan the whole job (if, env and every step), not only its `if:`.
    for name, job in _jobs().items():
        assert "comment-author-association" not in yaml.safe_dump(job), name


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
    (tmp_path / "m").mkdir()
    assert _run_authorize(tmp_path / "m", member=True, permission=permission) == {"is_member": "true", "is_collab": "true"}


@pytest.mark.parametrize("permission", ["read", "triage", "none", None])
def test_authorize_denies_read_triage_and_a_failed_lookup(tmp_path: Path, permission: str | None) -> None:
    assert _run_authorize(tmp_path, member=False, permission=permission) == {"is_member": "false", "is_collab": "false"}


@pytest.mark.parametrize("permission", ["read", "triage", "none", None])
def test_authorize_denies_an_org_member_without_write_access(tmp_path: Path, permission: str | None) -> None:
    assert _run_authorize(tmp_path, member=True, permission=permission) == {
        "is_member": "false", "is_collab": "false"}


def test_authorize_denies_an_empty_actor(tmp_path: Path) -> None:
    assert _run_authorize(tmp_path, member=True, permission="admin", actor="") == {
        "is_member": "false", "is_collab": "false"}


def _step_env(job_name: str) -> dict[str, Any]:
    env: dict[str, Any] = {}
    for step in _jobs()[job_name]["steps"]:
        env.update(step.get("env") or {})
    return env


@pytest.mark.parametrize("job_name", ["dismiss-finding", "dismiss-body-finding"])
def test_the_approve_and_feedback_flags_come_from_api_membership(job_name: str) -> None:
    env = _step_env(job_name)
    member = "${{ needs.authorize.outputs.is_member }}"
    assert env["SLASH_FEEDBACK_WRITE_ALLOWED"] == member
    if "SLASH_APPROVE_ALLOWED" in env:
        assert env["SLASH_APPROVE_ALLOWED"] == member


def test_the_dismiss_finding_job_sets_the_approve_flag() -> None:
    assert _step_env("dismiss-finding")["SLASH_APPROVE_ALLOWED"] == "${{ needs.authorize.outputs.is_member }}"


def test_no_job_passes_the_event_association_as_a_trust_flag() -> None:
    for name in ("dismiss-finding", "dismiss-body-finding"):
        env = _step_env(name)
        for key in ("SLASH_APPROVE_ALLOWED", "SLASH_FEEDBACK_WRITE_ALLOWED"):
            assert "author_association" not in str(env.get(key, ""))


def test_the_example_header_states_the_real_rule() -> None:
    text = _EXAMPLE.read_text()
    assert "Only users with write access to this repo can trigger commands" not in text
    assert "GHSA-w78g-2cr2-mhpm" in text


def _run_authorize_logged(tmp_path: Path, *, perm_err: str = "", perm: str = "", org_err: str = "") -> tuple[dict[str, str], str]:
    """Run the authorize step with a fake ``gh`` that prints chosen stderr. Returns (outputs, stdout)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "gh"
    fake.write_text(
        "#!/bin/sh\n"
        'case "$2" in\n'
        '  orgs/*) printf "%s" "$FAKE_ORG_ERR" >&2; exit 1 ;;\n'
        '  */permission) if [ -n "$FAKE_PERM" ]; then echo "$FAKE_PERM"; exit 0; fi; '
        'printf "%s" "$FAKE_PERM_ERR" >&2; exit 1 ;;\n'
        "esac\n"
        "exit 1\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    out = tmp_path / "out"
    out.write_text("")
    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "GITHUB_OUTPUT": str(out), "ORG": "o", "REPO": "o/r", "ACTOR": "alice", "GH_TOKEN": "x",
        "FAKE_PERM": perm, "FAKE_PERM_ERR": perm_err, "FAKE_ORG_ERR": org_err,
    }
    proc = subprocess.run(["bash", "-c", _authorize_script()], env=env, check=True, capture_output=True,
                          text=True, timeout=30)
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)
    return outputs, proc.stdout


def test_authorize_reports_why_a_permission_lookup_failed(tmp_path: Path) -> None:
    outputs, log = _run_authorize_logged(tmp_path, perm_err="gh: Server Error (HTTP 500)\n::set-output x")
    assert outputs == {"is_member": "false", "is_collab": "false"}
    warnings = [ln for ln in log.splitlines() if ln.startswith("::warning::authorize: permission lookup failed")]
    assert len(warnings) == 1 and "HTTP 500" in warnings[0]
    # The API text sits on the warning line. It cannot start a second workflow command.
    assert not any(ln.startswith("::set-output") for ln in log.splitlines())


def test_authorize_is_quiet_when_the_user_is_simply_not_an_org_member(tmp_path: Path) -> None:
    outputs, log = _run_authorize_logged(tmp_path, perm="write", org_err="gh: Not Found (HTTP 404)")
    assert outputs == {"is_member": "false", "is_collab": "true"}
    assert "::warning::" not in log


def test_authorize_reports_a_failed_membership_lookup(tmp_path: Path) -> None:
    outputs, log = _run_authorize_logged(tmp_path, perm="write", org_err="gh: Bad credentials (HTTP 401)")
    assert outputs == {"is_member": "false", "is_collab": "true"}
    assert "::warning::authorize: organization membership lookup failed" in log and "HTTP 401" in log
