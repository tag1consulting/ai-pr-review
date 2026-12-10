"""Ripgrep-based cross-file symbol definition lookup — E3.S2.

Uses ``rg`` (ripgrep) to locate definitions for referenced symbols across the
repo checkout.  Returns surrounding ±``lookup_lines`` lines per definition,
with a per-query 3-second timeout and a per-run query cap (``max_queries``,
200 by default in production via ``AI_CONTEXT_MAX_QUERIES`` / config.py's
``context_max_queries`` -- see ``lookup_definitions``'s own default below for
when nothing else overrides it).

Results are cached per run so the same symbol looked up by multiple agents
only triggers one ripgrep call.

Gated by ``AI_CONTEXT_ENRICHMENT=1`` — callers must check the flag.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from ai_pr_review.analyzers._env import tool_env
from ai_pr_review.context.treesitter import SymbolRef

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Maps language → file extensions for ripgrep --type-add / --glob filtering.
# Keeps searches language-constrained so Python refs don't grep JS files.
# ---------------------------------------------------------------------------
_LANG_EXTENSIONS: dict[str, list[str]] = {
    "python": ["py"],
    "typescript": ["ts", "tsx"],
    "tsx": ["ts", "tsx"],
    "javascript": ["js", "jsx", "mjs", "cjs"],
    "go": ["go"],
    "php": ["php", "module", "inc", "theme"],
    "ruby": ["rb", "rake", "gemspec"],
    "rust": ["rs"],
    "bash": ["sh", "bash"],
    "shell": ["sh", "bash"],
    "java": ["java"],
    "cpp": ["cpp", "cc", "cxx", "hpp", "h"],
    "c": ["c", "h"],
    # Extensions follow `languages.py` `_EXT_MAP`. They return the lookup that
    # GHSA-54vm-c3rx-j87h removed for languages with no entry.
    "kotlin": ["kt", "kts"],
    "swift": ["swift"],
    "csharp": ["cs"],
    "scala": ["scala", "sbt"],
    "terraform": ["tf", "tfvars"],
    "yaml": ["yaml", "yml"],
    "sql": ["sql"],
    "lua": ["lua"],
    "perl": ["pl", "pm"],
}

# Languages whose files are found by name, not by extension. A glob without a
# slash matches the base name, and the fixed excludes still drop hidden paths.
_LANG_NAME_GLOBS: dict[str, list[str]] = {
    "dockerfile": ["Dockerfile", "Dockerfile.*", "*.Dockerfile", "*.dockerfile"],
}


# Proximity tiers used for sorting/truncation across the context pipeline.
# Single source of truth — budget.py imports from here.
PROXIMITY_ORDER: dict[str, int] = {"same-file": 0, "same-package": 1, "repo": 2}
PROXIMITY_DEFAULT: int = 3  # for unknown/unset proximity values


@dataclass(frozen=True)
class Definition:
    """A symbol definition found by ripgrep."""

    symbol: str
    file: str   # relative to repo_root
    line: int   # 1-based
    snippet: str  # ±lookup_lines context
    proximity: str  # "same-file" | "same-package" | "repo"


@dataclass
class _LookupCache:
    """Per-run cache so each symbol is looked up at most once."""

    _store: dict[str, list[Definition]] = field(default_factory=dict)
    _queries: int = 0

    def get(self, key: str) -> list[Definition] | None:
        return self._store.get(key)

    def set(self, key: str, defs: list[Definition]) -> None:
        self._store[key] = defs
        self._queries += 1

    @property
    def query_count(self) -> int:
        return self._queries


# Module-level cache — reset via _reset_cache() by tests, and by
# tests/canary/consistency_eval.py (issue #806), the one caller outside the
# pytest suite: production never needs to reset this, since it runs one
# process per review and the cache dies with the process.
_cache = _LookupCache()


def _reset_cache() -> None:
    """Reset the per-run lookup cache.

    Called by tests, and by tests/canary/consistency_eval.py's harness
    before each context-enrichment-arm run (issue #806) -- that harness runs
    its entire corpus x arms x runs x models loop in one long-lived process,
    so without this reset the cap saturates on the first ref-heavy diff and
    silently starves every later diff/arm/run in the same process. Not
    called in production: one process per review means the cache never
    outlives the run it was populated for.
    """
    global _cache
    _cache = _LookupCache()


def _classify_proximity(
    def_file: str, changed_files: list[str]
) -> str:
    """Classify a definition's proximity relative to the changed files."""
    if def_file in changed_files:
        return "same-file"
    # Same package = same directory
    def_dir = str(Path(def_file).parent)
    for cf in changed_files:
        if str(Path(cf).parent) == def_dir:
            return "same-package"
    return "repo"


def _unsafe_under_root(file_path: Path, repo_root: Path) -> str | None:
    """Give the reason to refuse *file_path*, or None when it is safe to read.

    The path must sit under *repo_root* by name. No component may be hidden
    (this covers ``.git``) and no component may be a symlink. Each component is
    checked with ``lstat``, so no link is followed.
    """
    try:
        rel = file_path.relative_to(repo_root)
    except ValueError:
        return "outside the repository"
    if not rel.parts or any(p == ".." or p.startswith(".") for p in rel.parts):
        return "hidden or .git path"
    current = repo_root
    for part in rel.parts:
        current = current / part
        try:
            if stat.S_ISLNK(os.lstat(current).st_mode):
                return "symlink"
        except OSError:
            return "missing"
    return None


def _read_snippet(
    file_path: Path, lineno: int, lookup_lines: int, *, repo_root: Path | None = None
) -> str:
    """Read ±lookup_lines around lineno from file_path, safe against large files.

    Returns "" on OSError (file disappeared between ripgrep and read, permission
    issue, etc.) and logs at debug level.  Callers should treat an empty result
    as "no snippet available" and skip the Definition rather than emit an
    empty code fence into the <symbol-context> block.

    Also returns "" for a symlink or a ``.git`` path. With *repo_root*, every
    component under it is checked. The open itself never follows a final link.
    """
    if repo_root is not None:
        reason = _unsafe_under_root(file_path, repo_root)
    elif ".git" in file_path.parts or os.path.islink(file_path):
        reason = "symlink or .git path"
    else:
        reason = None
    if reason is not None:
        logger.debug("context enrichment: refusing snippet from %s (%s)", file_path, reason)
        return ""
    try:
        fd = os.open(file_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with open(fd, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError as exc:
        logger.debug(
            "context enrichment: could not read snippet from %s: %s",
            file_path, exc,
        )
        return ""
    start = max(0, lineno - 1 - lookup_lines)
    end = min(len(lines), lineno + lookup_lines)
    return "\n".join(lines[start:end])


def _glob_patterns(language: str) -> list[str]:
    """Include globs for *language*. Empty for a language with no entry.

    An empty result means no search runs, never an unrestricted search.
    """
    key = language.lower()
    globs = [f"--glob=*.{ext}" for ext in _LANG_EXTENSIONS.get(key, [])]
    globs.extend(f"--glob={name}" for name in _LANG_NAME_GLOBS.get(key, []))
    return globs


# Fixed excludes. They come after the include globs, and in ripgrep a later glob wins,
# so no ignore file or include glob can bring back a hidden path or the .git directory.
_EXCLUDE_GLOBS = (
    "--glob=!.git", "--glob=!.git/**", "--glob=!.*",
    # Dependency and build output, at any depth. `--no-ignore` removed the
    # .gitignore skip of these. On 11,100 files a search took 55 ms and wrote
    # 6.9 MB of JSON, and 3 ms with these excludes (measured 2026-12-05).
    *(
        f"--glob=!**/{name}/**"
        for name in ("node_modules", "vendor", "dist", "build", "target", "__pycache__")
    ),
)


def _parse_rg_json(stdout: str) -> list[tuple[str, int]]:
    """Return (path, line) for each match in ripgrep ``--json`` output.

    A path that is not valid UTF-8 comes as ``bytes`` and is skipped.
    """
    hits: list[tuple[str, int]] = []
    for raw in stdout.splitlines():
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "match":
            continue
        data = event.get("data")
        if not isinstance(data, dict):
            continue
        path = data.get("path")
        lineno = data.get("line_number")
        text = path.get("text") if isinstance(path, dict) else None
        if isinstance(text, str) and isinstance(lineno, int) and not isinstance(lineno, bool):
            hits.append((text, lineno))
    return hits


def lookup_definitions(
    refs: list[SymbolRef],
    repo_root: Path,
    changed_files: list[str],
    language: str = "",
    *,
    lookup_lines: int = 8,
    max_queries: int = 200,
    timeout_s: float = 3.0,
) -> list[Definition]:
    """Look up definitions for *refs* via ripgrep.

    Returns all found definitions, sorted by proximity (same-file first).
    Skips queries after *max_queries* to bound runtime.  All ripgrep errors
    are fail-soft: logged as WARNING, definition list truncated.
    """
    if not refs:
        return []

    rg = shutil.which("rg")
    if rg is None:
        logger.warning(
            "ripgrep (rg) not found; symbol lookup disabled. "
            "Install ripgrep to enable context enrichment."
        )
        return []

    repo_root = repo_root.resolve()
    glob_args = _glob_patterns(language)
    if not glob_args:
        logger.debug(
            "context enrichment: no file glob for language %r, symbol lookup skipped", language
        )
        return []
    all_defs: list[Definition] = []
    # Track how many candidate definitions we dropped because _read_snippet
    # could not produce a snippet (file disappeared, permission denied, etc.).
    # We log a single aggregate WARNING at the end if the rate is significant.
    skipped_no_snippet = 0
    total_candidates = 0

    for ref in refs:
        if _cache.query_count >= max_queries:
            logger.warning(
                "context enrichment: max_queries=%d reached; remaining symbols skipped",
                max_queries,
            )
            break

        # Include repo_root in the cache key — without it, two repos with a
        # function named `process` would share results in a long-lived process
        # (container reuse / future server mode).  Use NUL as separator since
        # it cannot appear in identifiers, language names, or POSIX paths.
        cache_key = f"{repo_root}\x00{ref.name}\x00{language}"
        cached = _cache.get(cache_key)
        if cached is not None:
            all_defs.extend(cached)
            continue

        # Build pattern: match definition-like lines (function/class/var decl)
        # Uses a broad pattern that works across languages; tree-sitter already
        # filtered to genuine identifiers so noise is low.
        pattern = rf"\b{re.escape(ref.name)}\b"

        # --json keeps a file name with a colon from being read as a line number.
        # --no-ignore stops an ignore file in the PR from changing what is searched.
        cmd = [
            rg,
            "--json",
            "--no-config",
            "--no-ignore",
            "--no-ignore-parent",
            "--no-follow",
            "--max-count=5",  # at most 5 matches per symbol
            *glob_args,
            *_EXCLUDE_GLOBS,
            "-e",
            pattern,
            "--",
            str(repo_root),
        ]

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                cwd=str(repo_root),
                env=tool_env(),
            )
        except subprocess.TimeoutExpired:
            logger.warning(
                "context enrichment: ripgrep timed out for symbol %r", ref.name
            )
            _cache.set(cache_key, [])
            continue
        except OSError as exc:
            logger.warning("context enrichment: ripgrep error for %r: %s", ref.name, exc)
            _cache.set(cache_key, [])
            continue

        # ripgrep exit codes: 0 = match, 1 = no match (normal), 2 = error.
        if result.returncode == 2:
            logger.warning(
                "context enrichment: ripgrep error (exit 2) for symbol %r: %s",
                ref.name,
                (result.stderr or "")[:200],
            )
            _cache.set(cache_key, [])
            continue

        defs: list[Definition] = []
        for abs_file, lineno in _parse_rg_json(result.stdout):
            abs_path = Path(abs_file)
            # Security: the file must sit under repo_root by name, with no hidden
            # or .git component and no symlink on the way, and resolve inside it.
            if _unsafe_under_root(abs_path, repo_root) is not None:
                continue
            try:
                abs_path.resolve().relative_to(repo_root)
            except ValueError:
                continue
            rel_file = str(abs_path.relative_to(repo_root))

            total_candidates += 1
            snippet = _read_snippet(abs_path, lineno, lookup_lines, repo_root=repo_root)
            if not snippet:
                # Skip definitions with no readable snippet — emitting an
                # empty code fence into the <symbol-context> block would
                # be pure noise.  We aggregate the skip count and emit a
                # single WARNING below if the rate is high.
                skipped_no_snippet += 1
                continue
            proximity = _classify_proximity(rel_file, changed_files)
            defs.append(
                Definition(
                    symbol=ref.name,
                    file=rel_file,
                    line=lineno,
                    snippet=snippet,
                    proximity=proximity,
                )
            )

        _cache.set(cache_key, defs)
        all_defs.extend(defs)

    # If we dropped a significant fraction of candidates because their files
    # were unreadable, surface that as a single WARNING.  Per-file DEBUG logs
    # in _read_snippet already record the individual paths.
    if total_candidates >= 4 and skipped_no_snippet * 2 >= total_candidates:
        logger.warning(
            "context enrichment: dropped %d of %d candidate definitions "
            "(unreadable snippets) — context block may be sparse",
            skipped_no_snippet, total_candidates,
        )

    # Sort: same-file → same-package → repo
    all_defs.sort(key=lambda d: PROXIMITY_ORDER.get(d.proximity, PROXIMITY_DEFAULT))
    return all_defs
