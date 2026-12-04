"""Native Python implementation of the trufflehog analyzer.

Replaces analyzers/run-trufflehog.sh. Scans changed files for secrets using
trufflehog filesystem mode, applies path-based allowlist from .trufflehog.yml
on the base ref,
and converts findings to Finding instances.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from pathlib import Path

import yaml

from ai_pr_review.analyzers._env import tool_env
from ai_pr_review.analyzers.native import _base_config
from ai_pr_review.findings.models import Finding
from ai_pr_review.manifest import ChangedFiles

logger = logging.getLogger(__name__)

_SOURCE = "trufflehog"
_TIMEOUT_SECS = 120

# Test-file path pattern: unverified secrets in these paths are demoted to Low.
# Verified secrets are never demoted.
_TEST_FILE_RE = re.compile(
    r"(^|/)(tests?|__tests__|spec|fixtures?|testdata|test_data|mocks?|stubs?|fakes?|examples?|samples?)/|"
    r"_test\.[a-z]+$|\.test\.[a-z]+$|\.spec\.[a-z]+$|\.bats$|^test_[^/]+\.[a-z]+$|(^|/)test_[^/]+\.[a-z]+$"
)


def _load_allowlist(text: str | None) -> set[str]:
    """Read the path allowlist from the text of the base-ref .trufflehog.yml."""
    if text is None:
        return set()
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        logger.warning("[ai-pr-review] WARNING: failed to parse .trufflehog.yml: %s", exc)
        return set()
    if not isinstance(data, dict):
        return set()
    allowlist = data.get("allowlist") or {}
    if not isinstance(allowlist, dict):
        return set()
    paths = allowlist.get("paths") or []
    if not isinstance(paths, list):
        return set()
    return {str(p) for p in paths if isinstance(p, str)}


def _classify(finding: dict[str, object], file_path: str) -> tuple[str, int]:
    """Return (severity, confidence) for a trufflehog finding."""
    verified = bool(finding.get("Verified"))
    if verified:
        return "Critical", 95
    is_test = bool(_TEST_FILE_RE.search(file_path))
    if is_test:
        return "Low", 40
    return "High", 85


def _extract_file(finding: dict[str, object]) -> str:
    """Extract file path from SourceMetadata."""
    meta = finding.get("SourceMetadata") or {}
    if not isinstance(meta, dict):
        return "unknown"
    data = meta.get("Data") or {}
    if not isinstance(data, dict):
        return "unknown"
    # Filesystem scan
    fs = data.get("Filesystem") or {}
    if isinstance(fs, dict) and fs.get("file"):
        return str(fs["file"])
    # Git scan
    git = data.get("Git") or {}
    if isinstance(git, dict) and git.get("file"):
        return str(git["file"])
    return "unknown"


def _extract_line(finding: dict[str, object]) -> int:
    """Extract line number from SourceMetadata."""
    meta = finding.get("SourceMetadata") or {}
    if not isinstance(meta, dict):
        return 0
    data = meta.get("Data") or {}
    if not isinstance(data, dict):
        return 0
    for source_type in ("Filesystem", "Git"):
        src = data.get(source_type) or {}
        if isinstance(src, dict) and src.get("line") is not None:
            try:
                return int(src["line"])
            except (TypeError, ValueError):
                return 0
    return 0


def _run_trufflehog(changed_files: ChangedFiles, diff_file: Path) -> list[Finding]:
    """Run trufflehog on changed files and return Finding instances."""
    target_files = [f for f in changed_files.all_files if Path(f).is_file()]
    if not target_files:
        return []

    if not shutil.which("trufflehog"):
        logger.warning("[ai-pr-review] WARNING: trufflehog not found; skipping.")
        return []

    # The config and the allowlist come from the base ref only, on every run
    # (GHSA-8f3w-g3p7-w3vj). A config can add custom detectors, which choose
    # where trufflehog sends a found secret to verify it. The pull request
    # tree must not decide that.
    config_text = _base_config.read_base_file(".trufflehog.yml")
    allowlist = _load_allowlist(config_text)

    config_args: list[str] = []
    if config_text is not None:
        try:
            config_args = ["--config", str(_base_config.materialize("trufflehog", ".trufflehog.yml", config_text))]
        except OSError as exc:
            logger.warning("[ai-pr-review] WARNING: could not write the base-ref trufflehog config: %s", exc)

    # `--` stops option parsing so a changed-file path beginning with a dash is
    # treated as a path, not a flag (argument-injection guard).
    cmd = ["trufflehog", "filesystem", "--json", "--no-update"] + config_args + ["--"] + target_files
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_SECS,
            env=tool_env(),
        )
    except subprocess.TimeoutExpired as exc:
        logger.warning("[ai-pr-review] WARNING: trufflehog timed out after %ss; skipping.", exc.timeout)
        return []
    except OSError as exc:
        logger.warning("[ai-pr-review] WARNING: trufflehog failed to start: %s", exc)
        return []

    if result.returncode not in (0, 1, 183):
        logger.warning(
            "[ai-pr-review] WARNING: trufflehog exited %d; findings may be incomplete. stderr: %s",
            result.returncode, result.stderr[:200],
        )

    if not result.stdout.strip():
        if result.returncode == 183:
            logger.info(
                "[ai-pr-review] INFO: trufflehog exited 183 (findings detected) but stdout was empty."
            )
        return []

    findings: list[Finding] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict):
            continue

        file_path = _extract_file(item)
        detector_name = str(item.get("DetectorName") or "")
        verified = bool(item.get("Verified"))

        if file_path in allowlist:
            # The allowlist comes from .trufflehog.yml on the base ref. Honor it
            # for unverified findings (legitimate mock/fixture suppression), but
            # never let it hide a VERIFIED secret — a live, validated credential
            # must always surface regardless of any suppression.
            if not verified:
                continue
            logger.warning(
                "[ai-pr-review] WARNING: .trufflehog.yml allowlists %s but the "
                "secret there is VERIFIED (live); reporting it anyway.",
                file_path,
            )

        severity, confidence = _classify(item, file_path)
        line_no = _extract_line(item)
        verified_label = "verified" if verified else "unverified"
        is_test = severity == "Low" and not verified

        finding_text = (
            f"Potential secret detected: {detector_name} ({verified_label})"
            + (" [test file — likely mock data]" if is_test else "")
        )
        if is_test:
            remediation = (
                "Verify this is intentional test/mock data. "
                "If it is a real credential, rotate it immediately."
            )
        else:
            remediation = "Rotate the credential immediately and remove it from the repository history."

        try:
            findings.append(
                Finding(
                    severity=severity,  # type: ignore[arg-type]
                    confidence=confidence,
                    source=_SOURCE,
                    file=file_path,
                    line=line_no,
                    finding=finding_text,
                    remediation=remediation,
                    category="secret",
                )
            )
        except (ValueError, TypeError) as exc:
            logger.warning(
                "[ai-pr-review] WARNING: trufflehog dropped malformed finding: %s; "
                "file=%r line=%r severity=%r",
                exc, file_path, line_no, severity,
            )

    return findings
