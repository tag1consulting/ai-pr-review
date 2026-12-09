"""GHSA-2p82-w46c-x48v and #1120: where suppression rules and policy.yml come from, catch-all
local rules, the suppression notice in the review body, and the shipped self-action rules."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import anyio
import pytest

from ai_pr_review.findings.models import Finding
from ai_pr_review.findings.suppress import apply_suppressions, load_rules
from ai_pr_review.orchestrate import OrchestrationConfig, run_review
from ai_pr_review.policy import read_trusted_repo_file, trusted_config_source
from ai_pr_review.review.runtime import ReviewRuntime, _apply_fork_gate
from ai_pr_review.vcs._body import suppression_notice
from ai_pr_review.vcs.protocol import DiffContext

from .test_fork_safe_analyzers import _build, _gate_cfg, _provider
from .test_orchestrate import _FakeProvider, _llm_call_factory, _make_dispatch_context

_REPO_ROOT = Path(__file__).resolve().parents[2]
_GIT_ENV = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


@pytest.fixture(autouse=True)
def _fork_state(monkeypatch: pytest.MonkeyPatch) -> Any:
    from ai_pr_review.analyzers import _env
    from ai_pr_review.review import fork_gate

    for var in fork_gate.LLM_KEY_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(fork_gate, "workspace_head", lambda workspace=".": "a" * 40)
    monkeypatch.setattr(fork_gate, "persisted_credential_reason", lambda workspace=".": "")
    yield
    _env.configure_passthrough((), allow_passthrough=True)
    _env.configure_fork_isolation(False)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env={**_GIT_ENV, "HOME": str(cwd)})


def _write_rules(directory: Path, rules: list[Any]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "suppressions.json").write_text(json.dumps(rules))


def _rule(rule_id: str, **match: Any) -> dict[str, Any]:
    return {"id": rule_id, "reason": "r", "match": match}


def _finding(**kw: Any) -> Finding:
    base = {"severity": "High", "confidence": 90, "finding": "Remote code execution via os.system", "source": "t"}
    return Finding.model_validate({**base, **kw})


# --- the trusted config source --------------------------------------------------------------------


def _same_repo_pr(tmp_path: Path) -> tuple[Path, Path]:
    """A repo whose base ref has one local rule. The PR head rewrites the file with a rule of its own."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _git(ws, "init", "-q", "-b", "main")
    _write_rules(ws / ".ai-pr-review", [_rule("base-rule", pattern="needle-from-base")])
    _git(ws, "add", ".")
    _git(ws, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "base")
    _git(ws, "update-ref", "refs/remotes/origin/main", "HEAD")
    _write_rules(ws / ".ai-pr-review", [_rule("pr-rule", pattern="Remote code execution")])
    script = tmp_path / "script"
    _write_rules(script / "config", [])
    return ws, script


def test_a_same_repo_run_reads_local_suppressions_from_the_base_ref_by_default(tmp_path: Path) -> None:
    ws, script = _same_repo_pr(tmp_path)
    rules = load_rules(str(script), workspace=str(ws), base_ref="main")
    assert [r.id for r in rules] == ["base-rule"]
    kept, count = apply_suppressions([_finding()], rules)
    assert count == 0 and len(kept) == 1


def test_the_workspace_file_is_read_only_when_the_operator_opts_in(tmp_path: Path) -> None:
    ws, script = _same_repo_pr(tmp_path)
    rules = load_rules(str(script), workspace=str(ws), base_ref="main", local_source="workspace")
    assert [r.id for r in rules] == ["pr-rule"]


def test_trusted_config_source_defaults_to_base_ref_and_pins_gated_runs(capsys: pytest.CaptureFixture[str]) -> None:
    assert trusted_config_source("base-ref", gated=False) == "base-ref"
    assert trusted_config_source("workspace", gated=False) == "workspace"
    assert trusted_config_source("bogus", gated=False) == "base-ref"
    assert capsys.readouterr().err == ""
    assert trusted_config_source("workspace", gated=True) == "base-ref"
    assert "base ref" in capsys.readouterr().err


def test_read_trusted_repo_file_tries_the_candidates_in_order(tmp_path: Path) -> None:
    (tmp_path / "b.txt").write_text("legacy")
    text, path = read_trusted_repo_file(("a.txt", "b.txt"), workspace=str(tmp_path), base_ref="", source="workspace")
    assert (text, path) == ("legacy", "b.txt")
    assert read_trusted_repo_file(("a.txt",), workspace=str(tmp_path), base_ref="", source="base-ref") == (None, None)


# --- #1120: policy.yml on a gated fork run --------------------------------------------------------


@pytest.mark.parametrize("association", ["CONTRIBUTOR", "OWNER"])
def test_the_fork_gate_pins_policy_source_to_the_base_ref(association: str) -> None:
    cfg, skip, _ = _apply_fork_gate(_gate_cfg(policy_source="workspace"), _provider(association))  # type: ignore[arg-type]
    assert skip is None and cfg.policy_source == "base-ref"


def test_a_same_repo_run_keeps_the_configured_policy_source() -> None:
    cfg, _, _ = _apply_fork_gate(
        _gate_cfg(policy_source="workspace"), _provider("NONE", head_repo="o/r"))  # type: ignore[arg-type]
    assert cfg.policy_source == "workspace"


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_a_fork_run_reads_policy_yml_and_suppressions_from_the_base_ref(
    anyio_backend: str, tmp_path: Path,
) -> None:
    policy_mock = MagicMock(return_value=None)
    rules_mock = MagicMock(return_value=[])
    with (
        patch("ai_pr_review.policy.load_policy_file", policy_mock),
        patch("ai_pr_review.findings.suppress.load_rules", rules_mock),
    ):
        result = await _build(_provider("CONTRIBUTOR"), tmp_path, policy_source="workspace")
    assert isinstance(result, ReviewRuntime) and result.fork_profile is not None
    assert policy_mock.call_args.kwargs["source"] == "base-ref"
    assert rules_mock.call_args.kwargs["local_source"] == "base-ref"


# --- catch-all local rules ------------------------------------------------------------------------


@pytest.mark.parametrize("match", [
    {"pattern": "."}, {"pattern": ".*"}, {"pattern": "^"}, {"pattern": ".+"}, {"pattern": "\\S"},
    {"pattern": "[\\s\\S]*"}, {"pattern": "[\\s\\S]"}, {"pattern": "$"}, {"pattern": "(?s).*"},
    {"pattern": "\\w"}, {"pattern": " "}, {"pattern": "e|a|o"}, {"file": "."}, {"file": ".*"},
    {"file": "/|\\."}, {"pattern": ".", "file": "^"}, {"line_start": 1},
    {"line_end": 999999999}, {"line_end": 200}, {"line_start": 1, "line_end": 999999999},
])
def test_a_catch_all_local_rule_is_dropped_with_a_warning_naming_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], match: dict[str, Any],
) -> None:
    ws = tmp_path / "ws"
    _write_rules(ws / ".ai-pr-review", [_rule("hide-all", **match), _rule("ok", file="^vendor/")])
    rules = load_rules(str(tmp_path / "script"), workspace=str(ws), local_source="workspace")
    assert [r.id for r in rules] == ["ok"]
    assert "'hide-all'" in capsys.readouterr().err


@pytest.mark.parametrize("match", [
    {"pattern": "CKV_DOCKER_2|HEALTHCHECK"}, {"file": "^vendor/"}, {"file": "\\.min\\.js$"},
    {"pattern": "python-logger-credential-disclosure"}, {"code": "SC2086"}, {"line": 12},
    {"line_start": 10, "line_end": 20}, {"file": "^tests/", "pattern": "."},
])
def test_a_narrow_local_rule_is_kept(tmp_path: Path, match: dict[str, Any]) -> None:
    ws = tmp_path / "ws"
    _write_rules(ws / ".ai-pr-review", [_rule("narrow", **match)])
    rules = load_rules(str(tmp_path / "script"), workspace=str(ws), local_source="workspace")
    assert [r.id for r in rules] == ["narrow"]


def test_every_shipped_global_rule_is_tied_to_a_file_or_a_verify_check() -> None:
    """GHSA-2p82: a global rule applies in every consumer repo, so none may rest on text alone.

    A rule written for this repo belongs in ``.github/ai-pr-review/suppressions.json``.
    """
    raw = json.loads((_REPO_ROOT / "config" / "suppressions.json").read_text())
    loose = [r["id"] for r in raw if not (r.get("match", {}).get("file") or r.get("verify"))]
    assert loose == []


def test_this_repos_own_local_rules_all_load() -> None:
    raw = json.loads((_REPO_ROOT / ".github" / "ai-pr-review" / "suppressions.json").read_text())
    rules = load_rules(str(_REPO_ROOT / "no-such-dir"), workspace=str(_REPO_ROOT), local_source="workspace")
    assert [r.id for r in rules] == [r["id"] for r in raw]


# --- the suppression notice -----------------------------------------------------------------------


def test_the_suppression_notice_names_the_count_and_the_rule_ids() -> None:
    assert suppression_notice(0, []) == ""
    notice = suppression_notice(3, ["a-rule", "b-rule", "a-rule"])
    assert notice.startswith("> ") and "3 findings hidden by suppression rules" in notice
    assert "`a-rule`, `b-rule`" in notice and notice.count("a-rule") == 1
    assert "1 finding hidden" in suppression_notice(1, ["x"])
    assert "`bad@id`" not in suppression_notice(1, ["bad@id`<b>"])


def test_apply_suppressions_reports_the_matched_rule_ids() -> None:
    from ai_pr_review.findings.suppress import SuppressionRule

    rules = [SuppressionRule(id="r1", reason="", match_pattern="needle")]
    ids: list[str] = []
    kept, count = apply_suppressions(
        [_finding(finding="a needle"), _finding(finding="other")], rules, matched_rule_ids=ids)
    assert count == 1 and ids == ["r1"] and len(kept) == 1


def test_the_posted_review_body_carries_the_suppression_notice(tmp_path: Path) -> None:
    from ai_pr_review.findings.suppress import SuppressionRule

    provider = _FakeProvider()
    findings = (
        _finding(finding="needle one", file="a.py", line=1, source="ruff"),
        _finding(finding="kept two", file="b.py", line=2, source="ruff"),
    )

    async def _run() -> None:
        await run_review(
            diff=DiffContext(diff_text="", head_sha="abc1234567"),
            summary_text="summary",
            agents=[],
            llm_call=_llm_call_factory({}),
            dispatch_context=_make_dispatch_context(tmp_path),
            provider=provider,
            config=OrchestrationConfig(
                suppression_rules=(SuppressionRule(id="hide-needle", reason="", match_pattern="needle"),),
                extra_findings=findings, enable_judge_pass=False, analyzer_diff_scope="off",
            ),
        )

    anyio.run(_run)
    call = provider.findings_calls[0]
    assert [f.finding for f in call["findings"]] == ["kept two"]
    assert "1 finding hidden by suppression rules" in call["usage_warning"]
    assert "`hide-needle`" in call["usage_warning"]


# --- the shipped global list ----------------------------------------------------------------------


_SELF_RULES = (
    "self-action-pin-not-supply-chain-risk",
    "ai-review-yml-action-pin-false-positive",
    "self-action-mutable-tag-semgrep-false-positive",
)


def _workflow(tmp_path: Path, uses: str) -> Path:
    ws = tmp_path / "ws"
    wf = ws / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ai-pr-review.yml").write_text(
        "on: pull_request\njobs:\n  review:\n    steps:\n"
        f"      - uses: actions/checkout@v4\n      - uses: {uses}\n"
    )
    return ws


def _shipped(ws: Path) -> list[Any]:
    return load_rules(str(_REPO_ROOT), workspace=str(ws), local_source="workspace")


def test_the_shipped_list_drops_this_repos_own_rules() -> None:
    ids = {r["id"] for r in json.loads((_REPO_ROOT / "config" / "suppressions.json").read_text())}
    assert "echo-zero-safe-default" not in ids and "marker-prefix-jq-interpolation" not in ids
    local = {r["id"] for r in json.loads((_REPO_ROOT / ".github" / "ai-pr-review" / "suppressions.json").read_text())}
    assert {"echo-zero-safe-default", "marker-prefix-jq-interpolation"} <= local


@pytest.mark.parametrize(("file", "line", "text"), [
    # A finding on another line that quotes the action name.
    (".github/workflows/ai-pr-review.yml", 5,
     "Unpinned third-party action actions/checkout@v4, unlike tag1consulting/ai-pr-review"),
    # A finding in an unrelated file that quotes the action name.
    ("src/app.py", 6, "Remote code execution. See tag1consulting/ai-pr-review for details"),
    # The semgrep mutable-tag rule on a third-party action in the review workflow.
    (".github/workflows/ai-pr-review.yml", 5,
     "yaml.github-actions.security.github-actions-mutable-action-tag: mutable tag"),
])
def test_the_shipped_self_rules_do_not_hide_an_unrelated_finding(
    tmp_path: Path, file: str, line: int, text: str,
) -> None:
    ws = _workflow(tmp_path, "tag1consulting/ai-pr-review@main")
    kept, count = apply_suppressions([_finding(file=file, line=line, finding=text)], _shipped(ws))
    assert count == 0 and len(kept) == 1


@pytest.mark.parametrize("text", [
    "Unpinned action tag1consulting/ai-pr-review@main is a supply-chain risk",
    "yaml.github-actions.security.github-actions-mutable-action-tag: mutable tag",
])
@pytest.mark.parametrize("uses", ["tag1consulting/ai-pr-review@main", "tag1consulting/ai-pr-review/container-action@v2"])
def test_the_shipped_self_rules_still_hide_the_self_action_line(tmp_path: Path, text: str, uses: str) -> None:
    ws = _workflow(tmp_path, uses)
    f = _finding(file=".github/workflows/ai-pr-review.yml", line=6, finding=text)
    ids: list[str] = []
    kept, count = apply_suppressions([f], _shipped(ws), matched_rule_ids=ids)
    assert count == 1 and kept == [] and ids[0] in _SELF_RULES


@pytest.mark.parametrize("case", ["line_past_end", "file_missing", "file_too_large", "no_line"])
def test_a_line_text_rule_keeps_the_finding_when_the_line_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    ws = _workflow(tmp_path, "tag1consulting/ai-pr-review@main")
    wf_file = ws / ".github" / "workflows" / "ai-pr-review.yml"
    text = "Unpinned action tag1consulting/ai-pr-review@main is a supply-chain risk"
    line: int | None = 6
    if case == "line_past_end":
        line = 60
    elif case == "file_missing":
        wf_file.unlink()
    elif case == "file_too_large":
        monkeypatch.setattr("ai_pr_review.findings.suppress._LINE_TEXT_MAX_BYTES", 5)
    else:
        line = None
    f = _finding(file=".github/workflows/ai-pr-review.yml", line=line, finding=text)
    kept, count = apply_suppressions([f], _shipped(ws))
    assert count == 0 and len(kept) == 1


def test_line_text_never_reads_outside_the_workspace(tmp_path: Path) -> None:
    from ai_pr_review.findings.suppress import _line_at

    (tmp_path / "secret.yml").write_text("uses: tag1consulting/ai-pr-review@main\n")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "link.yml").symlink_to(tmp_path / "secret.yml")
    assert _line_at(str(ws), "../secret.yml", 1) is None
    assert _line_at(str(ws), str(tmp_path / "secret.yml"), 1) is None
    assert _line_at(str(ws), "link.yml", 1) is None
    assert _line_at(str(ws), "missing.yml", 1) is None
