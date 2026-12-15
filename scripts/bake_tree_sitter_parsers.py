#!/usr/bin/env python3
"""Fetch the tree-sitter parsers the engine uses into a directory, at image build time.

tree-sitter-language-pack 2.x ships no parsers. It downloads each one from the
project's GitHub releases the first time `get_language()` needs it. A review
container must not do that, because the job holds the provider API keys and the
VCS token. The Dockerfile runs this script in the builder stage, then points
TREE_SITTER_LANGUAGE_PACK_LIBS_DIR at the result in the final image.

The library does not check a parser file again when it loads it from LIBS_DIR
(a changed byte or a wrong `.sha256` file still loaded, tested against 2.2.0).
The `.sha256` files that the download writes come from the same release as the
parsers, so they cannot detect a changed release. This script therefore compares
every parser file with the SHA-256 values committed in
config/tree-sitter-parsers.lock.json (per platform, for one exact pack version).
The build fails on a missing, extra or different file, or when the installed pack
version is not the locked one.

Usage:
    bake_tree_sitter_parsers.py <destination-directory>
        Fetch the parsers, check them against the lock file, copy the parser files.
    bake_tree_sitter_parsers.py --print-lock
        Print a new lock file for the installed pack version. It fetches the parsers
        for this machine, then downloads the other platform's bundle, checks the
        bundle against the manifest SHA-256, and hashes the same file names in it.
        Needs Python 3.14 or later for the zstd tar support.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import io
import json
import os
import platform
import shutil
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

LOCK_PATH = Path(__file__).resolve().parent.parent / "config" / "tree-sitter-parsers.lock.json"
PLATFORMS = ("linux-x86_64", "linux-aarch64")
_MACHINES = {"x86_64": "linux-x86_64", "amd64": "linux-x86_64", "aarch64": "linux-aarch64", "arm64": "linux-aarch64"}


def used_grammars() -> list[str]:
    """Return every grammar name the engine can ask the pack for, sorted."""
    from ai_pr_review.analyzers.native import docs_comments
    from ai_pr_review.context import treesitter

    names: set[str] = set(treesitter._LANG_TO_GRAMMAR.values())
    names.update(docs_comments._EXT_TO_GRAMMAR.values())
    names.update(docs_comments._LANGUAGE_LABEL_TO_GRAMMAR.values())
    return sorted(names)


def current_platform() -> str:
    """Return the lock-file platform key for this machine, or raise ValueError."""
    machine = platform.machine().lower()
    if platform.system() != "Linux" or machine not in _MACHINES:
        raise ValueError(f"unsupported platform: {platform.system()} {platform.machine()}")
    return _MACHINES[machine]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parser_files(libs_dir: Path) -> dict[str, Path]:
    """Return the parser files in a directory by name. The `.sha256` files are not parsers."""
    return {p.name: p for p in sorted(libs_dir.iterdir()) if p.is_file() and p.suffix != ".sha256"}


def verify_against_lock(libs_dir: Path, expected: dict[str, str]) -> list[Path]:
    """Check the parser files in `libs_dir` against `expected` (file name to SHA-256).

    Raises ValueError for a missing file, an extra file, or a different hash.
    """
    found = parser_files(libs_dir)
    problems: list[str] = []
    problems += [f"missing: {name}" for name in sorted(set(expected) - set(found))]
    problems += [f"not in the lock file: {name}" for name in sorted(set(found) - set(expected))]
    for name in sorted(set(found) & set(expected)):
        actual = _sha256(found[name].read_bytes())
        if actual != expected[name].lower():
            problems.append(f"{name}: sha256 is {actual}, lock file has {expected[name]}")
    if problems:
        raise ValueError("; ".join(problems))
    return list(found.values())


def load_lock(path: Path | None = None) -> dict[str, object]:
    path = path or LOCK_PATH
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or "pack_version" not in data or "platforms" not in data:
        raise ValueError(f"{path} is not a valid lock file")
    return data


def _fetch_grammars(cache: str) -> Path:
    """Download every used grammar into `cache`. Return the pack's libs directory."""
    os.environ["TREE_SITTER_LANGUAGE_PACK_CACHE_DIR"] = cache
    from tree_sitter_language_pack import get_language

    for name in used_grammars():
        get_language(name)
        print(f"fetched {name}", file=sys.stderr)
    libs_dirs = list(Path(cache).glob("**/libs"))
    if len(libs_dirs) != 1:
        raise ValueError(f"expected one libs directory, found {len(libs_dirs)}")
    return libs_dirs[0]


def bake(dest: Path) -> int:
    pack_version = importlib.metadata.version("tree-sitter-language-pack")
    lock = load_lock()
    if lock["pack_version"] != pack_version:
        print(
            f"ERROR: lock file is for tree-sitter-language-pack {lock['pack_version']}, "
            f"installed is {pack_version}. Run --print-lock and commit the result.",
            file=sys.stderr,
        )
        return 1
    plat = current_platform()
    platforms = lock["platforms"]
    assert isinstance(platforms, dict)
    expected = platforms[plat]["files"]
    with tempfile.TemporaryDirectory() as cache:
        libs_dir = _fetch_grammars(cache)
        try:
            parsers = verify_against_lock(libs_dir, expected)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True)
        for parser in parsers:
            shutil.copy2(parser, dest / parser.name)
    print(f"baked {len(parsers)} parser files for {plat} into {dest}")
    return 0


def _bundle_hashes(url: str, bundle_sha256: str, names: list[str]) -> dict[str, str]:
    """Download a platform bundle, check it against the manifest SHA-256, hash named files."""
    with urllib.request.urlopen(url, timeout=120) as response:  # noqa: S310 - fixed https release URL
        data = response.read()
    actual = _sha256(data)
    if actual != bundle_sha256:
        raise ValueError(f"bundle {url}: sha256 is {actual}, manifest has {bundle_sha256}")
    hashes: dict[str, str] = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:zst") as tar:  # type: ignore[call-overload]
        for name in names:
            member = tar.extractfile(f"./{name}")
            if member is None:
                raise ValueError(f"{name} is not in {url}")
            hashes[name] = _sha256(member.read())
    return hashes


def print_lock() -> int:
    pack_version = importlib.metadata.version("tree-sitter-language-pack")
    here = current_platform()
    with tempfile.TemporaryDirectory() as cache:
        libs_dir = _fetch_grammars(cache)
        names = sorted(parser_files(libs_dir))
        local = {name: _sha256(path.read_bytes()) for name, path in parser_files(libs_dir).items()}
        manifest = json.loads(next(Path(cache).glob("**/manifest.json")).read_text())
    platforms: dict[str, object] = {}
    for plat in PLATFORMS:
        entry = manifest["platforms"][plat]
        files = local if plat == here else _bundle_hashes(entry["url"], entry["sha256"], names)
        platforms[plat] = {"bundle_sha256": entry["sha256"], "files": dict(sorted(files.items()))}
    print(json.dumps({"pack_version": pack_version, "platforms": platforms}, indent=2) + "\n", end="")
    return 0


def main(argv: list[str]) -> int:
    if argv[1:] == ["--print-lock"]:
        return print_lock()
    if len(argv) != 2 or argv[1].startswith("-"):
        print(__doc__, file=sys.stderr)
        return 2
    return bake(Path(argv[1]))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
