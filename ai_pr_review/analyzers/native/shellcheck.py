"""Native Python implementation of the shellcheck analyzer.

Replaces analyzers/run-shellcheck.sh. Invokes shellcheck directly via
subprocess and converts its json1 output to Finding instances.
"""

from __future__ import annotations

import logging
import re
import shutil

# subprocess is never called directly in this module (run_cli_json_analyzer
# owns the actual subprocess.run call) but stays imported: existing tests
# patch it as "ai_pr_review.analyzers.native.shellcheck.subprocess.run",
# which resolves the attribute on *this* module first. Since `subprocess` is
# a singleton module object, the patch still lands on the real subprocess.run
# that _cli_runner.py calls -- removing the import would only break the
# test's attribute lookup, not the patch's effect.
import subprocess  # noqa: F401
from pathlib import Path
from typing import Any

from ai_pr_review.analyzers.native import _base_config
from ai_pr_review.analyzers.native._cli_runner import run_cli_json_analyzer
from ai_pr_review.findings.models import Finding
from ai_pr_review.manifest import ChangedFiles

logger = logging.getLogger(__name__)

_CONFIDENCE = 95
_SOURCE = "shellcheck"
_TIMEOUT_SECS = 120


# Values kept from a base-ref .shellcheckrc. Each one becomes a command-line flag.
_CODE_LIST_RE = re.compile(r"^(?:SC)?\d{4}(?:,(?:SC)?\d{4})*$")
_CHECK_LIST_RE = re.compile(r"^[a-z][a-z0-9-]*(?:,[a-z][a-z0-9-]*)*$")
_SHELLS = frozenset({"sh", "bash", "dash", "ksh", "busybox"})


def _rc_flags() -> list[str]:
    """Flags from the base-ref .shellcheckrc. The pull request tree is never read.

    shellcheck runs with --norc, so it reads no .shellcheckrc from the workspace
    or HOME (GHSA-8f3w-g3p7-w3vj). The `disable`, `enable` and `shell` keys of the
    base-ref .shellcheckrc are passed as flags. Other keys (such as `source-path`
    or `external-sources`) are not used.
    """
    flags = ["--norc"]
    text = _base_config.read_base_file(".shellcheckrc")
    if text is None:
        return flags
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep:
            continue
        if key == "disable" and _CODE_LIST_RE.match(value):
            flags.append(f"--exclude={value}")
        elif key == "enable" and _CHECK_LIST_RE.match(value):
            flags.append(f"--enable={value}")
        elif key == "shell" and value in _SHELLS:
            flags.append(f"--shell={value}")
    return flags


def _run_shellcheck(changed_files: ChangedFiles, diff_file: Path) -> list[Finding]:
    """Run shellcheck on changed shell files and return Finding instances."""
    shell_files = [f for f in changed_files.shell if Path(f).is_file()]
    if not shell_files:
        return []

    if not shutil.which("shellcheck"):
        logger.warning("[ai-pr-review] WARNING: shellcheck not found; skipping.")
        return []

    rc_flags = _rc_flags()
    findings: list[Finding] = []
    for file_path in shell_files:
        findings.extend(_scan_file(file_path, rc_flags))
    return findings


def _scan_file(file_path: str, rc_flags: list[str] | None = None) -> list[Finding]:
    return run_cli_json_analyzer(
        tool="shellcheck",
        command=["shellcheck", *(rc_flags or ["--norc"]), "-f", "json1", "-S", "warning", "--", file_path],
        timeout_secs=_TIMEOUT_SECS,
        extract_items=lambda data: _shellcheck_items(data, file_path),
        build_finding=lambda item: _shellcheck_finding(item, file_path),
    )


def _shellcheck_items(data: Any, file_path: str) -> list[dict[str, Any]] | None:
    if not isinstance(data, dict):
        logger.warning(
            "[ai-pr-review] WARNING: shellcheck produced unexpected output structure for %r; skipping.",
            file_path,
        )
        return None
    comments = data.get("comments") or []
    return [c for c in comments if isinstance(c, dict)]


def _shellcheck_finding(item: dict[str, Any], file_path: str) -> Finding:
    level = item.get("level", "")
    if level == "error":
        severity = "High"
    elif level == "warning":
        severity = "Medium"
    else:
        severity = "Low"
    code = item.get("code", 0)
    message = item.get("message", "")
    return Finding(
        severity=severity,  # type: ignore[arg-type]
        confidence=_CONFIDENCE,
        source=_SOURCE,
        file=file_path,
        line=item.get("line") or None,
        finding=f"SC{code}: {message}",
        remediation=f"See https://www.shellcheck.net/wiki/SC{code}",
        category="lint",
        style_only=level == "style",
    )
