"""Native Python implementation of the golangci-lint analyzer.

Replaces analyzers/run-golangci-lint.sh. Discovers the Go module root by
walking up from the first changed Go file, derives package patterns, invokes
golangci-lint, and converts its JSON output to Finding instances.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from ai_pr_review.analyzers._env import run_home, tool_env
from ai_pr_review.findings.models import Finding
from ai_pr_review.manifest import ChangedFiles

logger = logging.getLogger(__name__)

_CONFIDENCE = 90
_SOURCE = "golangci-lint"
_TIMEOUT_SECS = 120

# Linters whose findings map to High severity; all others → Medium.
_HIGH_SEVERITY_LINTERS = frozenset({"errcheck", "govet", "staticcheck"})


# Where Go fetches a module that is not in the cache. This is the public module proxy.
# It serves archives and runs no code. The value has no ",direct", so Go never talks to
# a version control host named in the PR's go.mod. An operator can set GOPROXY in the
# environment of the engine process (for example an internal mirror, or "off" to fetch
# nothing). The pull request cannot set it, because the analyzer environment is scrubbed.
_DEFAULT_GOPROXY = "https://proxy.golang.org"


def _go_env() -> dict[str, str]:
    """Go settings that keep the PR's module from choosing what the toolchain runs or fetches.

    No toolchain switch from go.mod, no go.work, no change to go.mod or go.sum, and no
    cgo (a cgo directive passes flags to the C compiler). A dependency that is not in the
    cache is downloaded from the module proxy into a per-run cache inside the temp HOME,
    and go.sum still has to match it. ``GOVCS=*:off`` stops any direct fetch from a
    version control host. A module that still cannot load makes golangci-lint skip with
    a warning that names the cause.
    """
    home = Path(run_home())
    return {
        # Go writes its caches under HOME by default. Keep them in the temp HOME.
        "GOCACHE": str(home / "go-build"),
        "GOMODCACHE": str(home / "go-mod"),
        "GOTOOLCHAIN": "local",
        "GOWORK": "off",
        "GOFLAGS": "-mod=readonly",
        "CGO_ENABLED": "0",
        "GOPROXY": os.environ.get("GOPROXY", "").strip() or _DEFAULT_GOPROXY,
        "GOVCS": "*:off",
    }


_MODULE_LOAD_MARKERS = (
    "GOPROXY", "go.sum", "no required module", "cannot find module", "module lookup disabled",
    "missing go.sum entry", "go: downloading", "reading ", "dial tcp",
)


def _module_load_hint(stderr: str) -> str:
    """A short pointer when the failure looks like a module download problem."""
    if any(marker in stderr for marker in _MODULE_LOAD_MARKERS):
        return (
            " The Go modules could not be loaded (a missing go.sum entry, or the module "
            "proxy is not reachable). Set GOPROXY for the engine to use a mirror."
        )
    return ""


def _find_module_root(go_files: list[str]) -> Path | None:
    """Walk up from the first Go file's directory to find go.mod."""
    candidate = Path(go_files[0]).resolve().parent
    while True:
        if (candidate / "go.mod").is_file():
            return candidate
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return None


def _pkg_patterns(go_files: list[str], module_root: Path) -> list[str]:
    """Return unique ./dir/... patterns relative to the module root."""
    seen: set[str] = set()
    patterns: list[str] = []
    for f in go_files:
        rel = Path(f).resolve().relative_to(module_root)
        pkg_dir = str(rel.parent)
        if pkg_dir not in seen:
            seen.add(pkg_dir)
            patterns.append(f"./{pkg_dir}/...")
    return patterns


def _run_golangci_lint(changed_files: ChangedFiles, diff_file: Path) -> list[Finding]:
    """Run golangci-lint on changed Go files and return Finding instances."""
    target_files = [f for f in changed_files.go if Path(f).is_file()]
    if not target_files:
        return []

    if not shutil.which("golangci-lint"):
        logger.warning("[ai-pr-review] WARNING: golangci-lint not found; skipping.")
        return []

    module_root = _find_module_root(target_files)
    if module_root is None:
        logger.warning("[ai-pr-review] WARNING: could not find go.mod; golangci-lint check skipped.")
        return []

    patterns = _pkg_patterns(target_files, module_root)

    with tempfile.TemporaryDirectory(prefix="golangci-lint-") as tmpdir:
        json_path = Path(tmpdir) / "output.json"
        try:
            result = subprocess.run(
                [
                    # Never read .golangci.yml from the pull request tree (GHSA-8f3w-g3p7-w3vj).
                    # A config can set output paths and load plugins. No base-ref config is used either.
                    "golangci-lint", "run", "--no-config",
                    f"--output.json.path={json_path}",
                    "--issues-exit-code=0",
                    *patterns,
                ],
                capture_output=True,
                text=True,
                timeout=_TIMEOUT_SECS,
                cwd=str(module_root),
                env=tool_env(extra=_go_env()),
            )
        except subprocess.TimeoutExpired as exc:
            logger.warning("[ai-pr-review] WARNING: golangci-lint timed out after %ss; skipping.", exc.timeout)
            return []
        except OSError as exc:
            logger.warning("[ai-pr-review] WARNING: golangci-lint failed to start: %s", exc)
            return []

        if result.returncode not in (0, 1):
            logger.warning(
                "[ai-pr-review] WARNING: golangci-lint exited %d; skipping.%s stderr: %s",
                result.returncode, _module_load_hint(result.stderr), result.stderr[:200],
            )
            return []

        # golangci-lint v2 has no combined "--out-format=json" flag (that v1
        # flag was removed); JSON must go to an explicit --output.json.path.
        # Writing to a real file, rather than parsing stdout, also sidesteps
        # v2's default text summary ("N issues:\n* linter: count") which is
        # written to stdout ALONGSIDE any format also requested on stdout,
        # producing invalid trailing-data JSON if the JSON output path were
        # itself set to "stdout". Verified empirically against golangci-lint
        # 2.13.1 (the version this image pins) this session.
        if not json_path.exists() or not json_path.stat().st_size:
            logger.warning(
                "[ai-pr-review] WARNING: golangci-lint produced no output. stderr: %s",
                result.stderr[:200],
            )
            return []

        try:
            data = json.loads(json_path.read_text())
        except json.JSONDecodeError as exc:
            logger.warning("[ai-pr-review] WARNING: golangci-lint produced non-JSON output: %s", exc)
            return []

    if not isinstance(data, dict):
        logger.warning("[ai-pr-review] WARNING: golangci-lint produced unexpected output structure; skipping.")
        return []

    issues = data.get("Issues") or []
    if not isinstance(issues, list):
        logger.warning("[ai-pr-review] WARNING: golangci-lint 'Issues' is not a list; skipping.")
        return []

    # Prepend module root prefix when it is not the CWD itself.
    # golangci-lint reports Pos.Filename relative to the module root.
    resolved_cwd = Path(".").resolve()
    if module_root != resolved_cwd:
        try:
            prefix = str(module_root.relative_to(resolved_cwd)) + "/"
        except ValueError:
            prefix = str(module_root) + "/"
    else:
        prefix = ""

    findings: list[Finding] = []
    for item in issues:
        if not isinstance(item, dict):
            continue
        linter = item.get("FromLinter") or ""
        text = item.get("Text") or ""
        pos = item.get("Pos") or {}
        filename = pos.get("Filename") or ""
        line = pos.get("Line") or None

        severity = "High" if linter in _HIGH_SEVERITY_LINTERS else "Medium"

        try:
            findings.append(
                Finding(
                    severity=severity,  # type: ignore[arg-type]
                    confidence=_CONFIDENCE,
                    source=_SOURCE,
                    file=prefix + filename,
                    line=line,
                    finding=f"{linter}: {text}",
                    remediation=f"Review the {linter} linter documentation for this issue.",
                    category="lint",
                )
            )
        except (ValueError, TypeError) as exc:
            logger.warning(
                "[ai-pr-review] WARNING: golangci-lint dropped malformed finding: %s; item=%r",
                exc, repr(item)[:200],
            )

    return findings
