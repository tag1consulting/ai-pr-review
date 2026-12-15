#!/usr/bin/env python3
"""Fetch the tree-sitter parsers the engine uses into a directory, at image build time.

tree-sitter-language-pack 2.x ships no parsers. It downloads each one from the
project's GitHub releases the first time `get_language()` needs it. A review
container must not do that, because the job holds the provider API keys and the
VCS token. The Dockerfile runs this script in the builder stage, then points
TREE_SITTER_LANGUAGE_PACK_LIBS_DIR at the result in the final image.

The library does not check a parser file again when it loads it from LIBS_DIR
(a changed byte or a wrong `.sha256` file still loaded, tested against 2.2.0).
This script therefore checks every file against the `.sha256` file that the
download wrote, and fails the build on a mismatch or a missing parser.

Usage: bake_tree_sitter_parsers.py <destination-directory>
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
from pathlib import Path


def used_grammars() -> list[str]:
    """Return every grammar name the engine can ask the pack for, sorted."""
    from ai_pr_review.analyzers.native import docs_comments
    from ai_pr_review.context import treesitter

    names: set[str] = set(treesitter._LANG_TO_GRAMMAR.values())
    names.update(docs_comments._EXT_TO_GRAMMAR.values())
    names.update(docs_comments._LANGUAGE_LABEL_TO_GRAMMAR.values())
    return sorted(names)


def verify_libs(libs_dir: Path) -> list[Path]:
    """Check each parser file against its `.sha256` file. Return the verified files.

    Raises ValueError when a file has no checksum, or the checksum does not match.
    """
    parsers = sorted(p for p in libs_dir.iterdir() if p.is_file() and p.suffix != ".sha256")
    if not parsers:
        raise ValueError(f"no parser files in {libs_dir}")
    for parser in parsers:
        checksum_file = parser.with_name(parser.name + ".sha256")
        if not checksum_file.is_file():
            raise ValueError(f"{parser.name} has no .sha256 file")
        expected = checksum_file.read_text().split()[0].lower()
        actual = hashlib.sha256(parser.read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f"{parser.name}: sha256 is {actual}, expected {expected}")
    return parsers


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    dest = Path(argv[1])
    with tempfile.TemporaryDirectory() as cache:
        os.environ["TREE_SITTER_LANGUAGE_PACK_CACHE_DIR"] = cache
        from tree_sitter_language_pack import get_language

        grammars = used_grammars()
        for name in grammars:
            get_language(name)
            print(f"fetched {name}")
        libs_dirs = list(Path(cache).glob("**/libs"))
        if len(libs_dirs) != 1:
            print(f"ERROR: expected one libs directory, found {len(libs_dirs)}", file=sys.stderr)
            return 1
        try:
            parsers = verify_libs(libs_dirs[0])
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(libs_dirs[0], dest)
    print(f"baked {len(parsers)} parser files for {len(grammars)} grammars into {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
