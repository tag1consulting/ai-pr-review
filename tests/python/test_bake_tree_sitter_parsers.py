"""Tests for scripts/bake_tree_sitter_parsers.py and the Dockerfile settings that use it."""

from __future__ import annotations

import hashlib
import importlib.util
import json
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


def _write(directory: Path, name: str, data: bytes) -> str:
    (directory / name).write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def test_verify_against_lock_accepts_matching_files(tmp_path):
    expected = {
        "libtree_sitter_python.so": _write(tmp_path, "libtree_sitter_python.so", b"python"),
        "libtree_sitter_go.so": _write(tmp_path, "libtree_sitter_go.so", b"go"),
    }
    parsers = bake.verify_against_lock(tmp_path, expected)
    assert sorted(p.name for p in parsers) == sorted(expected)


def test_verify_against_lock_ignores_downloaded_sha256_files(tmp_path):
    """A .sha256 file comes from the same release as the parser, so it proves nothing."""
    expected = {"libtree_sitter_go.so": _write(tmp_path, "libtree_sitter_go.so", b"go")}
    (tmp_path / "libtree_sitter_go.so.sha256").write_text("0" * 64)
    assert [p.name for p in bake.verify_against_lock(tmp_path, expected)] == ["libtree_sitter_go.so"]


def test_verify_against_lock_rejects_a_changed_file_with_a_matching_sha256_file(tmp_path):
    """A changed release ships a matching pair. Only the committed hash catches it."""
    expected = {"libtree_sitter_go.so": hashlib.sha256(b"go").hexdigest()}
    (tmp_path / "libtree_sitter_go.so").write_bytes(b"go-replaced")
    (tmp_path / "libtree_sitter_go.so.sha256").write_text(hashlib.sha256(b"go-replaced").hexdigest())
    with pytest.raises(ValueError, match="sha256 is"):
        bake.verify_against_lock(tmp_path, expected)


def test_verify_against_lock_rejects_a_missing_file(tmp_path):
    expected = {"libtree_sitter_go.so": hashlib.sha256(b"go").hexdigest()}
    with pytest.raises(ValueError, match="missing: libtree_sitter_go.so"):
        bake.verify_against_lock(tmp_path, expected)


def test_verify_against_lock_rejects_an_extra_file(tmp_path):
    _write(tmp_path, "libtree_sitter_extra.so", b"extra")
    with pytest.raises(ValueError, match="not in the lock file: libtree_sitter_extra.so"):
        bake.verify_against_lock(tmp_path, {})


def test_lock_file_matches_the_dockerfile_pin():
    lock = json.loads((REPO_ROOT / "config" / "tree-sitter-parsers.lock.json").read_text())
    dockerfile = (REPO_ROOT / "Dockerfile").read_text()
    assert f"ARG TREE_SITTER_LANGUAGE_PACK_VERSION={lock['pack_version']}\n" in dockerfile


def test_lock_file_covers_both_image_platforms_with_the_same_parsers():
    lock = json.loads((REPO_ROOT / "config" / "tree-sitter-parsers.lock.json").read_text())
    assert set(lock["platforms"]) == {"linux-x86_64", "linux-aarch64"}
    names = [set(entry["files"]) for entry in lock["platforms"].values()]
    assert names[0] == names[1] and names[0]
    for entry in lock["platforms"].values():
        assert len(entry["bundle_sha256"]) == 64
        assert all(len(h) == 64 for h in entry["files"].values())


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
