"""Fault-injection tests for ai_pr_review/context/treesitter.py fail-soft paths."""

from __future__ import annotations

import logging
import sys
import types

import pytest


def test_missing_package_is_failsoft(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "tree_sitter_language_pack", None)
    sys.modules.pop("ai_pr_review.context.treesitter", None)

    from ai_pr_review.context.treesitter import extract_symbol_refs

    with caplog.at_level(logging.WARNING, logger="ai_pr_review.context.treesitter"):
        result = extract_symbol_refs("+def foo(): pass", "python")

    assert result == []
    assert any("[ai-pr-review] WARNING:" in r.message for r in caplog.records)


def test_grammar_load_failure_is_failsoft(monkeypatch, caplog):
    sys.modules.pop("ai_pr_review.context.treesitter", None)
    sys.modules.pop("tree_sitter_language_pack", None)

    mock_pack = types.ModuleType("tree_sitter_language_pack")

    def _raise(name):
        raise Exception("no grammar")

    mock_pack.get_language = _raise
    monkeypatch.setitem(sys.modules, "tree_sitter_language_pack", mock_pack)

    from ai_pr_review.context.treesitter import extract_symbol_refs

    with caplog.at_level(logging.WARNING, logger="ai_pr_review.context.treesitter"):
        result = extract_symbol_refs("+def foo(): pass", "python")

    assert result == []
    assert any("[ai-pr-review] WARNING:" in r.message for r in caplog.records)


def test_missing_tree_sitter_is_failsoft(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "tree_sitter", None)
    sys.modules.pop("ai_pr_review.context.treesitter", None)

    from ai_pr_review.context.treesitter import extract_symbol_refs

    with caplog.at_level(logging.WARNING, logger="ai_pr_review.context.treesitter"):
        result = extract_symbol_refs("+def foo(): pass", "python")

    assert result == []
    assert any("[ai-pr-review] WARNING:" in r.message for r in caplog.records)


@pytest.mark.network
def test_real_grammar_extracts_symbols():
    """Exercise the real Parser(get_language()) path, not a mock.

    With tree-sitter-language-pack 2.x the parser downloads on first use, so this
    test needs the network on a cold cache. The container image bakes the parsers
    in, and run `pytest -m "not network"` to skip it where there is no network.
    """
    pytest.importorskip("tree_sitter_language_pack")
    sys.modules.pop("ai_pr_review.context.treesitter", None)

    from ai_pr_review.context.treesitter import extract_symbol_refs

    refs = extract_symbol_refs("+def compute_total(items):\n+    return sum(items)", "python")

    assert any(r.name == "compute_total" for r in refs)
