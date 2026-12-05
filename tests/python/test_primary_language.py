"""Language key that context enrichment uses (symbol lookup and tree-sitter)."""

from __future__ import annotations

import pytest

from ai_pr_review.agents.dispatch import _detect_primary_language
from ai_pr_review.context.symbols import _glob_patterns
from ai_pr_review.context.treesitter import _LANG_TO_GRAMMAR


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (["src/a.cpp", "src/a.hpp"], "cpp"),
        (["x.h"], "cpp"),
        (["Dockerfile"], "dockerfile"),
        (["build/Dockerfile.prod"], "dockerfile"),
        (["app.Dockerfile"], "dockerfile"),
        (["svc/app.dockerfile"], "dockerfile"),
        (["a.py", "b.py", "Dockerfile"], "python"),
        (["README"], ""),
        (["notDockerfile.txt"], ""),
    ],
)
def test_primary_language_key(files: list[str], expected: str) -> None:
    assert _detect_primary_language(files) == expected


@pytest.mark.parametrize("files", [["a.cpp"], ["Dockerfile"], ["m.kt"], ["a.cs"], ["a.sh"]])
def test_every_detected_key_has_a_grammar_and_a_glob(files: list[str]) -> None:
    key = _detect_primary_language(files)
    assert key in _LANG_TO_GRAMMAR
    assert _glob_patterns(key)
