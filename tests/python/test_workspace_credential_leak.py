"""Regression tests for GHSA-54vm-c3rx-j87h.

A changed file, a ripgrep hit or a context snippet must never carry the content
of ``.git/config`` (or any other file reached through a symlink) into a prompt.
Credential strings that do reach a prompt are redacted. All credential values
in this file are fake.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import shutil
import subprocess
from pathlib import Path

import pytest

from ai_pr_review.context import symbols
from ai_pr_review.context.symbols import _read_snippet, _reset_cache, lookup_definitions
from ai_pr_review.context.treesitter import SymbolRef
from ai_pr_review.credential_redaction import REDACTED, redact_credentials
from ai_pr_review.llm import client
from ai_pr_review.llm.base import LLMRequest, LLMResponse
from ai_pr_review.manifest import build_changed_files

_FAKE_TOKEN = "FAKEfakeFAKEfakeFAKEfake0123456789"
_FAKE_BLOB = base64.b64encode(f"x-access-token:{_FAKE_TOKEN}".encode()).decode()
_CONFIG = (
    "[core]\n"
    "\trepositoryformatversion = 0\n"
    '[http "https://github.com/"]\n'
    f"\textraheader = AUTHORIZATION: basic {_FAKE_BLOB}\n"
)
# Line 4 of _CONFIG holds the credential.
_CRED_LINE = 4

needs_rg = pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")


def _sym(name: str) -> SymbolRef:
    return SymbolRef(name=name, kind="identifier", line=1)


def _workspace(root: Path) -> Path:
    root.mkdir()
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text(_CONFIG)
    return root


def _no_credential(text: str) -> bool:
    return "AUTHORIZATION" not in text and _FAKE_BLOB not in text and _FAKE_TOKEN not in text


# ---------------------------------------------------------------------------
# manifest: changed-file list
# ---------------------------------------------------------------------------


def test_changed_symlink_to_git_config_is_dropped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _workspace(tmp_path / "ws")
    (ws / "leak.py").symlink_to(".git/config")
    (ws / "real.py").write_text("x = 1\n")
    monkeypatch.chdir(ws)
    cf = build_changed_files(["leak.py", "real.py"])
    assert cf.all_files == ["real.py"]
    assert "leak.py" not in cf.python


def test_changed_file_under_symlinked_dir_is_dropped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _workspace(tmp_path / "ws")
    (ws / "src").mkdir()
    (ws / "src" / "a.py").write_text("x = 1\n")
    (ws / "alias").symlink_to("src", target_is_directory=True)
    monkeypatch.chdir(ws)
    cf = build_changed_files(["alias/a.py", "src/a.py"])
    assert cf.all_files == ["src/a.py"]


def test_changed_path_inside_git_dir_is_dropped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _workspace(tmp_path / "ws")
    monkeypatch.chdir(ws)
    cf = build_changed_files([".git/config", "sub/.git/config", "./.git/HEAD", "ok.py"])
    assert cf.all_files == ["ok.py"]


def test_skipped_path_warnings_are_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ws = _workspace(tmp_path / "ws")
    names = [f"l{i}.py" for i in range(40)]
    for name in names:
        (ws / name).symlink_to(".git/config")
    monkeypatch.chdir(ws)
    with caplog.at_level(logging.WARNING, logger="ai_pr_review.manifest"):
        cf = build_changed_files(names)
    assert cf.all_files == []
    assert 1 <= len(caplog.records) <= 11


# ---------------------------------------------------------------------------
# symbols: ripgrep lookup and snippet reads
# ---------------------------------------------------------------------------


@needs_rg
def test_symlink_hit_via_colon_file_name_never_reads_git_config(tmp_path: Path) -> None:
    ws = _workspace(tmp_path / "ws")
    (ws / "leak").symlink_to(".git/config")
    colon_name = f"leak:{_CRED_LINE}:x.py"
    (ws / colon_name).write_text("def secret_symbol_xyz():\n    pass\n")
    _reset_cache()
    defs = lookup_definitions([_sym("secret_symbol_xyz")], ws, ["caller.py"], language="python")
    assert all(_no_credential(d.snippet) for d in defs)
    # The colon file name parses as one path, with the real line number.
    assert [(d.file, d.line) for d in defs] == [(colon_name, 1)]


@needs_rg
@pytest.mark.parametrize("ignore_file", [".ignore", ".gitignore", ".rgignore"])
@pytest.mark.parametrize("language", ["python", "terraform", ""])
def test_ignore_file_cannot_unhide_git_dir(tmp_path: Path, ignore_file: str, language: str) -> None:
    ws = _workspace(tmp_path / "ws")
    (ws / ignore_file).write_text("!.git/\n!.hidden/\n")
    (ws / ".git" / "hook.py").write_text("extraheader = 1\n")
    (ws / ".hidden").mkdir()
    (ws / ".hidden" / "x.py").write_text("extraheader = 2\n")
    (ws / "main.tf").write_text('variable "extraheader" {}\n')
    _reset_cache()
    defs = lookup_definitions([_sym("extraheader")], ws, ["main.tf"], language=language)
    assert all(_no_credential(d.snippet) for d in defs)
    assert all(not any(part.startswith(".") for part in Path(d.file).parts) for d in defs)


@pytest.mark.parametrize("language", ["terraform", "xyzzy", ""])
def test_unknown_language_never_runs_an_unrestricted_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "")

    monkeypatch.setattr(symbols.shutil, "which", lambda _name: "/usr/bin/rg")
    monkeypatch.setattr(symbols.subprocess, "run", _fake_run)
    _reset_cache()
    lookup_definitions([_sym("extraheader")], tmp_path, [], language=language)
    for cmd in calls:
        includes = [a for a in cmd if a.startswith("--glob=") and not a.startswith("--glob=!")]
        assert includes, cmd


def test_rg_command_uses_fixed_excludes_and_machine_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "")

    monkeypatch.setattr(symbols.shutil, "which", lambda _name: "/usr/bin/rg")
    monkeypatch.setattr(symbols.subprocess, "run", _fake_run)
    _reset_cache()
    lookup_definitions([_sym("my_func")], tmp_path, [], language="python")
    (cmd,) = calls
    for flag in ("--json", "--no-ignore", "--no-ignore-parent", "--glob=!.git", "--glob=!.*"):
        assert flag in cmd
    # Excludes come after the language glob, so they win in ripgrep.
    assert cmd.index("--glob=!.*") > cmd.index("--glob=*.py")


def test_read_snippet_refuses_symlink(tmp_path: Path) -> None:
    ws = _workspace(tmp_path / "ws")
    (ws / "leak.py").symlink_to(".git/config")
    assert _read_snippet(ws / "leak.py", _CRED_LINE, 2) == ""
    assert _read_snippet(ws / "leak.py", _CRED_LINE, 2, repo_root=ws) == ""


def test_read_snippet_refuses_git_dir_and_symlinked_parent(tmp_path: Path) -> None:
    ws = _workspace(tmp_path / "ws")
    assert _read_snippet(ws / ".git" / "config", _CRED_LINE, 2, repo_root=ws) == ""
    assert _read_snippet(ws / ".git" / "config", _CRED_LINE, 2) == ""
    (ws / "gitdir").symlink_to(".git", target_is_directory=True)
    assert _read_snippet(ws / "gitdir" / "config", _CRED_LINE, 2, repo_root=ws) == ""


# ---------------------------------------------------------------------------
# redaction of credentials in every prompt
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sample",
    [
        f"\textraheader = AUTHORIZATION: basic {_FAKE_BLOB}",
        f"http.https://github.com/.extraheader=AUTHORIZATION: basic {_FAKE_BLOB}",
        f"curl -H 'Authorization: Bearer {_FAKE_TOKEN}' https://x.invalid",
        f"AUTHORIZATION: basic {_FAKE_BLOB}",
        f"blob {_FAKE_BLOB} end",
        f"url = https://x-access-token:{_FAKE_TOKEN}@github.com/o/r.git",
        f"git clone https://user:{_FAKE_TOKEN}@gitlab.example.invalid/o/r",
    ],
)
def test_redaction_removes_credentials(sample: str) -> None:
    out = redact_credentials(sample)
    assert REDACTED in out
    assert _FAKE_TOKEN not in out
    assert _FAKE_BLOB not in out


@pytest.mark.parametrize(
    "text",
    [
        "def authorize(user): return True",
        "see https://github.com/o/r/pull/1 and https://user@host.invalid/x",
        "Authorization: Bearer ${TOKEN}",
        "digest = 'q83vEjRWeJA='",
        "import base64  # aGVsbG8gd29ybGQgdGhpcyBpcyBub3QgYSBzZWNyZXQ=",
    ],
)
def test_redaction_keeps_ordinary_text(text: str) -> None:
    assert redact_credentials(text) == text


def test_call_llm_redacts_every_prompt_field(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[LLMRequest] = []

    async def _fake_dispatch(req: LLMRequest, provider: str) -> LLMResponse:
        seen.append(req)
        return LLMResponse(text="ok", input_tokens=1, output_tokens=1)

    monkeypatch.setattr(client, "_dispatch", _fake_dispatch)
    secret = f"AUTHORIZATION: basic {_FAKE_BLOB}"
    assistant_turn = {"role": "assistant", "content": [{"type": "text", "text": "plain"}]}
    req = LLMRequest(
        model_id="m",
        system_prompt=f"sys {secret}",
        user_message=f"user {secret}",
        system_prefix=f"prefix {secret}",
        cache_blocks=(f"block {secret}",),
        messages=(
            assistant_turn,
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": secret}]},
        ),
    )
    asyncio.run(client.call_llm(req, "anthropic"))
    (sent,) = seen
    blob = repr((sent.system_prompt, sent.user_message, sent.system_prefix, sent.cache_blocks, sent.messages))
    assert _FAKE_BLOB not in blob
    assert sent.messages[0] is assistant_turn
    assert sent.messages[1]["content"][0]["tool_use_id"] == "t1"
    # The caller's request is not changed in place.
    assert _FAKE_BLOB in req.user_message
