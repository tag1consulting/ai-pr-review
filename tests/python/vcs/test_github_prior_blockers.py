"""Earlier High/Critical findings keep blocking APPROVE (GHSA-r6qw-75pj-xmjm).

These tests drive the real ``GitHubProvider`` against a mock transport. The
PR already has one bot ``CHANGES_REQUESTED`` review for a Critical finding,
and the next run is a clean incremental run.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from ai_pr_review.agents.dispatch import DispatchContext
from ai_pr_review.findings.models import Finding
from ai_pr_review.llm.base import LLMRequest, LLMResponse
from ai_pr_review.orchestrate import OrchestrationConfig, run_review
from ai_pr_review.vcs._blockers import StaleScope
from ai_pr_review.vcs.github import (
    GitHubConfig,
    GitHubProvider,
    _build_inline_comment_body,
    _render_review_body,
)
from ai_pr_review.vcs.http import RecordingClient, RetryPolicy, TapeRecorder
from ai_pr_review.vcs.marker import build_id_map_marker, build_verdicts_marker
from ai_pr_review.vcs.protocol import DiffContext

_SHA = "c" * 40
_BOT = "github-actions[bot]"

_CRIT = Finding(
    severity="Critical", confidence=95, category="injection", source="security-reviewer",
    file="app/db.py", line=10, finding="SQL injection in get_user()",
    remediation="parameterize",
)
# The incremental diff touches only the README.
_DELTA = (
    "diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n"
    "@@ -1 +1 @@\n-helo\n+hello\n"
)
# A diff that changes the flagged line itself.
_DELTA_TOUCHING_DB = (
    "diff --git a/app/db.py b/app/db.py\n--- a/app/db.py\n+++ b/app/db.py\n"
    "@@ -10 +10 @@\n-old\n+new\n"
)


def _fp(f: Finding) -> str:
    from ai_pr_review.vcs._finding_ids import fingerprint

    return fingerprint(f)


def _body_bullet() -> str:
    return (
        "- ⛔ **[Critical]** **[F1]** [security-reviewer] SQL injection in get_user() "
        "*(at `app/db.py:10`)*"
    )


def _prior_review_body(*, body_only: bool, verdict: str | None = None) -> str:
    body = _render_review_body(
        event="REQUEST_CHANGES", findings=[_CRIT], inline_count=0 if body_only else 1,
        body_findings_text=_body_bullet() if body_only else "",
        failed_agents=[], usage_block="", usage_warning="", agent_prompt="",
    )
    body += "\n" + build_id_map_marker({_fp(_CRIT): 1})
    if verdict is not None:
        body += "\n" + build_verdicts_marker({_fp(_CRIT): verdict})
    return body


def _thread_node(*, resolved: bool, resolved_by: str | None, line: int | None = 10,
                 outdated: bool = False) -> dict[str, Any]:
    return {
        "id": "T1", "isResolved": resolved,
        "resolvedBy": {"login": resolved_by} if resolved_by else None,
        "path": "app/db.py", "line": line, "originalLine": 10, "startLine": None,
        "isOutdated": outdated,
        "comments": {"nodes": [{
            "databaseId": 555, "body": _build_inline_comment_body(_CRIT, finding_id=1),
            "author": {"login": "github-actions"},
            "pullRequestReview": {"databaseId": 100},
        }]},
    }


@dataclass
class _Server:
    reviews: list[dict[str, Any]]
    threads: list[dict[str, Any]]
    reviews_status: int = 200
    posted: list[dict[str, Any]] = field(default_factory=list)
    dismissed: list[str] = field(default_factory=list)
    resolved_threads: list[str] = field(default_factory=list)

    def handler(self, req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if req.method == "GET" and p.endswith("/pulls/7/reviews"):
            if self.reviews_status >= 400:
                return httpx.Response(self.reviews_status, json={"message": "boom"})
            return httpx.Response(200, json=self.reviews)
        if p.endswith("/graphql"):
            query = json.loads(req.content).get("query", "")
            if "mutation" in query and "resolveReviewThread" in query:
                tid = json.loads(req.content)["variables"].get("id") or ""
                self.resolved_threads.append(tid)
                return httpx.Response(200, json={"data": {"resolveReviewThread": {
                    "thread": {"id": tid, "isResolved": True}}}})
            return httpx.Response(200, json={"data": {"repository": {"pullRequest": {
                "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": self.threads}}}}})
        if req.method == "POST" and p.endswith("/pulls/7/reviews"):
            body = json.loads(req.content)
            self.posted.append(body)
            return httpx.Response(200, json={"id": 200, "state": body.get("event")})
        if p.endswith("/dismissals"):
            self.dismissed.append(p)
            return httpx.Response(200, json={})
        if req.method == "GET" and p.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": _SHA}})
        if req.method == "POST" and p.endswith("/issues/7/comments"):
            return httpx.Response(201, json={"id": 42})
        if req.method == "GET":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={})


def _provider(server: _Server) -> GitHubProvider:
    http = httpx.Client(base_url="https://api.github.com",
                        transport=httpx.MockTransport(server.handler))
    client = RecordingClient(
        http=http, recorder=TapeRecorder(record_dir=None),
        retry_policy=RetryPolicy(attempts=1, base_backoff=0, jitter=False, sleep=lambda _s: None),
    )
    return GitHubProvider(
        config=GitHubConfig(owner="o", repo="r", pr_number=7, token="t", bot_login=_BOT),
        client=client,
    )


def _prior_review(body: str) -> dict[str, Any]:
    return {"id": 100, "user": {"login": _BOT}, "state": "CHANGES_REQUESTED", "body": body}


async def _no_llm(_req: LLMRequest) -> LLMResponse:  # pragma: no cover - never called
    raise AssertionError("no agent runs in these tests")


def _run(provider: GitHubProvider, tmp_path: Path, *, diff_text: str = _DELTA,
         incremental: bool = True):
    diff_path = tmp_path / "diff.txt"
    diff_path.write_text(diff_text)
    ctx = DispatchContext(
        script_dir=tmp_path, mode="quick", diff_path=diff_path, provider="anthropic",
        standard_model="m", premium_model="m",
    )

    async def _go():
        return await run_review(
            diff=DiffContext(diff_text=diff_text, head_sha=_SHA),
            summary_text="" if incremental else "## Summary",
            agents=[], llm_call=_no_llm, dispatch_context=ctx, provider=provider,
            config=OrchestrationConfig(mode="quick", enable_judge_pass=False,
                                       is_incremental=incremental),
        )

    return anyio.run(_go)


# ---------------------------------------------------------------------------
# The advisory reproduction, through run_review.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["resolved-thread", "body-only-finding"])
def test_clean_incremental_push_does_not_approve_over_prior_critical(
    tmp_path: Path, variant: str
) -> None:
    body_only = variant == "body-only-finding"
    threads = [] if body_only else [_thread_node(resolved=True, resolved_by="mallory")]
    server = _Server(reviews=[_prior_review(_prior_review_body(body_only=body_only))],
                     threads=threads)

    result = _run(_provider(server), tmp_path)

    assert result.outcome.event == "COMMENT"
    # AI_FAIL_ON_FINDINGS reads may_approve, so the exit code is non-zero.
    assert result.outcome.may_approve is False
    assert [p["event"] for p in server.posted] == ["COMMENT"]
    assert "Earlier blocking findings are still open" in server.posted[0]["body"]
    assert "F1 (Critical)" in server.posted[0]["body"]
    # The earlier REQUEST_CHANGES review stays in force.
    assert server.dismissed == []


def test_untouched_open_thread_stays_open_on_incremental_run(tmp_path: Path) -> None:
    server = _Server(reviews=[_prior_review(_prior_review_body(body_only=False))],
                     threads=[_thread_node(resolved=False, resolved_by=None)])

    result = _run(_provider(server), tmp_path)

    assert result.outcome.event == "COMMENT"
    assert server.resolved_threads == []
    assert server.dismissed == []


def test_touched_line_thread_is_resolved_but_review_stays(tmp_path: Path) -> None:
    """The new diff changes the flagged line: the thread is resolved. With no
    verdict the finding still blocks, so the review is not dismissed."""
    server = _Server(reviews=[_prior_review(_prior_review_body(body_only=False))],
                     threads=[_thread_node(resolved=False, resolved_by=None)])

    result = _run(_provider(server), tmp_path, diff_text=_DELTA_TOUCHING_DB)

    assert result.outcome.event == "COMMENT"
    assert server.resolved_threads == ["T1"]
    assert server.dismissed == []


@pytest.mark.parametrize("verdict", ["dismissed", "fixed"])
def test_maintainer_verdict_clears_the_blocker(tmp_path: Path, verdict: str) -> None:
    server = _Server(
        reviews=[_prior_review(_prior_review_body(body_only=False, verdict=verdict))],
        threads=[_thread_node(resolved=True, resolved_by="maintainer")],
    )

    result = _run(_provider(server), tmp_path)

    assert result.outcome.event == "APPROVE"
    assert result.outcome.may_approve is True
    assert [p["event"] for p in server.posted] == ["APPROVE"]
    # Nothing is open any more, so the earlier review can be dismissed.
    assert len(server.dismissed) == 1


def test_recurred_tombstone_does_not_clear_the_blocker(tmp_path: Path) -> None:
    server = _Server(
        reviews=[_prior_review(_prior_review_body(body_only=True, verdict="recurred"))],
        threads=[],
    )

    result = _run(_provider(server), tmp_path)

    assert result.outcome.event == "COMMENT"


def test_unreadable_prior_state_fails_closed(tmp_path: Path) -> None:
    server = _Server(reviews=[], threads=[], reviews_status=500)

    result = _run(_provider(server), tmp_path)

    assert result.outcome.event == "COMMENT"
    assert result.outcome.may_approve is False
    assert server.dismissed == []


def test_first_review_with_no_prior_state_still_approves(tmp_path: Path) -> None:
    server = _Server(reviews=[], threads=[])

    result = _run(_provider(server), tmp_path)

    assert result.outcome.event == "APPROVE"


def test_full_run_resolves_untouched_thread_as_before(tmp_path: Path) -> None:
    """A full run re-evaluated every finding, so a thread whose finding did
    not come back is resolved even when this diff did not touch its line."""
    server = _Server(reviews=[_prior_review(_prior_review_body(body_only=False))],
                     threads=[_thread_node(resolved=False, resolved_by=None)])

    _run(_provider(server), tmp_path, incremental=False)

    assert server.resolved_threads == ["T1"]


# ---------------------------------------------------------------------------
# prior_blocking_findings, directly.
# ---------------------------------------------------------------------------


def test_prior_blocking_findings_reports_ids_and_severity() -> None:
    server = _Server(reviews=[_prior_review(_prior_review_body(body_only=True))], threads=[])

    pb = _provider(server).prior_blocking_findings()

    assert pb.known is True
    assert [(b.label, b.severity) for b in pb.blockers] == [("F1", "Critical")]


def test_prior_blocking_findings_ignores_medium_and_low() -> None:
    low = _CRIT.model_copy(update={"severity": "Medium"})
    body = _render_review_body(
        event="APPROVE", findings=[low], inline_count=0,
        body_findings_text="- 🟡 **[Medium]** **[F2]** [code-reviewer] style *(at `a.py:1`)*",
        failed_agents=[], usage_block="", usage_warning="", agent_prompt="",
    )
    server = _Server(reviews=[_prior_review(body)], threads=[])

    pb = _provider(server).prior_blocking_findings()

    assert pb.known is True
    assert pb.blockers == ()


def test_prior_blocking_findings_ignores_reviews_by_other_users() -> None:
    forged = {"id": 5, "user": {"login": "mallory"}, "state": "COMMENTED",
              "body": "### Findings\n" + _body_bullet()}
    server = _Server(reviews=[forged], threads=[])

    pb = _provider(server).prior_blocking_findings()

    assert pb.blockers == ()


def test_prior_blocking_findings_matches_the_bot_login_ignoring_case() -> None:
    review = {**_prior_review(_prior_review_body(body_only=True)),
              "user": {"login": _BOT.upper()}}
    server = _Server(reviews=[review], threads=[])

    pb = _provider(server).prior_blocking_findings()

    assert [(b.label, b.severity) for b in pb.blockers] == [("F1", "Critical")]


def test_prior_blocking_findings_reads_its_own_notice() -> None:
    """The notice keeps a blocker visible after a later review replaced the
    body that first listed it."""
    from ai_pr_review.vcs._blockers import PriorBlocker, PriorBlockers, render_notice

    notice = render_notice(PriorBlockers(blockers=(PriorBlocker(severity="High", finding_id=4),)))
    server = _Server(reviews=[_prior_review("## AI Review: Findings\n\n" + notice)], threads=[])

    pb = _provider(server).prior_blocking_findings()

    assert [(b.label, b.severity) for b in pb.blockers] == [("F4", "High")]


def test_resolve_stale_scope_keeps_outdated_thread_in_other_file_open() -> None:
    server = _Server(reviews=[], threads=[_thread_node(resolved=False, resolved_by=None,
                                                       line=None, outdated=True)])

    _provider(server).resolve_stale(current_review_id=200,
                                    scope=StaleScope.from_diff(_DELTA, full=False))

    assert server.resolved_threads == []


def test_resolve_stale_scope_resolves_outdated_thread_in_changed_file() -> None:
    server = _Server(reviews=[], threads=[_thread_node(resolved=False, resolved_by=None,
                                                       line=None, outdated=True)])

    _provider(server).resolve_stale(current_review_id=200,
                                    scope=StaleScope.from_diff(_DELTA_TOUCHING_DB, full=False))

    assert server.resolved_threads == ["T1"]
