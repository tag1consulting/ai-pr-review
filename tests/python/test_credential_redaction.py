"""Tests for redact_credentials URL handling (review of 679974a9, GHSA-54vm-c3rx-j87h)."""

from __future__ import annotations

import time

import pytest

from ai_pr_review.credential_redaction import REDACTED, redact_credentials


@pytest.mark.parametrize("token", [
    "ghp_" + "a1B2c3D4e5F6g7H8i9J0",
    "github_pat_" + "11ABCDEFG0abcdefghij",
    "glpat-" + "abcdefghij0123456789",
    "x" * 40,
    "ghp_" + "a1B2c3.D4~e5%2FF6+g7",
    "tok." * 10,
])
def test_a_token_used_as_the_whole_user_name_is_redacted(token: str) -> None:
    out = redact_credentials(f"remote: https://{token}@github.com/o/r.git")
    assert token not in out
    assert out == f"remote: https://{REDACTED}@github.com/o/r.git"


@pytest.mark.parametrize("url", [
    "https://alice@github.com/o/r.git",
    "ssh://git@github.com/o/r.git",
    "https://deploy-bot@example.com/x",
])
def test_a_short_user_name_alone_is_kept(url: str) -> None:
    assert redact_credentials(url) == url


def test_user_and_password_urls_are_still_redacted() -> None:
    assert redact_credentials("https://user:secretvalue@host/x") == f"https://{REDACTED}@host/x"


def test_a_long_dotted_run_is_not_quadratic() -> None:
    """64,000 characters of ``a.a.a.`` took 5.2 s before the scheme length was bounded."""
    text = "a." * 32000
    start = time.monotonic()
    assert redact_credentials(text) == text
    assert time.monotonic() - start < 1.0


@pytest.mark.parametrize("url", [
    "https://ghp_a1B2c3D4e5F6g7H8i9J0:@github.com/o/r.git",
    "https://:ghp_a1B2c3D4e5F6g7H8i9J0@github.com/o/r.git",
    "https://tok:@host/x",
    "https://:tok@host/x",
])
def test_an_empty_user_or_empty_password_url_is_redacted(url: str) -> None:
    out = redact_credentials(f"remote: {url}")
    assert out == f"remote: https://{REDACTED}@{url.split('@', 1)[1]}"


def test_an_empty_user_and_password_url_is_kept() -> None:
    assert redact_credentials("https://:@host/x") == "https://:@host/x"
