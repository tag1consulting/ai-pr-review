"""File manifest construction.

Produces a typed ChangedFiles categorization and a text MANIFEST string
in the format consumed by agents.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from ai_pr_review.languages import detect_language, is_test_file

# Manifest-file basenames tracked for CVE/dependency analysis.
_MANIFEST_BASENAMES: frozenset[str] = frozenset(
    {
        "go.mod",
        "go.sum",
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "requirements.txt",
        "requirements-dev.txt",
        "requirements-test.txt",
        "Pipfile",
        "Pipfile.lock",
        "poetry.lock",
        "pyproject.toml",
        "uv.lock",
        "composer.json",
        "composer.lock",
        "Gemfile",
        "Gemfile.lock",
        "Cargo.toml",
        "Cargo.lock",
    }
)

_CONFIG_PATTERN = re.compile(
    r"\.(yml|yaml|json|toml|cfg|ini|env)$|Makefile$|Dockerfile$|\.github/"
)
_DOC_PATTERN = re.compile(r"\.(md|txt|rst)$")
# Kubernetes/Helm IaC heuristic — hoisted to module level alongside the other
# compiled patterns to avoid recompiling on every file in the loop.
_IAC_PATTERN = re.compile(r"(k8s|kubernetes|helm|charts?|manifests?)/.*\.(ya?ml)$")
# Dockerfile variant (e.g. Dockerfile.prod) — catches the dot-suffix form that
# the bare "Dockerfile" check above does not.
_DOCKERFILE_VARIANT_PATTERN = re.compile(r"Dockerfile\.")


def _is_option_like(path: str) -> bool:
    """True if any path component begins with '-'.

    Changed-file paths flow verbatim into analyzer argv. A path whose first
    component (or any component, after a leading './') starts with a dash would
    be parsed as a CLI flag rather than a filename — an argument-injection
    vector when an attacker controls the PR diff (e.g. a file named
    ``--autoload-file=evil.php`` reaching phpstan). Such names cannot be checked
    out by a normal git client anyway, so dropping them is safe.
    """
    return any(part.startswith("-") for part in path.split("/") if part)


def escapes_workspace(path: str) -> bool:
    """Does *path* look like it is inside the workspace but resolve to a file outside it?

    A changed file can be a symlink, or sit under a symlinked directory, that
    points at a file elsewhere on the runner. An analyzer would read that
    file, and a finding could quote its content in the posted review. A path
    that is outside the workspace by name is not checked here, because the
    changed-file list only holds paths from the diff. The workspace is the
    current directory. A path that does not exist (a deleted file) cannot
    escape.
    """
    root = os.path.abspath(os.getcwd())
    lexical = os.path.abspath(path)
    if lexical != root and not lexical.startswith(root + os.sep):
        return False
    real_root = os.path.realpath(root)
    real = os.path.realpath(path)
    return not (real == real_root or real.startswith(real_root + os.sep))


# At most this many per-path warnings for skipped links and .git paths in one call.
_MAX_SKIP_WARNINGS = 10


def link_or_git_reason(path: str) -> str | None:
    """Give the reason to skip *path*, or None when it is safe to read.

    A path with a ``.git`` component is skipped. A path that is a symlink, or
    sits under a symlinked directory, is skipped too, even when the link stays
    inside the workspace (a link can point at ``.git/config``). Each component
    is checked with ``lstat``, so no link is followed. The workspace is the
    current directory. A path that does not exist (a deleted file) is kept.
    """
    parts = [p for p in path.replace("\\", "/").split("/") if p not in ("", ".")]
    if ".git" in parts:
        return ".git path"
    root = os.path.abspath(os.getcwd())
    lexical = os.path.abspath(path)
    if not lexical.startswith(root + os.sep):
        return None
    current = root
    for part in os.path.relpath(lexical, root).split(os.sep):
        current = os.path.join(current, part)
        try:
            mode = os.lstat(current).st_mode
        except OSError:
            return None
        if stat.S_ISLNK(mode):
            return "symlink"
    return None


@dataclass
class ChangedFiles:
    """Categorized sets of changed file paths."""

    all_files: list[str] = field(default_factory=list)
    source: list[str] = field(default_factory=list)
    tests: list[str] = field(default_factory=list)
    config: list[str] = field(default_factory=list)
    docs: list[str] = field(default_factory=list)
    deps: list[str] = field(default_factory=list)

    # Typed per-language sets (used by analyzer bridge for file-type gating)
    shell: list[str] = field(default_factory=list)
    python: list[str] = field(default_factory=list)
    go: list[str] = field(default_factory=list)
    php: list[str] = field(default_factory=list)
    terraform: list[str] = field(default_factory=list)
    dockerfile: list[str] = field(default_factory=list)
    iac: list[str] = field(default_factory=list)
    js_ts: list[str] = field(default_factory=list)
    manifest_lockfile: list[str] = field(default_factory=list)

    @property
    def languages(self) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for f in self.all_files:
            ext = Path(f).suffix.lstrip(".")
            lang = detect_language(ext)
            if lang and lang not in seen:
                seen.add(lang)
                result.append(lang)
        return result


def parse_changed_files_payload(raw: list[object]) -> ChangedFiles:
    """Normalize the raw changed_files payload from compute and build ChangedFiles.

    Payload entries may be path strings or dicts with a "path" key (forward-compatible
    compute schema). Malformed entries are skipped with a warning.
    """
    import logging
    _log = logging.getLogger(__name__)
    paths: list[str] = []
    for entry in raw:
        if entry is None:
            _log.warning("Skipping malformed changed_files entry: %r", entry)
            continue
        path = (
            str(entry.get("path") or "") if isinstance(entry, dict) else str(entry)
        )
        if path:
            paths.append(path)
        else:
            _log.warning("Skipping malformed changed_files entry: %r", entry)
    return build_changed_files(paths)


def build_changed_files(file_list: list[str]) -> ChangedFiles:
    """Categorize a list of changed file paths."""
    import logging

    safe_files: list[str] = []
    skipped_links = 0
    for f in file_list:
        reason = link_or_git_reason(f)
        if reason is not None:
            skipped_links += 1
            if skipped_links <= _MAX_SKIP_WARNINGS:
                logging.getLogger(__name__).warning(
                    "[ai-pr-review] WARNING: skipping changed-file path (%s): %r", reason, f,
                )
            continue
        if _is_option_like(f):
            logging.getLogger(__name__).warning(
                "[ai-pr-review] WARNING: dropping option-like changed-file path "
                "from analyzer input (argument-injection guard): %r",
                f,
            )
            continue
        if escapes_workspace(f):
            logging.getLogger(__name__).warning(
                "[ai-pr-review] WARNING: dropping changed-file path that resolves "
                "outside the workspace (symlink guard): %r",
                f,
            )
            continue
        safe_files.append(f)
    if skipped_links > _MAX_SKIP_WARNINGS:
        logging.getLogger(__name__).warning(
            "[ai-pr-review] WARNING: skipped %d more changed-file paths (symlink or .git path)",
            skipped_links - _MAX_SKIP_WARNINGS,
        )

    cf = ChangedFiles(all_files=safe_files)

    for f in safe_files:
        basename = os.path.basename(f)
        ext = Path(f).suffix.lstrip(".")
        lang = detect_language(ext)

        if basename in _MANIFEST_BASENAMES:
            cf.manifest_lockfile.append(f)
            cf.deps.append(f)
            continue

        # Dockerfile (no extension)
        if basename == "Dockerfile" or _DOCKERFILE_VARIANT_PATTERN.search(basename):
            cf.dockerfile.append(f)
            cf.config.append(f)
            continue

        if is_test_file(f):
            cf.tests.append(f)
        elif _DOC_PATTERN.search(f):
            cf.docs.append(f)
        elif _CONFIG_PATTERN.search(f):
            cf.config.append(f)
        else:
            cf.source.append(f)

        # Per-language typed lists
        if lang == "Shell":
            cf.shell.append(f)
        elif lang == "Python":
            cf.python.append(f)
        elif lang == "Go":
            cf.go.append(f)
        elif lang == "PHP":
            cf.php.append(f)
        elif lang == "Terraform":
            cf.terraform.append(f)
        elif lang in ("JavaScript", "TypeScript"):
            cf.js_ts.append(f)

        # IaC: Kubernetes/Helm YAML heuristic
        if _IAC_PATTERN.search(f):
            cf.iac.append(f)

    return cf


def build_manifest_text(
    cf: ChangedFiles,
    base_ref: str,
    diff_label: str,
    diff_stat: str,
) -> str:
    """Produce the text MANIFEST string passed to agents."""
    languages_str = ", ".join(cf.languages) if cf.languages else "unknown"
    file_count = len(cf.all_files)

    lines = [
        f"BASE: {base_ref} | DIFF: {diff_label} | LANGUAGES: {languages_str} | FILES: {file_count} | {diff_stat}"
    ]

    def _fmt(label: str, items: list[str], limit: int) -> str:
        truncated = items[:limit]
        return f"{label}: {', '.join(truncated)}"

    if cf.source:
        lines.append("")
        lines.append(_fmt("Source", cf.source, 20))
    if cf.tests:
        lines.append(_fmt("Tests", cf.tests, 10))
    if cf.config:
        lines.append(_fmt("Config", cf.config, 10))
    if cf.docs:
        lines.append(_fmt("Docs", cf.docs, 10))

    return "\n".join(lines)
