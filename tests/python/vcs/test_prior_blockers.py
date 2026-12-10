"""Earlier open blockers on GitLab and Bitbucket, and the shared helpers.

GHSA-r6qw-75pj-xmjm. The GitHub provider has its own file,
`test_github_prior_blockers.py`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

from ai_pr_review.findings.models import Finding
from ai_pr_review.vcs._blockers import (
    PriorBlocker,
    PriorBlockers,
    StaleScope,
    collect_prior_blockers,
    render_notice,
    scan_body,
)
from ai_pr_review.vcs._finding_ids import fingerprint
from ai_pr_review.vcs.bitbucket import BitbucketConfig, BitbucketProvider
from ai_pr_review.vcs.gitlab import GitLabConfig, GitLabProvider
from ai_pr_review.vcs.http import RecordingClient, RetryPolicy, TapeRecorder
from ai_pr_review.vcs.marker import (
    INLINE_MARKER,
    SUMMARY_MARKER_HIDDEN_PREFIX,
    build_id_map_marker,
    build_inline_meta_marker,
    build_verdicts_marker,
)

_CRIT = Finding(
    severity="Critical", confidence=95, category="injection", source="security-reviewer",
    file="app/db.py", line=10, finding="SQL injection", remediation="parameterize",
)
_DIFF_DB = "diff --git a/app/db.py b/app/db.py\n--- a/app/db.py\n+++ b/app/db.py\n@@ -10 +10 @@\n-a\n+b\n"
_DIFF_README = "diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n-a\n+b\n"


def _client(handler: Callable[[httpx.Request], httpx.Response], base: str) -> RecordingClient:
    return RecordingClient(
        http=httpx.Client(transport=httpx.MockTransport(handler), base_url=base),
        recorder=TapeRecorder(record_dir=None),
        retry_policy=RetryPolicy(attempts=1, base_backoff=0, jitter=False, sleep=lambda _s: None),
    )


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def test_scan_body_reads_bullets_and_notice() -> None:
    notice = render_notice(PriorBlockers(blockers=(PriorBlocker(severity="High", finding_id=7),)))
    body = "\n".join([
        "### Findings",
        "- ⛔ **[Critical]** **[F1]** [a] text *(at `x.py:1`)*",
        "- 🟡 **[Medium]** **[F2]** [a] text",
        "not a bullet **[High]** **[F3]**",
        notice,
    ])
    assert scan_body(body) == [(1, "Critical"), (7, "High")]


def test_scan_body_uses_the_first_severity_token() -> None:
    """A Low bullet whose finding text carries a forged High token stays Low."""
    body = "- 🔵 **[Low]** **[F4]** [a] text **[High]** more"
    assert scan_body(body) == []


def test_collect_drops_only_clearing_verdicts() -> None:
    fp = fingerprint(_CRIT)
    for verdict, kept in (("dismissed", 0), ("fixed", 0), ("recurred", 1)):
        out = collect_prior_blockers(
            body_items=[(1, "Critical")], verdicts={fp: verdict}, id_map={fp: 1},
        )
        assert len(out) == kept, verdict


def test_collect_merges_sources_by_id_and_keeps_worst_severity() -> None:
    fp = fingerprint(_CRIT)
    out = collect_prior_blockers(
        body_items=[(1, "High")],
        fingerprint_items=[(fp, "Critical")],
        thread_items=[("High", 1, [fp], "app/db.py:10")],
        verdicts={}, id_map={fp: 1},
    )
    assert [(b.label, b.severity, b.location) for b in out] == [("F1", "Critical", "app/db.py:10")]


def test_collect_folds_an_older_fingerprint_into_the_thread() -> None:
    """A thread re-rendered with a new fingerprint keeps the old one. A
    verdict on the new fingerprint clears the old headline entry too."""
    old_fp = "security-reviewer|app/db.py|10|aaaaaaaaaaaa"
    new_fp = fingerprint(_CRIT)
    out = collect_prior_blockers(
        fingerprint_items=[(old_fp, "Critical")],
        thread_items=[("Critical", 1, [new_fp, old_fp], "app/db.py:10")],
        verdicts={new_fp: "dismissed"}, id_map={new_fp: 1},
    )
    assert out == ()


def test_notice_label_keeps_a_path_inside_one_code_span() -> None:
    blocker = PriorBlocker(severity="High", location="a`b\nc.py:3")
    assert "\n" not in blocker.label
    assert blocker.label.count("`") == 2


def test_stale_scope_from_diff() -> None:
    scope = StaleScope.from_diff(_DIFF_DB, full=False)
    assert scope.touches("app/db.py", [10], outdated=False)
    assert not scope.touches("app/db.py", [30], outdated=False)
    assert scope.touches("app/db.py", [], outdated=True)
    assert not scope.touches("other.py", [], outdated=True)
    assert StaleScope.from_diff(_DIFF_README, full=True).touches("x.py", [], outdated=False)


# ---------------------------------------------------------------------------
# GitLab
# ---------------------------------------------------------------------------


def _gitlab(discussions: list[dict[str, Any]] | None, *, bot: str | None = "ai-bot",
            status: int = 200, notes: list[dict[str, Any]] | None = None
            ) -> tuple[GitLabProvider, list[str]]:
    resolved: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/user"):
            return httpx.Response(500, json={})
        if req.method == "GET" and req.url.path.endswith("/discussions"):
            return httpx.Response(status, json=discussions if status < 400 else {})
        if req.method == "PUT" and "/discussions/" in req.url.path:
            resolved.append(req.url.path.rsplit("/", 1)[-1])
            return httpx.Response(200, json={})
        if req.method == "GET" and req.url.path.endswith("/notes"):
            return httpx.Response(200, json=notes or [])
        return httpx.Response(200, json=[])

    cfg = GitLabConfig(project_id_or_path="42", mr_iid=1, token="t",
                       diff_base_sha="base", bot_username=bot)
    return GitLabProvider(config=cfg, client=_client(handler, "https://gitlab.com/api/v4")), resolved


def _gl_disc(did: str, *, sev: str = "Critical", author: str = "ai-bot",
             resolved: bool = False, line: int = 10) -> dict[str, Any]:
    meta = build_inline_meta_marker(
        fingerprint=fingerprint(_CRIT), category="injection", severity=sev,
    )
    body = f"**[{sev}]** text\n{INLINE_MARKER}\n{meta}"
    return {"id": did, "notes": [{
        "id": 1, "type": "DiffNote", "body": body, "author": {"username": author},
        "resolvable": True, "resolved": resolved,
        "position": {"position_type": "text", "new_path": "app/db.py", "new_line": line},
    }]}


def test_gitlab_unresolved_bot_critical_is_a_blocker() -> None:
    prov, _ = _gitlab([
        _gl_disc("d1"),
        _gl_disc("d2", resolved=True),
        _gl_disc("d3", sev="Medium"),
        _gl_disc("d4", author="mallory"),
    ])
    pb = prov.prior_blocking_findings()
    assert pb.known is True
    assert [(b.label, b.severity) for b in pb.blockers] == [("`app/db.py:10`", "Critical")]


def _gl_summary(body: str, *, author: str = "ai-bot") -> dict[str, Any]:
    from ai_pr_review.vcs.marker import SUMMARY_MARKER_PREFIX

    return {"id": 9, "body": f"{SUMMARY_MARKER_PREFIX} -->\n{body}", "author": {"username": author}}


def test_gitlab_summary_note_blocker_without_a_discussion_still_blocks() -> None:
    """A High finding that only the summary note lists (no inline thread)
    must keep blocking APPROVE on a later incremental run."""
    notice = render_notice(PriorBlockers(blockers=(PriorBlocker(severity="High", finding_id=7),)))
    prov, _ = _gitlab([], notes=[_gl_summary("- ⛔ **[Critical]** **[F1]** [a] text\n" + notice)])
    pb = prov.prior_blocking_findings()
    assert pb.known is True
    assert sorted(b.label for b in pb.blockers) == ["F1", "F7"]


def test_gitlab_forged_summary_note_is_ignored() -> None:
    prov, _ = _gitlab([], notes=[_gl_summary("- ⛔ **[Critical]** **[F1]** text", author="mallory")])
    assert prov.prior_blocking_findings().blockers == ()


def test_gitlab_resolved_discussion_clears_its_summary_entry() -> None:
    """Anyone can resolve on GitLab. A resolved discussion clears the finding
    the summary note lists under the same fingerprint."""
    fp = fingerprint(_CRIT)
    body = "- ⛔ **[Critical]** **[F1]** [a] text\n" + build_id_map_marker({fp: 1})
    prov, _ = _gitlab([_gl_disc("d1", resolved=True)], notes=[_gl_summary(body)])
    assert prov.prior_blocking_findings().blockers == ()


def test_gitlab_unknown_identity_fails_closed() -> None:
    prov, _ = _gitlab([_gl_disc("d1")], bot=None)
    assert prov.prior_blocking_findings().known is False


def test_gitlab_read_error_fails_closed() -> None:
    prov, _ = _gitlab(None, status=500)
    assert prov.prior_blocking_findings().known is False


def test_gitlab_incremental_scope_keeps_untouched_discussion_open() -> None:
    prov, resolved = _gitlab([_gl_disc("d1")])
    prov.resolve_stale(scope=StaleScope.from_diff(_DIFF_README, full=False))
    assert resolved == []


def test_gitlab_incremental_scope_resolves_touched_discussion() -> None:
    prov, resolved = _gitlab([_gl_disc("d1")])
    prov.resolve_stale(scope=StaleScope.from_diff(_DIFF_DB, full=False))
    assert len(resolved) == 1


def test_gitlab_full_scope_resolves_as_before() -> None:
    prov, resolved = _gitlab([_gl_disc("d1")])
    prov.resolve_stale(scope=StaleScope.from_diff(_DIFF_README, full=True))
    assert len(resolved) == 1


# ---------------------------------------------------------------------------
# Bitbucket
# ---------------------------------------------------------------------------

_BB_BOT = "bot-account"


def _bitbucket(comments: list[dict[str, Any]], *, user_status: int = 200,
               comments_status: int = 200, verdicts: bool = True) -> BitbucketProvider:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path.rstrip("/").endswith("/user"):
            if user_status >= 400:
                return httpx.Response(user_status, json={})
            return httpx.Response(200, json={"account_id": _BB_BOT})
        if req.method == "GET" and req.url.path.endswith("/comments"):
            if comments_status >= 400:
                return httpx.Response(comments_status, json={})
            return httpx.Response(200, json={"values": comments})
        return httpx.Response(200, json={})

    cfg = BitbucketConfig(workspace="ws", repo_slug="repo", pr_id=7, email="x@y",
                          api_token="t", verdicts=verdicts)
    return BitbucketProvider(config=cfg, client=_client(handler, "https://api.bitbucket.org/2.0"))


def _bb_summary(body: str, *, account: str = _BB_BOT) -> dict[str, Any]:
    raw = f"{SUMMARY_MARKER_HIDDEN_PREFIX} sha=abc1234)\n{body}"
    return {"id": 1, "content": {"raw": raw}, "user": {"account_id": account}}


_BB_BULLET = "### Findings\n- ⛔ **[Critical]** **[F1]** [security-reviewer] SQL injection"


def test_bitbucket_body_critical_is_a_blocker() -> None:
    body = _BB_BULLET + "\n" + build_id_map_marker({fingerprint(_CRIT): 1}, hidden=True)
    pb = _bitbucket([_bb_summary(body)]).prior_blocking_findings()
    assert pb.known is True
    assert [(b.label, b.severity) for b in pb.blockers] == [("F1", "Critical")]


def test_bitbucket_verdict_clears_the_blocker() -> None:
    fp = fingerprint(_CRIT)
    body = "\n".join([
        _BB_BULLET,
        build_id_map_marker({fp: 1}, hidden=True),
        build_verdicts_marker({fp: "dismissed"}, hidden=True),
    ])
    pb = _bitbucket([_bb_summary(body)]).prior_blocking_findings()
    assert pb.known is True
    assert pb.blockers == ()


def test_bitbucket_reads_the_notice_from_the_last_run() -> None:
    notice = render_notice(PriorBlockers(blockers=(PriorBlocker(severity="High", finding_id=5),)))
    pb = _bitbucket([_bb_summary("## AI Review Findings\n\n" + notice)]).prior_blocking_findings()
    assert [(b.label, b.severity) for b in pb.blockers] == [("F5", "High")]


def test_bitbucket_ignores_a_comment_from_another_account() -> None:
    pb = _bitbucket([_bb_summary(_BB_BULLET, account="mallory")]).prior_blocking_findings()
    assert pb.known is True
    assert pb.blockers == ()


def test_bitbucket_unknown_identity_fails_closed() -> None:
    pb = _bitbucket([_bb_summary(_BB_BULLET)], user_status=500).prior_blocking_findings()
    assert pb.known is False


def test_bitbucket_read_error_fails_closed() -> None:
    pb = _bitbucket([], comments_status=500).prior_blocking_findings()
    assert pb.known is False


def test_bitbucket_no_summary_yet_is_known_and_empty() -> None:
    pb = _bitbucket([]).prior_blocking_findings()
    assert pb.known is True
    assert pb.blockers == ()


def test_bitbucket_hint_says_when_verdicts_are_off() -> None:
    pb = _bitbucket([_bb_summary(_BB_BULLET)], verdicts=False).prior_blocking_findings()
    assert "AI_BITBUCKET_VERDICTS" in render_notice(pb)


def test_bitbucket_without_verdicts_clears_on_rereview_and_carries_path_and_line() -> None:
    body = _BB_BULLET + "\n" + build_id_map_marker({fingerprint(_CRIT): 1}, hidden=True)
    off = _bitbucket([_bb_summary(body)], verdicts=False).prior_blocking_findings()
    assert off.clears_on_rereview is True
    assert [(b.path, b.line) for b in off.blockers] == [("app/db.py", 10)]
    assert "full review" in off.hint
    on = _bitbucket([_bb_summary(body)], verdicts=True).prior_blocking_findings()
    assert on.clears_on_rereview is False


def test_drop_rereviewed_clears_only_on_a_full_run() -> None:
    from ai_pr_review.vcs._blockers import drop_rereviewed

    full = StaleScope.from_diff(_DIFF_DB, full=True)
    inc = StaleScope.from_diff(_DIFF_DB, full=False)
    blocker = PriorBlocker(severity="High", finding_id=1, path="app/db.py", line=10)
    assert drop_rereviewed(PriorBlockers.unknown(), full, []).known is False
    keep = PriorBlockers(blockers=(blocker,), clears_on_rereview=False)
    assert drop_rereviewed(keep, full, []).blockers == (blocker,)
    clear = PriorBlockers(blockers=(blocker,), clears_on_rereview=True)
    assert drop_rereviewed(clear, full, []).blockers == ()
    assert drop_rereviewed(clear, inc, []).blockers == (blocker,)
    assert drop_rereviewed(clear, full, [("app/db.py", 13)]).blockers == (blocker,)
    # The stored line is from an earlier commit, so a finding anywhere in the file keeps it.
    assert drop_rereviewed(clear, full, [("app/db.py", 14)]).blockers == (blocker,)
    assert drop_rereviewed(clear, full, [("app/db.py", 200)]).blockers == (blocker,)
    assert drop_rereviewed(clear, full, [("app/other.py", 10)]).blockers == ()
    other = StaleScope.from_diff(_DIFF_README, full=True)
    assert drop_rereviewed(clear, other, []).blockers == (blocker,)


def test_fingerprints_that_disagree_on_the_location_never_clear() -> None:
    old_fp = "security-reviewer|app/db.py|40|aaaaaaaaaaaa"
    new_fp = fingerprint(_CRIT)
    out = collect_prior_blockers(
        body_items=[(1, "Critical")], fingerprint_items=[(old_fp, "Critical")],
        verdicts={}, id_map={new_fp: 1, old_fp: 1},
    )
    assert len(out) == 1
    assert (out[0].path, out[0].line) == ("", None)


def test_drop_rereviewed_keeps_a_blocker_whose_code_moved_to_another_line() -> None:
    # The finding at line 10 was reported again at line 120 after edits above it.
    # The old line number says nothing, so the file-level match keeps the blocker.
    from ai_pr_review.vcs._blockers import drop_rereviewed

    scope = StaleScope.from_diff(_DIFF_DB, full=True)
    blocker = PriorBlocker(severity="High", finding_id=1, path="app/db.py", line=10)
    clear = PriorBlockers(blockers=(blocker,), clears_on_rereview=True)
    assert drop_rereviewed(clear, scope, [("app/db.py", 120)]).blockers == (blocker,)


# --- Bitbucket: blockers survive a run that could not read them ----------------


class _BbStore:
    """One bot summary comment that GET lists and PUT or POST replaces."""

    def __init__(self, raw: str, *, user_status: int = 200) -> None:
        self.raw = raw
        self.user_status = user_status

    def handler(self, req: httpx.Request) -> httpx.Response:
        import json as _json

        path = req.url.path.rstrip("/")
        if req.method == "GET" and path.endswith("/user"):
            if self.user_status >= 400:
                return httpx.Response(self.user_status, json={})
            return httpx.Response(200, json={"account_id": _BB_BOT})
        if req.method == "GET" and path.endswith("/comments/1"):
            return httpx.Response(200, json={
                "id": 1, "content": {"raw": self.raw}, "user": {"account_id": _BB_BOT}})
        if req.method == "GET" and path.endswith("/comments"):
            return httpx.Response(200, json={"values": [
                {"id": 1, "content": {"raw": self.raw}, "user": {"account_id": _BB_BOT}}]})
        if req.method in ("PUT", "POST") and "/comments" in path:
            self.raw = _json.loads(req.content)["content"]["raw"]
            return httpx.Response(200, json={"id": 1})
        return httpx.Response(200, json={})


def _bb_run(
    store: _BbStore, usage_warning: str, *, verdicts: bool = False, summary_text: str = "## AI Review\n\nwalkthrough"
) -> BitbucketProvider:
    from ai_pr_review.vcs.protocol import DiffContext

    cfg = BitbucketConfig(workspace="ws", repo_slug="repo", pr_id=7, email="x@y",
                          api_token="t", verdicts=verdicts)
    prov = BitbucketProvider(config=cfg, client=_client(store.handler, "https://api.bitbucket.org/2.0"))
    head = "a" * 40
    summary = prov.post_summary(summary_text, head)
    assert summary.ok, summary.error
    result = prov.post_findings([], DiffContext(diff_text=_DIFF_DB, head_sha=head), event="COMMENT",
                                usage_warning=usage_warning)
    assert result.ok, result.error
    return prov


def test_bitbucket_blockers_survive_a_run_that_could_not_read_them() -> None:
    from ai_pr_review.vcs._blockers import UNKNOWN_NOTICE

    notice = render_notice(PriorBlockers(blockers=(PriorBlocker(severity="High", finding_id=5),)))
    store = _BbStore(_bb_summary("## AI Review\n\n" + notice)["content"]["raw"])
    _bb_run(store, notice)  # a run that read them and still has the blocker
    _bb_run(store, UNKNOWN_NOTICE)  # a run that could not read them
    # The next run reads first, before it posts anything.
    cfg = BitbucketConfig(workspace="ws", repo_slug="repo", pr_id=7, email="x@y", api_token="t",
                          verdicts=False)
    after = BitbucketProvider(
        config=cfg, client=_client(store.handler, "https://api.bitbucket.org/2.0")
    ).prior_blocking_findings()
    assert after.known is True
    assert [(b.label, b.severity) for b in after.blockers] == [("F5", "High")]


def test_bitbucket_blockers_clear_when_a_run_reports_none() -> None:
    notice = render_notice(PriorBlockers(blockers=(PriorBlocker(severity="High", finding_id=5),)))
    store = _BbStore(_bb_summary("## AI Review\n\n" + notice)["content"]["raw"])
    _bb_run(store, notice)
    _bb_run(store, "")  # the run found nothing open, so it writes no notice and no marker
    assert _bb_run(store, "").prior_blocking_findings().blockers == ()


def test_bitbucket_blockers_marker_ignores_a_forged_shape() -> None:
    import base64
    import json as _json

    from ai_pr_review.vcs.marker import (
        BLOCKERS_MARKER_HIDDEN_PREFIX,
        build_blockers_marker,
        extract_blockers,
    )

    assert extract_blockers(build_blockers_marker([(3, "High"), (1, "Critical")])) == (
        (1, "Critical"), (3, "High"))
    bad = base64.b64encode(_json.dumps([[1, "Low"], ["x", "High"], [2], [True, "High"], 7]).encode()).decode()
    assert extract_blockers(f"{BLOCKERS_MARKER_HIDDEN_PREFIX}{bad})") == ()
    assert extract_blockers(f"{BLOCKERS_MARKER_HIDDEN_PREFIX}!!!)") == ()


def test_blockers_marker_past_the_cap_keeps_a_sentinel_that_blocks() -> None:
    from ai_pr_review.vcs.marker import build_blockers_marker, extract_blockers

    items = [(i, "High") for i in range(1, 151)]
    out = extract_blockers(build_blockers_marker(items))
    assert (0, "Critical") in out
    assert len(out) <= 100


def _bb_reader(store: _BbStore) -> BitbucketProvider:
    cfg = BitbucketConfig(workspace="ws", repo_slug="repo", pr_id=7, email="x@y", api_token="t",
                          verdicts=False)
    return BitbucketProvider(config=cfg, client=_client(store.handler, "https://api.bitbucket.org/2.0"))


def test_blockers_marker_holds_exactly_the_cap_without_a_sentinel() -> None:
    from ai_pr_review.vcs.marker import build_blockers_marker, extract_blockers

    at_cap = extract_blockers(build_blockers_marker([(i, "High") for i in range(1, 101)]))
    assert len(at_cap) == 100 and (0, "Critical") not in at_cap
    over = extract_blockers(build_blockers_marker([(i, "High") for i in range(1, 102)]))
    assert len(over) == 100 and (0, "Critical") in over


def test_blockers_marker_keeps_valid_entries_next_to_a_bad_one_and_flags_it() -> None:
    import base64
    import json as _json

    from ai_pr_review.vcs.marker import (
        BLOCKERS_MARKER_HIDDEN_PREFIX,
        extract_blockers,
        read_blockers,
    )

    raw = base64.b64encode(_json.dumps([[4, "High"], [1, "Low"], [2, "Critical"]]).encode()).decode()
    body = f"{BLOCKERS_MARKER_HIDDEN_PREFIX}{raw})"
    assert extract_blockers(body) == ((4, "High"), (2, "Critical"))
    assert read_blockers(body)[1] is True
    assert read_blockers("no marker here") == ((), False)


def test_blockers_marker_flags_an_unhashable_severity_instead_of_raising() -> None:
    import base64
    import json as _json

    from ai_pr_review.vcs.marker import BLOCKERS_MARKER_HIDDEN_PREFIX, read_blockers

    for bad in ([[1, ["High"]]], [[1, {}]], [[1, ["High"]], [2, "Critical"]]):
        raw = base64.b64encode(_json.dumps(bad).encode()).decode()
        items, corrupt = read_blockers(f"{BLOCKERS_MARKER_HIDDEN_PREFIX}{raw})")
        assert corrupt is True
        assert all(isinstance(sev, str) for _, sev in items)
    assert read_blockers(
        f"{BLOCKERS_MARKER_HIDDEN_PREFIX}"
        f"{base64.b64encode(_json.dumps([[1, ['High']], [2, 'Critical']]).encode()).decode()})"
    )[0] == ((2, "Critical"),)


def test_blockers_marker_writes_the_sentinel_once_when_the_input_has_it() -> None:
    from ai_pr_review.vcs.marker import BLOCKERS_SENTINEL, build_blockers_marker, read_blockers

    items = [BLOCKERS_SENTINEL, *[(i, "High") for i in range(1, 130)]]
    out, corrupt = read_blockers(build_blockers_marker(items))
    assert corrupt is False
    assert out.count(BLOCKERS_SENTINEL) == 1
    assert len(out) == 100


def test_bitbucket_first_unknown_run_after_upgrade_keeps_the_notice_blockers() -> None:
    from ai_pr_review.vcs._blockers import UNKNOWN_NOTICE

    notice = render_notice(PriorBlockers(blockers=(PriorBlocker(severity="High", finding_id=5),)))
    # The earlier comment has the visible notice and no marker, as before the upgrade.
    store = _BbStore(_bb_summary("## AI Review\n\n" + notice)["content"]["raw"])
    _bb_run(store, UNKNOWN_NOTICE)
    after = _bb_reader(store).prior_blocking_findings()
    assert after.known is True
    assert [(b.label, b.severity) for b in after.blockers] == [("F5", "High")]


def test_bitbucket_oversized_summary_on_an_unknown_run_keeps_the_blockers_marker() -> None:
    from ai_pr_review.vcs._blockers import UNKNOWN_NOTICE
    from ai_pr_review.vcs.bitbucket import _MAX_BITBUCKET_BODY_SIZE

    notice = render_notice(PriorBlockers(blockers=(PriorBlocker(severity="Critical", finding_id=9),)))
    store = _BbStore(_bb_summary("## AI Review\n\n" + notice)["content"]["raw"])
    _bb_run(store, notice)
    _bb_run(store, UNKNOWN_NOTICE, summary_text="## AI Review\n\n" + "word " * 60000)
    assert len(store.raw.encode("utf-8")) <= _MAX_BITBUCKET_BODY_SIZE + 2000
    after = _bb_reader(store).prior_blocking_findings()
    assert [(b.label, b.severity) for b in after.blockers] == [("F9", "Critical")]


def test_bitbucket_damaged_blockers_marker_reads_as_unknown() -> None:
    from ai_pr_review.vcs.marker import BLOCKERS_MARKER_HIDDEN_PREFIX

    store = _BbStore(_bb_summary("## AI Review\n\nbody\n\n" + f"{BLOCKERS_MARKER_HIDDEN_PREFIX}AAAA)")["content"]["raw"])
    assert _bb_reader(store).prior_blocking_findings().known is False


def test_bitbucket_unknown_run_over_a_damaged_marker_writes_the_sentinel() -> None:
    from ai_pr_review.vcs._blockers import UNKNOWN_NOTICE
    from ai_pr_review.vcs.marker import BLOCKERS_MARKER_HIDDEN_PREFIX

    store = _BbStore(_bb_summary("## AI Review\n\nbody\n\n" + f"{BLOCKERS_MARKER_HIDDEN_PREFIX}AAAA)")["content"]["raw"])
    _bb_run(store, UNKNOWN_NOTICE)
    after = _bb_reader(store).prior_blocking_findings()
    assert after.known is True
    assert [b.finding_id for b in after.blockers] == [0]


def test_the_sentinel_clears_only_on_a_full_run_with_a_known_state() -> None:
    from ai_pr_review.vcs._blockers import drop_rereviewed

    sentinel = PriorBlocker(severity="Critical", finding_id=0)
    real = PriorBlocker(severity="High", finding_id=3)
    state = PriorBlockers(blockers=(sentinel, real), clears_on_rereview=True)
    full = StaleScope.from_diff(_DIFF_DB, full=True)
    inc = StaleScope.from_diff(_DIFF_DB, full=False)
    # `real` has no path, so a re-review cannot clear it. Only the sentinel goes.
    assert drop_rereviewed(state, full, []).blockers == (real,)
    assert drop_rereviewed(state, inc, []).blockers == (sentinel, real)
    # With verdicts on (`clears_on_rereview` off) the sentinel stays on a full run.
    verdicts_on = PriorBlockers(blockers=(sentinel, real), clears_on_rereview=False)
    assert drop_rereviewed(verdicts_on, full, []).blockers == (sentinel, real)
    unknown = drop_rereviewed(PriorBlockers.unknown(), full, [])
    assert unknown.known is False


def test_a_summary_only_blocker_without_clears_on_rereview_survives_a_full_run() -> None:
    # GitLab's case: no verdicts, `clears_on_rereview` off, and the finding has no thread.
    # Nothing drops it, so it blocks on every later run. The docs list this as a known limit.
    from ai_pr_review.vcs._blockers import drop_rereviewed

    blockers = collect_prior_blockers(body_items=[(2, "High")], verdicts={}, id_map={})
    state = PriorBlockers(blockers=blockers, clears_on_rereview=False)
    full = StaleScope.from_diff(_DIFF_DB, full=True)
    assert [b.label for b in drop_rereviewed(state, full, []).blockers] == ["F2"]
    # The notice writes it into the next summary, and the next run reads it back.
    again = collect_prior_blockers(body_items=scan_body(render_notice(state)), verdicts={}, id_map={})
    assert [b.label for b in again] == ["F2"]


def test_the_unknown_notice_wording_is_pinned() -> None:
    # Bitbucket reads this text out of `usage_warning` to tell an unknown run. If you
    # change the wording, change that match in `BitbucketProvider.post_findings` first.
    from ai_pr_review.vcs._blockers import UNKNOWN_NOTICE

    assert UNKNOWN_NOTICE.startswith("**Earlier findings could not be read.**")
    assert render_notice(PriorBlockers.unknown()) == UNKNOWN_NOTICE


def test_bitbucket_a_run_without_the_bot_identity_keeps_later_runs_blocked() -> None:
    from ai_pr_review.vcs._blockers import UNKNOWN_NOTICE
    from ai_pr_review.vcs.protocol import DiffContext

    notice = render_notice(PriorBlockers(blockers=(PriorBlocker(severity="High", finding_id=5),)))
    store = _BbStore(_bb_summary("## AI Review\n\n" + notice)["content"]["raw"], user_status=403)
    cfg = BitbucketConfig(workspace="ws", repo_slug="repo", pr_id=7, email="x@y", api_token="t",
                          verdicts=False)
    base = "https://api.bitbucket.org/2.0"
    # The identity lookup fails, so this run cannot see the earlier comment and writes a new one.
    # The store keeps one comment, so the new body replaces the old one, as the newest comment does.
    run = BitbucketProvider(config=cfg, client=_client(store.handler, base))
    head = "a" * 40
    summary = run.post_summary("## AI Review\n\nwalkthrough", head)
    assert summary.ok, summary.error
    assert "F5" not in store.raw
    result = run.post_findings([], DiffContext(diff_text=_DIFF_DB, head_sha=head), event="COMMENT",
                               usage_warning=UNKNOWN_NOTICE, summary_comment_id=summary.comment_id)
    assert result.ok, result.error
    # The next run has its identity again and reads the newest comment as its state.
    store.user_status = 200
    after = BitbucketProvider(config=cfg, client=_client(store.handler, base)).prior_blocking_findings()
    assert after.known is True
    assert [(b.label, b.severity) for b in after.blockers] == [("F0", "Critical")]


def test_bitbucket_a_run_with_the_bot_identity_adds_no_sentinel_when_nothing_was_carried() -> None:
    from ai_pr_review.vcs._blockers import UNKNOWN_NOTICE
    from ai_pr_review.vcs.protocol import DiffContext

    # The earlier comment has no blockers and the identity resolves. An unknown notice alone must not plant F0,
    # or every later run on this PR would stay blocked.
    store = _BbStore(_bb_summary("## AI Review\n\nearlier walkthrough")["content"]["raw"])
    cfg = BitbucketConfig(workspace="ws", repo_slug="repo", pr_id=7, email="x@y", api_token="t",
                          verdicts=False)
    base = "https://api.bitbucket.org/2.0"
    run = BitbucketProvider(config=cfg, client=_client(store.handler, base))
    head = "a" * 40
    summary = run.post_summary("## AI Review\n\nwalkthrough", head)
    assert summary.ok, summary.error
    result = run.post_findings([], DiffContext(diff_text=_DIFF_DB, head_sha=head), event="COMMENT",
                               usage_warning=UNKNOWN_NOTICE, summary_comment_id=summary.comment_id)
    assert result.ok, result.error
    assert "F0" not in store.raw
    after = BitbucketProvider(config=cfg, client=_client(store.handler, base)).prior_blocking_findings()
    assert after.known is True
    assert after.blockers == ()


def test_bitbucket_reads_the_blockers_of_every_summary_comment_after_an_identity_failure() -> None:
    from ai_pr_review.vcs._blockers import drop_rereviewed
    from ai_pr_review.vcs.marker import build_blockers_marker

    # A run without the bot identity wrote a new comment (newest, id 2) with only the sentinel.
    # The older comment (id 1) still holds the real blocker, and nothing has deleted it yet.
    newest = _bb_summary("## AI Review\n\nwalkthrough\n" + build_blockers_marker(((0, "Critical"),)))
    newest["id"] = 2
    older = _bb_summary("## AI Review\n\n" + render_notice(
        PriorBlockers(blockers=(PriorBlocker(severity="High", finding_id=5),))))
    prior = _bitbucket([newest, older], verdicts=False).prior_blocking_findings()
    assert prior.known is True
    assert sorted((b.label, b.severity) for b in prior.blockers) == [("F0", "Critical"), ("F5", "High")]
    # A full run drops the sentinel. F5 has no path, so it stays and APPROVE stays blocked.
    after = drop_rereviewed(prior, StaleScope.from_diff(_DIFF_DB, full=True), [])
    assert [(b.label, b.severity) for b in after.blockers] == [("F5", "High")]


def test_gitlab_body_bullets_are_read_back_as_prior_blockers() -> None:
    """GHSA-r6qw: build the summary bullets with the real renderer, not by hand.

    A hand-written ``**[F1]**`` bullet hid that GitLab's real bullets had no
    finding id, so ``scan_body`` read nothing back and the next clean push
    could approve.
    """
    from ai_pr_review.findings.models import Finding
    from ai_pr_review.vcs.gitlab import _gitlab_body_bullets

    crit = Finding(severity="Critical", confidence=90, finding="SQL injection", file="app/db.py",
                   line=10, source="code-reviewer")
    med = Finding(severity="Medium", confidence=90, finding="style", file="app/db.py", line=12,
                  source="code-reviewer")
    bullets = _gitlab_body_bullets([crit, med], {("app/db.py", 10)})
    prov, _ = _gitlab([], notes=[_gl_summary("\n".join(bullets))])
    pb = prov.prior_blocking_findings()
    assert pb.known is True
    assert [b.severity for b in pb.blockers] == ["Critical"]
