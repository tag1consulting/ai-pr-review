"""Author waivers on the GitHub provider (`AI_AUTHOR_VERDICT_ROLE`).

A waiver counts only while the setting is on, the actor is the current PR author, and the
actor's current role meets the setting. Every other case blocks the finding again.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from ai_pr_review.vcs._waivers import Waiver, build_waivers_marker, extract_waivers
from ai_pr_review.vcs.github import GitHubConfig, GitHubProvider
from ai_pr_review.vcs.http import RecordingClient, RetryPolicy, TapeRecorder

from .test_github_prior_blockers import (
    _BOT,
    _CRIT,
    _fp,
    _prior_review,
    _prior_review_body,
    _run,
    _Server,
)


class _WaiverServer(_Server):
    author: str = "maint"
    permission: dict[str, Any] | None = None
    role_status: int = 200
    role_calls: int = 0

    def handler(self, req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if req.method == "GET" and p.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": "c" * 40}, "user": {"login": self.author}})
        if req.method == "GET" and "/collaborators/" in p and p.endswith("/permission"):
            self.role_calls += 1
            if self.role_status >= 400:
                return httpx.Response(self.role_status, json={"message": "no"})
            return httpx.Response(200, json=self.permission or {"permission": "admin", "role_name": "admin"})
        return super().handler(req)


def _server(waiver: Waiver | None, **kw: Any) -> _WaiverServer:
    body = _prior_review_body(body_only=True)
    if waiver is not None:
        body += "\n" + build_waivers_marker({waiver.fingerprint: waiver})
    srv = _WaiverServer(reviews=[_prior_review(body)], threads=[])
    for k, v in kw.items():
        setattr(srv, k, v)
    return srv


def _provider(server: _Server, role: str) -> GitHubProvider:
    http = httpx.Client(base_url="https://api.github.com", transport=httpx.MockTransport(server.handler))
    client = RecordingClient(
        http=http, recorder=TapeRecorder(record_dir=None),
        retry_policy=RetryPolicy(attempts=1, base_backoff=0, jitter=False, sleep=lambda _s: None),
    )
    return GitHubProvider(
        config=GitHubConfig(owner="o", repo="r", pr_number=7, token="t", bot_login=_BOT,
                            author_verdict_role=role),
        client=client,
    )


def _waiver(actor: str = "maint", severity: str = "Critical") -> Waiver:
    return Waiver(fingerprint=_fp(_CRIT), actor=actor, command="false-positive",
                  severity=severity, reason="scanner is wrong here", finding_id=1)


def test_an_honored_waiver_moves_the_blocker_to_waived() -> None:
    pb = _provider(_server(_waiver()), "maintain").prior_blocking_findings()
    assert pb.known is True
    assert pb.blockers == ()
    assert [w.blocker.label for w in pb.waived] == ["F1"]
    assert pb.waiver_labels() == ("F1",)


def test_the_setting_off_means_no_waiver_counts() -> None:
    srv = _server(_waiver())
    pb = _provider(srv, "none").prior_blocking_findings()
    assert [b.label for b in pb.blockers] == ["F1"] and pb.waived == ()
    assert srv.role_calls == 0


def test_a_waiver_by_someone_who_is_not_the_author_does_not_count() -> None:
    pb = _provider(_server(_waiver("other")), "maintain").prior_blocking_findings()
    assert [b.label for b in pb.blockers] == ["F1"]


def test_the_author_comparison_ignores_case() -> None:
    pb = _provider(_server(_waiver("MAINT")), "maintain").prior_blocking_findings()
    assert pb.blockers == ()


def test_a_role_below_the_setting_lapses_the_waiver() -> None:
    srv = _server(_waiver(), permission={"permission": "write", "role_name": "write"})
    pb = _provider(srv, "maintain").prior_blocking_findings()
    assert [b.label for b in pb.blockers] == ["F1"]


def test_an_unreadable_role_lapses_the_waiver() -> None:
    pb = _provider(_server(_waiver(), role_status=500), "maintain").prior_blocking_findings()
    assert [b.label for b in pb.blockers] == ["F1"]


def test_a_waiver_does_not_cover_a_worse_severity() -> None:
    pb = _provider(_server(_waiver(severity="High")), "maintain").prior_blocking_findings()
    assert [b.label for b in pb.blockers] == ["F1"]


def test_a_clean_run_with_a_waiver_comments_and_exits_green(tmp_path: Path) -> None:
    srv = _server(_waiver())
    result = _run(_provider(srv, "maintain"), tmp_path)
    assert result.outcome.event == "COMMENT"
    assert result.outcome.may_approve is True
    assert all(p.get("event") != "APPROVE" for p in srv.posted)


def test_the_rebuilt_review_body_carries_the_waivers_marker(tmp_path: Path) -> None:
    srv = _server(_waiver())
    _run(_provider(srv, "maintain"), tmp_path)
    bodies = [json.dumps(p) for p in srv.posted]
    assert bodies, "the run posts a review"
    posted_body = srv.posted[-1]["body"]
    assert _fp(_CRIT) in extract_waivers(posted_body)


def test_a_lapsed_waiver_logs_why(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    srv = _server(_waiver(), permission={"permission": "write", "role_name": "write"})
    with caplog.at_level(logging.WARNING):
        _provider(srv, "maintain").prior_blocking_findings()
    assert "does not meet author-verdict-role=maintain" in caplog.text


def test_a_waiver_covered_by_another_users_verdict_no_longer_counts() -> None:
    from ai_pr_review.vcs.marker import build_verdicts_marker

    waiver = _waiver()
    body = (_prior_review_body(body_only=True) + "\n" + build_waivers_marker({waiver.fingerprint: waiver})
            + "\n" + build_verdicts_marker({waiver.fingerprint: "dismissed"}))
    srv = _WaiverServer(reviews=[_prior_review(body)], threads=[])
    pb = _provider(srv, "maintain").prior_blocking_findings()
    assert pb.blockers == () and pb.waived == ()
    assert pb.waiver_labels() == ()  # so a later clean run can approve again


def test_a_recurred_fixed_waiver_is_not_carried_into_the_next_body() -> None:
    fixed = Waiver(fingerprint=_fp(_CRIT), actor="maint", command="fixed", severity="Critical",
                   sha="a" * 40, finding_id=1)
    srv = _server(fixed)
    provider = _provider(srv, "maintain")
    reviews = provider.list_bot_reviews()
    assert _fp(_CRIT) in provider._carried_waivers(reviews, [])
    assert provider._carried_waivers(reviews, [_CRIT])[_fp(_CRIT)].is_revoked


def test_a_revoked_waiver_stays_revoked_even_when_an_older_body_holds_the_original() -> None:
    from dataclasses import replace

    fixed = Waiver(fingerprint=_fp(_CRIT), actor="maint", command="fixed", severity="Critical",
                   sha="a" * 40, finding_id=1)
    old = _prior_review(_prior_review_body(body_only=True) + "\n" + build_waivers_marker({fixed.fingerprint: fixed}))
    newer = {"id": 300, "user": {"login": _BOT}, "state": "COMMENTED",
             "body": "x\n" + build_waivers_marker({fixed.fingerprint: replace(fixed, command="revoked")})}
    srv = _WaiverServer(reviews=[old, newer], threads=[])
    pb = _provider(srv, "maintain").prior_blocking_findings()
    assert [b.label for b in pb.blockers] == ["F1"] and pb.waived == ()


def test_a_waived_blocker_stays_scannable_so_a_lapse_restores_it() -> None:
    from ai_pr_review.vcs._blockers import (
        PriorBlocker,
        PriorBlockers,
        WaivedBlocker,
        render_notice,
        scan_body,
    )

    blocker = PriorBlocker(severity="High", finding_id=3, fingerprint="fp")
    waiver = Waiver(fingerprint="fp", actor="maint", command="dismiss", severity="High", finding_id=3)
    notice = render_notice(PriorBlockers(waived=(WaivedBlocker(blocker=blocker, waiver=waiver),)))
    assert (3, "High") in scan_body(notice)


def test_a_waiver_the_orchestrator_lapsed_gets_a_tombstone_even_if_the_posted_set_misses_it() -> None:
    fixed = Waiver(fingerprint=_fp(_CRIT), actor="maint", command="fixed", severity="Critical",
                   sha="a" * 40, finding_id=1)
    provider = _provider(_server(fixed), "maintain")
    reviews = provider.list_bot_reviews()
    provider.lapsed_waiver_fps = {_fp(_CRIT)}
    assert provider._carried_waivers(reviews, [])[_fp(_CRIT)].is_revoked
