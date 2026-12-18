#!/usr/bin/env python3
"""Fetch the tree-sitter parsers the engine uses into a directory, at image build time.

tree-sitter-language-pack 2.x ships no parsers. It downloads each one from the
project's GitHub releases the first time `get_language()` needs it. A review
container must not do that, because the job holds the provider API keys and the
VCS token. The Dockerfile runs this script in the builder stage, then points
TREE_SITTER_LANGUAGE_PACK_LIBS_DIR at the result in the final image.

The library does not check a parser file again when it loads it from LIBS_DIR
(a changed byte or a wrong `.sha256` file still loaded, tested against 2.2.0).
The `.sha256` files that the library downloads come from the same release as the
parsers, so they cannot detect a changed release. Loading a parser also runs its
native code. This script therefore never calls `get_language()` before it has
checked the files. It downloads the platform bundle itself, compares the bundle
SHA-256 with config/tree-sitter-parsers.lock.json, extracts only the files named
there, and compares each file with its committed SHA-256. The build fails on a
missing, extra or different file, or when the installed pack version is not the
locked one. Only after that does it load every grammar the engine uses from the
baked directory, in a separate process with downloads switched off, to prove that
none is missing.

Usage:
    bake_tree_sitter_parsers.py <destination-directory>
        Download the bundle for this platform, check it against the lock file,
        write the parser files, then load every used grammar from them.
        Needs the `zstd` program.
    bake_tree_sitter_parsers.py --print-lock
        Print a new lock file for the installed pack version. Run it only on a
        maintainer machine, because it uses the pack's own download and so loads
        parsers from the release that the new lock file will then trust. For the
        other platform it downloads the bundle, checks it against the manifest
        SHA-256, and hashes the same file names in it. Needs `zstd` too.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import io
import json
import os
import platform
import shutil
import subprocess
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


_BUNDLE_URL_PREFIX = "https://github.com/xberg-io/tree-sitter-language-pack/releases/download/"


def _download_bundle(url: str) -> bytes:
    if not url.startswith(_BUNDLE_URL_PREFIX):
        raise ValueError(f"refusing to download from {url}")
    # The URL starts with the fixed https release prefix (checked above), so it cannot be a file: URL.
    with urllib.request.urlopen(url, timeout=120) as response:
        data: bytes = response.read()
    return data


def _untar_zst(data: bytes) -> tarfile.TarFile:
    """Decompress a `.tar.zst` bundle in memory with the `zstd` program. Nothing is executed."""
    # A fixed argument list (no shell) that runs the `zstd` program from the builder image.
    proc = subprocess.run(["zstd", "-dc"], input=data, capture_output=True, check=True)
    return tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:")


def _smoke_load(libs_dir: Path, grammars: list[str]) -> None:
    """Load every grammar from the baked directory in a child process, with downloads off."""
    code = (
        "import sys\n"
        "from tree_sitter_language_pack import get_language\n"
        "for name in sys.argv[1:]:\n"
        "    get_language(name)\n"
    )
    with tempfile.TemporaryDirectory() as cache:
        env = {
            **os.environ,
            "TREE_SITTER_LANGUAGE_PACK_LIBS_DIR": str(libs_dir),
            "TREE_SITTER_LANGUAGE_PACK_CACHE_DIR": cache,
            "TREE_SITTER_LANGUAGE_PACK_MANIFEST_URL": "file:///nonexistent/manifest.json",
        }
        subprocess.run([sys.executable, "-c", code, *grammars], env=env, check=True)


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
    entry = platforms[plat]
    expected: dict[str, str] = entry["files"]
    try:
        data = _download_bundle(entry["bundle_url"])
        actual = _sha256(data)
        if actual != entry["bundle_sha256"]:
            raise ValueError(f"bundle sha256 is {actual}, lock file has {entry['bundle_sha256']}")
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True)
        with _untar_zst(data) as tar:
            for name in sorted(expected):
                member = tar.extractfile(f"./{name}")
                if member is None:
                    raise ValueError(f"missing from the bundle: {name}")
                (dest / name).write_bytes(member.read())
        parsers = verify_against_lock(dest, expected)
    except (ValueError, OSError, subprocess.CalledProcessError, tarfile.TarError, KeyError) as exc:
        shutil.rmtree(dest, ignore_errors=True)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    # Only now, after every file matched, load the parsers (in a child process).
    grammars = used_grammars()
    try:
        _smoke_load(dest, grammars)
    except subprocess.CalledProcessError:
        shutil.rmtree(dest, ignore_errors=True)
        print("ERROR: a used grammar did not load from the baked directory", file=sys.stderr)
        return 1
    print(f"baked {len(parsers)} verified parser files for {plat}, {len(grammars)} grammars load")
    return 0


def _bundle_hashes(url: str, bundle_sha256: str, names: list[str]) -> dict[str, str]:
    """Download a platform bundle, check it against the manifest SHA-256, hash named files."""
    data = _download_bundle(url)
    actual = _sha256(data)
    if actual != bundle_sha256:
        raise ValueError(f"bundle {url}: sha256 is {actual}, manifest has {bundle_sha256}")
    hashes: dict[str, str] = {}
    with _untar_zst(data) as tar:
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
        platforms[plat] = {
            "bundle_url": entry["url"],
            "bundle_sha256": entry["sha256"],
            "files": dict(sorted(files.items())),
        }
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
