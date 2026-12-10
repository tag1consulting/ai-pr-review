"""Analyzer config read from the base ref, never from the pull request tree.

The checked-out workspace holds the pull request's own changes. A config file
there is written by the PR author, so an analyzer must not load it
(GHSA-8f3w-g3p7-w3vj). This module reads a config file from
``refs/remotes/origin/<base>`` instead, the same way ``policy.yml`` is read,
and writes a copy into a temp directory outside the workspace. The analyzer
then gets that copy by an explicit path, with its own config lookup turned off.

The base ref is set once per run by ``configure_base_ref``. A module value is
used, not a contextvar, because analyzers run in ``anyio.to_thread`` workers.
With no base ref (for example a run that is not a pull request review), every
read returns None and each analyzer uses its built-in defaults.
"""

from __future__ import annotations

import atexit
import logging
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from ai_pr_review.analyzers._env import GIT_SAFE_ARGS, git_env

logger = logging.getLogger(__name__)

# A config file larger than this is not used.
MAX_CONFIG_BYTES = 256 * 1024
_GIT_TIMEOUT_SECS = 15
# git tree entry modes for a regular file. A symlink (120000) or a submodule is never read.
_FILE_MODES = frozenset({"100644", "100755"})

_lock = threading.Lock()
_base_ref = ""
_run_dir: str | None = None
_warned_ls_tree = False


def configure_base_ref(ref: str) -> None:
    """Set the run-wide base ref. Call once, before any analyzer launch."""
    global _base_ref, _warned_ls_tree
    with _lock:
        _base_ref = ref or ""
        _warned_ls_tree = False


def base_ref() -> str:
    """The base ref of this run, or "" when there is none."""
    return _base_ref


def _ref_spec(path: str) -> str:
    return f"refs/remotes/origin/{_base_ref}:{path}"


def _is_regular_file(path: str) -> bool:
    """True when *path* is a regular file at the base ref (not a symlink or a directory)."""
    parent, _, name = path.rpartition("/")
    entries = _ls_tree(parent)
    return entries.get(name) in _FILE_MODES


def _ls_tree(directory: str) -> dict[str, str]:
    """Map each entry name in *directory* at the base ref to its git mode."""
    if not _base_ref:
        return {}
    treeish = f"refs/remotes/origin/{_base_ref}"
    target = f"{directory}/" if directory else "."
    try:
        proc = subprocess.run(
            ["git", *GIT_SAFE_ARGS, "ls-tree", "-z", treeish, "--", target],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECS,
            env=git_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("[ai-pr-review] WARNING: could not list %s at the base ref: %s", target, exc)
        return {}
    if proc.returncode != 0:
        global _warned_ls_tree
        if not _warned_ls_tree:  # one line per run, not one per config file name
            _warned_ls_tree = True
            logger.warning(
                "[ai-pr-review] WARNING: could not list %s at the base ref (git exited %d); "
                "analyzers use their default config.",
                treeish, proc.returncode,
            )
        return {}
    entries: dict[str, str] = {}
    for line in proc.stdout.split("\0"):
        meta, sep, full = line.partition("\t")
        if not sep:
            continue
        mode = meta.split(" ", 1)[0]
        entries[full.rpartition("/")[2]] = mode
    return entries


def read_base_bytes(path: str, max_bytes: int = MAX_CONFIG_BYTES) -> bytes | None:
    """Return the raw bytes of *path* at the base ref, or None.

    None when there is no base ref, the file does not exist there, it is not a
    regular file (a symlink is refused), or it is larger than *max_bytes*.
    """
    if not _base_ref:
        return None
    if not _is_regular_file(path):
        return None
    try:
        proc = subprocess.run(
            ["git", *GIT_SAFE_ARGS, "show", _ref_spec(path)],
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECS,
            env=git_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("[ai-pr-review] WARNING: could not read %s from the base ref: %s", path, exc)
        return None
    if proc.returncode != 0:
        return None
    if len(proc.stdout) > max_bytes:
        logger.warning(
            "[ai-pr-review] WARNING: %s on the base ref is larger than %d bytes; not using it.",
            path, max_bytes,
        )
        return None
    return bytes(proc.stdout)


def read_base_file(path: str) -> str | None:
    """Return the text of *path* at the base ref, or None.

    None in the cases of ``read_base_bytes``, and when the file is not UTF-8 text.
    """
    data = read_base_bytes(path)
    if data is None:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        logger.warning("[ai-pr-review] WARNING: %s on the base ref is not UTF-8 text; not using it.", path)
        return None


def list_base_dir(directory: str) -> list[str]:
    """Return the names of the regular files directly in *directory* at the base ref, sorted."""
    return sorted(name for name, mode in _ls_tree(directory).items() if mode in _FILE_MODES)


def _cleanup_run_dir() -> None:
    global _run_dir
    with _lock:
        path, _run_dir = _run_dir, None
    if path:
        shutil.rmtree(path, ignore_errors=True)


def config_dir(prefix: str) -> Path:
    """Return a new, empty directory for one analyzer's config copy.

    It sits under one temp directory per run, outside the workspace, and is
    removed at exit.
    """
    global _run_dir
    with _lock:
        if _run_dir is None or not os.path.isdir(_run_dir):
            _run_dir = tempfile.mkdtemp(prefix="ai-pr-review-config-")
            atexit.register(_cleanup_run_dir)
        parent = _run_dir
    return Path(tempfile.mkdtemp(prefix=f"{prefix}-", dir=parent))


def materialize(prefix: str, name: str, content: str | bytes) -> Path:
    """Write *content* as *name* in a new config directory and return the file path."""
    target = config_dir(prefix) / name
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content, encoding="utf-8")
    return target
