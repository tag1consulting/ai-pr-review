"""Tests for scripts/bake_tree_sitter_parsers.py and the Dockerfile settings that use it."""

from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "bake_tree_sitter_parsers", REPO_ROOT / "scripts" / "bake_tree_sitter_parsers.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bake = _load_script()


def _write_parser(directory: Path, name: str, data: bytes, *, checksum: str | None = None) -> Path:
    parser = directory / name
    parser.write_bytes(data)
    digest = checksum if checksum is not None else hashlib.sha256(data).hexdigest()
    (directory / (name + ".sha256")).write_text(digest + "\n")
    return parser


def test_verify_libs_accepts_matching_checksums(tmp_path):
    _write_parser(tmp_path, "libtree_sitter_python.so", b"python")
    _write_parser(tmp_path, "libtree_sitter_go.so", b"go")
    parsers = bake.verify_libs(tmp_path)
    assert [p.name for p in parsers] == ["libtree_sitter_go.so", "libtree_sitter_python.so"]


def test_verify_libs_rejects_a_changed_file(tmp_path):
    parser = _write_parser(tmp_path, "libtree_sitter_python.so", b"python")
    parser.write_bytes(b"python-tampered")
    with pytest.raises(ValueError, match="sha256 is"):
        bake.verify_libs(tmp_path)


def test_verify_libs_rejects_a_wrong_checksum_file(tmp_path):
    _write_parser(tmp_path, "libtree_sitter_python.so", b"python", checksum="0" * 64)
    with pytest.raises(ValueError, match="sha256 is"):
        bake.verify_libs(tmp_path)


def test_verify_libs_rejects_a_file_with_no_checksum(tmp_path):
    (tmp_path / "libtree_sitter_python.so").write_bytes(b"python")
    with pytest.raises(ValueError, match="no .sha256 file"):
        bake.verify_libs(tmp_path)


def test_verify_libs_rejects_an_empty_directory(tmp_path):
    with pytest.raises(ValueError, match="no parser files"):
        bake.verify_libs(tmp_path)


def test_used_grammars_covers_every_grammar_table():
    pytest.importorskip("tree_sitter")
    from ai_pr_review.analyzers.native import docs_comments
    from ai_pr_review.context import treesitter

    names = bake.used_grammars()
    assert names == sorted(set(names))
    assert {"python", "tsx", "typescript", "bash", "cpp"} <= set(names)
    for table in (
        treesitter._LANG_TO_GRAMMAR,
        docs_comments._EXT_TO_GRAMMAR,
        docs_comments._LANGUAGE_LABEL_TO_GRAMMAR,
    ):
        assert set(table.values()) <= set(names)


def test_dockerfile_pins_the_pack_and_loads_parsers_from_the_image():
    text = (REPO_ROOT / "Dockerfile").read_text()
    assert "ARG TREE_SITTER_LANGUAGE_PACK_VERSION=" in text
    assert '"tree-sitter-language-pack==${TREE_SITTER_LANGUAGE_PACK_VERSION}"' in text
    assert "bake_tree_sitter_parsers.py /opt/tree-sitter-parsers" in text
    assert "ENV TREE_SITTER_LANGUAGE_PACK_LIBS_DIR=/opt/tree-sitter-parsers" in text
    # A parser missing from LIBS_DIR must fail at once, not fetch from the network.
    assert "ENV TREE_SITTER_LANGUAGE_PACK_MANIFEST_URL=file:///" in text
