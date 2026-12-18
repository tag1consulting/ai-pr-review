"""GHSA-w78g-2cr2-mhpm and #1119: who may approve, resume a fork cap, or count as a trusted fork author.

The rule is one permission check (write or higher, read from the collaborator permission API).
The approve step also refuses the pull request author and pins the review to the reviewed commit.
"""

from __future__ import annotations

import json as _json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from ai_pr_review.review.fork_budget import Caps, ForkBudget, render_entry
from ai_pr_review.review.fork_gate import APPROVAL_CONTEXT, ForkGateFacts, decide
from ai_pr_review.slash.github_ops import dismiss_by_finding_id, dismiss_inline_reply
from ai_pr_review.vcs._permission import fetch_permission, grants_write, has_write_permission
from ai_pr_review.vcs.github import GitHubConfig, GitHubProvider
from ai_pr_review.vcs.http import RecordingClient, RetryPolicy, TapeRecorder
from ai_pr_review.vcs.marker import INLINE_MARKER, build_id_map_marker

SHA_REVIEWED = "a" * 40
SHA_OTHER = "b" * 40
BOT = {"login": "github-actions[bot]"}


def _provider(handler: Callable[[httpx.Request], httpx.Response], pr_number: int = 1) -> GitHubProvider:
    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.github.com")
    client = RecordingClient(
        http=http, recorder=TapeRecorder(record_dir=None),
        retry_policy=RetryPolicy(attempts=1, base_backoff=0, jitter=False, sleep=lambda _s: None))
    return GitHubProvider(config=GitHubConfig(owner="o", repo="r", pr_number=pr_number, token="t"), client=client)


def _perm_handler(response: httpx.Response | Exception) -> Callable[[httpx.Request], httpx.Response]:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/repos/o/r/collaborators/alice/permission"
        if isinstance(response, Exception):
            raise response
        return response
    return handler


# --- the permission helper ----------------------------------------------------


@pytest.mark.parametrize("value", ["admin", "maintain", "write", "WRITE"])
def test_write_or_higher_is_allowed(value: str) -> None:
    prov = _provider(_perm_handler(httpx.Response(200, json={"permission": value, "role_name": value})))
    assert has_write_permission(prov.client, "o", "r", "alice") is True


@pytest.mark.parametrize("value", ["read", "triage", "none", ""])
def test_read_triage_and_none_are_denied(value: str) -> None:
    prov = _provider(_perm_handler(httpx.Response(200, json={"permission": value})))
    assert has_write_permission(prov.client, "o", "r", "alice") is False


@pytest.mark.parametrize("response", [
    httpx.Response(404, json={"message": "Not Found"}),
    httpx.Response(403, json={"message": "Resource not accessible by integration"}),
    httpx.Response(500, text="boom"),
    httpx.Response(200, content=b"not json"),
    httpx.Response(200, json=["write"]),
    httpx.Response(200, json={"role_name": "write"}),
    httpx.ConnectError("down"),
])
def test_api_errors_deny(response: httpx.Response | Exception) -> None:
    prov = _provider(_perm_handler(response))
    assert has_write_permission(prov.client, "o", "r", "alice") is False


@pytest.mark.parametrize("login", ["", "../admin", "a/b", "alice?x=1", "-alice", "a" * 40])
def test_an_invalid_login_is_denied_without_a_request(login: str) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("no request for an invalid login")

    assert fetch_permission(_provider(handler).client, "o", "r", login) == ""


def test_grants_write() -> None:
    assert grants_write("write") and grants_write("admin") and grants_write("maintain")
    assert not grants_write("read") and not grants_write("") and not grants_write("triage")


# --- the approve step ---------------------------------------------------------


def _inline_thread(tid: str, *, body: str, comment_db_id: int, review_db_id: int) -> dict[str, Any]:
    inner = {"body": body, "author": {"login": "github-actions[bot]"}, "databaseId": comment_db_id,
             "pullRequestReview": {"databaseId": review_db_id}}
    return {"id": tid, "isResolved": False, "comments": {"nodes": [inner]}}


def _threads(nodes: list[dict[str, Any]]) -> dict[str, Any]:
    return {"data": {"repository": {"pullRequest": {"reviewThreads": {
        "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}}}


class _World:
    """One open CHANGES_REQUESTED bot review (41) on SHA_REVIEWED with one unresolved thread."""

    def __init__(self, *, pr_author: str = "bob", pr_status: int = 200, review_commit: Any = SHA_REVIEWED,
                 roles: dict[str, tuple[str, str]] | None = None, role_status: int = 200,
                 head_sha: str = SHA_REVIEWED, body: str = f"x\n{INLINE_MARKER}", review_body: str | None = None,
                 review_put_status: int = 200, fail_threads_page2: bool = False,
                 fail_reviews_page2: bool = False) -> None:
        self.state = "CHANGES_REQUESTED"
        # login -> (permission, role_name) for the collaborator permission API. None means the
        # endpoint must not be called at all.
        self.roles = roles
        self.role_status = role_status
        self.role_requests: list[str] = []
        self.pr_author = pr_author
        self.pr_status = pr_status
        self.review_commit = review_commit
        self.head_sha = head_sha
        self.body = body
        # The review body and the thread body can differ, and a verdict write replaces the review body.
        self.review_body = body if review_body is None else review_body
        self.review_put_status = review_put_status
        # Page 1 of the thread list works and says there is more. Page 2 fails, so the list is partial.
        self.fail_threads_page2 = fail_threads_page2
        # Page 1 of the review list works and links to page 2, which fails. A blocker on page 2 stays hidden.
        self.fail_reviews_page2 = fail_reviews_page2
        self.approvals: list[dict[str, Any]] = []
        self.dismissals = 0
        self.review_puts: list[str] = []
        self.nodes = [_inline_thread("T1", body=body, comment_db_id=77, review_db_id=41)]

    def handler(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.method == "GET" and "/collaborators/" in req.url.path:
            self.role_requests.append(req.url.path)
            assert self.roles is not None, "the role endpoint must not be called"
            if self.role_status >= 400:
                return httpx.Response(self.role_status, text="nope")
            login = req.url.path.split("/")[-2]
            permission, role_name = self.roles.get(login, ("none", "none"))
            return httpx.Response(200, json={"permission": permission, "role_name": role_name})
        if req.method == "GET" and req.url.path == "/repos/o/r/pulls/1":
            if self.pr_status >= 400:
                return httpx.Response(self.pr_status, text="nope")
            return httpx.Response(200, json={"user": {"login": self.pr_author}, "head": {"sha": self.head_sha}})
        if req.method == "GET" and url.endswith("/reviews/41"):
            return httpx.Response(200, json={"id": 41, "state": self.state})
        if req.method == "GET" and "/reviews" in url:
            if self.fail_reviews_page2 and req.url.params.get("page") == "2":
                return httpx.Response(500, text="page 2 failed")
            headers = {"link": f'<{url.split("?")[0]}?page=2>; rel="next"'} if self.fail_reviews_page2 else {}
            return httpx.Response(200, headers=headers, json=[{
                "id": 41, "state": self.state, "user": BOT, "body": self.review_body, "commit_id": self.review_commit}])
        if req.method == "POST" and url.endswith("/graphql"):
            query = _json.loads(req.content).get("query", "")
            if "resolveReviewThread" in query:
                return httpx.Response(200, json={"data": {"resolveReviewThread": {"thread": {"id": "T1", "isResolved": True}}}})
            if self.fail_threads_page2:
                if _json.loads(req.content).get("variables", {}).get("after") is not None:
                    return httpx.Response(500, text="page 2 failed")
                page = _threads(self.nodes)
                page["data"]["repository"]["pullRequest"]["reviewThreads"]["pageInfo"] = {
                    "hasNextPage": True, "endCursor": "c1"}
                return httpx.Response(200, json=page)
            return httpx.Response(200, json=_threads(self.nodes))
        if req.method == "PUT" and "/dismissals" in url:
            self.dismissals += 1
            self.state = "DISMISSED"
            return httpx.Response(200, json={})
        if req.method == "PUT" and url.endswith("/reviews/41"):
            if self.review_put_status >= 400:
                return httpx.Response(self.review_put_status, text="nope")
            self.review_puts.append(_json.loads(req.content).get("body", ""))
            self.review_body = self.review_puts[-1]
            return httpx.Response(200, json={})
        if req.method == "POST" and url.endswith("/pulls/1/reviews"):
            self.approvals.append(_json.loads(req.content))
            return httpx.Response(200, json={"id": 999, "state": "APPROVED"})
        return httpx.Response(404)


@pytest.mark.parametrize("actor", ["bob", "BOB"])
def test_the_pr_author_cannot_approve_their_own_pr_through_an_inline_dismiss(actor: str) -> None:
    world = _World(pr_author="bob")
    result = dismiss_inline_reply(_provider(world.handler), 77, None, actor=actor, command="dismiss",
                                  approve_allowed=True)
    assert world.approvals == []
    assert result.pr_approved is False
    # A refused author changes nothing: no resolve, no dismissal, no verdict, no feedback.
    assert result.verdict_refused is True and result.acted is False and result.feedback_eligible is False
    assert result.thread_resolved is False and result.review_dismissed is False
    assert world.dismissals == 0 and world.review_puts == []
    assert "pull request author cannot clear a finding" in result.reply
    assert "nothing was changed" in result.reply


def test_the_pr_author_cannot_approve_their_own_pr_through_a_finding_id() -> None:
    body = f"[High] leak\n**[F4]**\n{INLINE_MARKER}\n" + build_id_map_marker({"security-reviewer|api.py|10|abc123456789": 4})
    world = _World(pr_author="bob", body=body)
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="bob", command="dismiss", approve_allowed=True)
    assert world.approvals == []
    assert result.pr_approved is False and result.thread_resolved is False
    assert result.verdict_refused is True and result.acted is False and result.feedback_eligible is False
    assert world.dismissals == 0 and world.review_puts == []


_FP = "security-reviewer|api.py|10|abc123456789"
_VERDICT_BODY = f"[High] leak\n**[F4]**\n{INLINE_MARKER}\n" + build_id_map_marker({_FP: 4})


@pytest.mark.parametrize("command", ["dismiss", "fixed"])
@pytest.mark.parametrize("actor", ["bob", "BOB"])
def test_the_pr_author_verdict_is_not_recorded_through_a_finding_id(command: str, actor: str) -> None:
    # A verdict in the marker clears the blocker on the next run, so the author must not write one.
    world = _World(pr_author="bob", body=_VERDICT_BODY)
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor=actor, command=command)
    assert world.review_puts == []
    assert "author" in result.reply


@pytest.mark.parametrize("command", ["dismiss", "fixed"])
def test_the_pr_author_verdict_is_not_recorded_through_an_inline_reply(command: str) -> None:
    world = _World(pr_author="bob", body=_VERDICT_BODY)
    result = dismiss_inline_reply(_provider(world.handler), 77, None, actor="bob", command=command)
    assert world.review_puts == []
    assert "author" in result.reply


def test_an_unreadable_pr_author_records_no_verdict() -> None:
    world = _World(pr_status=500, body=_VERDICT_BODY)
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="alice", command="dismiss")
    assert world.review_puts == [] and world.dismissals == 0
    assert result.verdict_refused is True and result.feedback_eligible is False
    assert "could not read the pull request author" in result.reply
    assert "cannot clear a finding" not in result.reply


@pytest.mark.parametrize("command", ["dismiss", "fixed"])
def test_a_verdict_from_another_user_is_recorded(command: str) -> None:
    world = _World(pr_author="bob", body=_VERDICT_BODY)
    dismiss_by_finding_id(_provider(world.handler), 4, actor="alice", command=command)
    assert len(world.review_puts) == 1
    assert _FP in world.review_puts[0]


def test_another_member_approves_and_the_approval_is_pinned_to_the_reviewed_commit() -> None:
    world = _World(pr_author="bob")
    result = dismiss_inline_reply(_provider(world.handler), 77, None, actor="alice", command="dismiss",
                                  approve_allowed=True)
    assert result.pr_approved is True
    assert len(world.approvals) == 1
    assert world.approvals[0]["event"] == "APPROVE"
    assert world.approvals[0]["commit_id"] == SHA_REVIEWED


def test_an_unreadable_pr_author_refuses_the_approve_before_any_dismissal() -> None:
    world = _World(pr_status=500)
    result = dismiss_inline_reply(_provider(world.handler), 77, None, actor="alice", command="dismiss",
                                  approve_allowed=True)
    assert world.approvals == []
    assert result.pr_approved is False
    assert sum("get_pr_author" in e for e in result.errors) == 1


@pytest.mark.parametrize("commit", [None, "", "abc", 5])
def test_a_review_without_a_usable_commit_refuses_the_approve(commit: Any) -> None:
    world = _World(review_commit=commit)
    result = dismiss_inline_reply(_provider(world.handler), 77, None, actor="alice", command="dismiss",
                                  approve_allowed=True)
    assert world.approvals == []
    assert result.pr_approved is False


def test_submit_approval_sends_commit_id() -> None:
    sent: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(_json.loads(req.content))
        return httpx.Response(200, json={"id": 1})

    ok, _status, _ = _provider(handler).submit_approval("all clear", commit_id=SHA_REVIEWED)
    assert ok and sent == [{"body": "all clear", "event": "APPROVE", "commit_id": SHA_REVIEWED}]


# --- the fork cap resume (rescan credit) --------------------------------------

RESCAN = "/ai-pr-review rescan"


def _budget_provider(permissions: dict[str, httpx.Response], comments: list[dict[str, Any]]) -> GitHubProvider:
    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/permission"):
            login = path.split("/")[-2]
            return permissions.get(login, httpx.Response(404, json={"message": "Not Found"}))
        if req.method == "POST":
            return httpx.Response(201, json={"id": 500})
        return httpx.Response(200, json=comments)

    prov = _provider(handler, pr_number=7)
    prov._pr_author_login = "the-fork-author"
    return prov


@pytest.mark.parametrize("association", ["OWNER", "MEMBER", "COLLABORATOR"])
def test_a_rescan_resumes_the_fork_cap_only_with_write_permission(association: str) -> None:
    comments = [
        {"id": 2, "user": {"login": "reader"}, "author_association": association, "body": RESCAN},
        {"id": 3, "user": {"login": "writer"}, "author_association": association, "body": RESCAN},
        {"id": 4, "user": {"login": "broken"}, "author_association": association, "body": RESCAN},
    ]
    prov = _budget_provider({
        "reader": httpx.Response(200, json={"permission": "read"}),
        "writer": httpx.Response(200, json={"permission": "write"}),
        "broken": httpx.Response(500, text="boom"),
    }, comments)
    _ledger, maintainer = prov.list_budget_comments()
    assert [cid for cid, _ in maintainer] == [3]


def test_an_org_member_without_write_earns_no_credit_end_to_end() -> None:
    created: list[str] = []
    comments = [
        {"id": 1, "user": BOT, "body": render_entry(1, 600, 0)},  # the pull request is at the cost cap
        {"id": 2, "user": {"login": "member"}, "author_association": "MEMBER", "body": RESCAN},
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/permission"):
            return httpx.Response(200, json={"permission": "read"})
        if req.method == "POST":
            created.append(req.content.decode())
            return httpx.Response(201, json={"id": 500})
        return httpx.Response(200, json=comments)

    prov = _provider(handler, pr_number=7)
    prov._pr_author_login = "the-fork-author"
    with pytest.raises(Exception, match="paused"):
        ForkBudget(prov, Caps()).precheck()
    assert created == []


def test_a_comment_that_is_not_a_rescan_makes_no_permission_request() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert not req.url.path.endswith("/permission")
        return httpx.Response(200, json=[
            {"id": 2, "user": {"login": "member"}, "author_association": "MEMBER", "body": "looks good"}])

    prov = _provider(handler, pr_number=7)
    prov._pr_author_login = "the-fork-author"
    assert prov.list_budget_comments() == ([], [])


# --- the fork gate (#1119) ----------------------------------------------------

SHA_A = "c" * 40


def _facts(association: str, permission: str = "") -> ForkGateFacts:
    return ForkGateFacts(head_repo="mallory/r", base_repo="o/r", approval_state="", author_login="mallory",
                         author_association=association, author_permission=permission)


@pytest.mark.parametrize("permission", ["read", "triage", "none", ""])
def test_a_collaborator_without_write_is_not_trusted(permission: str) -> None:
    decision = decide("pull_request_target", SHA_A, _facts("COLLABORATOR", permission), key_present=True, policy="auto")
    assert decision.allowed and decision.mode == "fork" and decision.profile is not None


@pytest.mark.parametrize("permission", ["write", "maintain", "admin"])
def test_a_collaborator_with_write_is_trusted(permission: str) -> None:
    decision = decide("pull_request_target", SHA_A, _facts("COLLABORATOR", permission), key_present=True, policy="auto")
    assert decision.mode == "trusted"


def test_owner_and_member_keep_the_association_rule() -> None:
    kw: dict[str, Any] = {"key_present": True, "policy": "auto"}
    assert decide("pull_request_target", SHA_A, _facts("OWNER"), **kw).mode == "trusted"
    assert decide("pull_request_target", SHA_A, _facts("MEMBER"), trusted=("MEMBER",), **kw).mode == "trusted"
    # Write access does not add an association that the list does not name.
    assert decide("pull_request_target", SHA_A, _facts("COLLABORATOR", "write"), trusted=("OWNER",), **kw).mode == "fork"
    assert decide("pull_request_target", SHA_A, _facts("COLLABORATOR", "write"), trusted=(), **kw).mode == "fork"


def _pr_json(association: str) -> dict[str, Any]:
    return {"base": {"repo": {"full_name": "o/r"}}, "head": {"repo": {"full_name": "mallory/r"}},
            "user": {"login": "mallory"}, "author_association": association}


@pytest.mark.parametrize(("perm_response", "expected"), [
    (httpx.Response(200, json={"permission": "read"}), "read"),
    (httpx.Response(200, json={"permission": "write"}), "write"),
    (httpx.Response(404, json={"message": "Not Found"}), ""),
])
def test_the_facts_carry_the_permission_of_a_collaborator(perm_response: httpx.Response, expected: str) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/repos/o/r/collaborators/mallory/permission":
            return perm_response
        return httpx.Response(200, json=_pr_json("COLLABORATOR"))

    facts = _provider(handler, pr_number=7).get_fork_gate_facts(SHA_A, APPROVAL_CONTEXT, read_approval=False)
    assert facts is not None and facts.author_permission == expected


@pytest.mark.parametrize("association", ["OWNER", "MEMBER"])
def test_the_facts_make_no_permission_request_for_owner_or_member(association: str) -> None:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        return httpx.Response(200, json=_pr_json(association))

    facts = _provider(handler, pr_number=7).get_fork_gate_facts(SHA_A, APPROVAL_CONTEXT, read_approval=False)
    assert facts is not None and paths == ["/repos/o/r/pulls/7"]


@pytest.mark.parametrize("command", ["dismiss", "fixed"])
def test_a_refused_author_command_is_not_feedback_eligible_and_does_nothing(command: str) -> None:
    world = _World(pr_author="bob", body=_VERDICT_BODY)
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="bob", command=command)
    assert result.verdict_refused is True
    assert result.acted is False and result.feedback_eligible is False
    assert world.dismissals == 0 and world.review_puts == [] and world.approvals == []


def test_an_unsaved_verdict_is_reported_not_claimed() -> None:
    world = _World(pr_author="bob", body=_VERDICT_BODY)

    def failing_put(req: httpx.Request) -> httpx.Response:
        if req.method == "PUT" and req.url.path.endswith("/reviews/41"):
            return httpx.Response(500, text="boom")
        return world.handler(req)

    result = dismiss_by_finding_id(_provider(failing_put), 4, actor="alice", command="dismiss")
    assert result.verdict_refused is False
    assert "verdict could not be saved" in result.reply
    assert "suppressed on future review runs" not in result.reply


def test_a_saved_verdict_keeps_the_suppression_wording() -> None:
    world = _World(pr_author="bob", body=_VERDICT_BODY)
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="alice", command="dismiss")
    assert len(world.review_puts) == 1
    assert "verdict could not be saved" not in result.reply


# --- the approve step reads earlier blockers (GHSA-r6qw-75pj-xmjm) ---------------

_HIGH_F4 = f"- \u26d4 **[High]** **[F4]** [security-reviewer] leak\n{INLINE_MARKER}\n" + build_id_map_marker({_FP: 4})


def test_approve_is_refused_while_a_body_level_high_finding_has_no_verdict() -> None:
    # F9 has no thread, so the unresolved-thread count cannot see it.
    review_body = "x\n- \u26d4 **[High]** **[F9]** [security-reviewer] body-level leak\n" + INLINE_MARKER
    world = _World(pr_author="bob", review_body=review_body)
    result = dismiss_inline_reply(_provider(world.handler), 77, None, actor="alice", command="dismiss",
                                  approve_allowed=True)
    assert world.approvals == []
    assert result.pr_approved is False
    assert "Earlier High or Critical findings are still open (F9 (High))" in result.reply
    assert "Only a verdict clears one" in result.reply


def test_approve_is_refused_when_the_last_review_withheld_approval_for_unread_files() -> None:
    """GHSA-7qgj: the CLI veto has a slash twin, so a verdict cannot approve over unread files."""
    from ai_pr_review.orchestrate import _unreviewed_files_notice

    review_body = "x\n\n" + _unreviewed_files_notice(("run.sh",)) + "\n" + INLINE_MARKER
    world = _World(pr_author="bob", review_body=review_body)
    result = dismiss_inline_reply(_provider(world.handler), 77, None, actor="alice", command="dismiss",
                                  approve_allowed=True)
    # The plain per-review dismiss may still run, as for any refused approve. Only the APPROVE is vetoed.
    assert world.approvals == []
    assert result.pr_approved is False
    assert "did not read some changed text files" in result.reply


def test_approve_is_refused_when_the_newest_review_body_was_truncated() -> None:
    """The unread-files notice sits near the end, so a truncated body cannot prove it was absent."""
    from ai_pr_review.vcs._body import TRUNCATION_MARKER

    world = _World(pr_author="bob", review_body=f"x\n---\n*{TRUNCATION_MARKER} - body exceeded*\n{INLINE_MARKER}")
    result = dismiss_inline_reply(_provider(world.handler), 77, None, actor="alice", command="dismiss",
                                  approve_allowed=True)
    assert world.approvals == []
    assert result.pr_approved is False


def test_approve_is_refused_when_the_head_moved_after_the_last_review() -> None:
    """The approval is pinned to the reviewed commit, which says nothing about a newer head."""
    world = _World(pr_author="bob", head_sha=SHA_OTHER)
    result = dismiss_inline_reply(_provider(world.handler), 77, None, actor="alice", command="dismiss",
                                  approve_allowed=True)
    assert world.approvals == []
    assert result.pr_approved is False
    assert "changed after the last review" in result.reply


def test_dismiss_leaves_the_review_while_an_unverdicted_blocker_is_open() -> None:
    """GHSA-r6qw: the plain dismiss path must not hide an open High finding.

    F9 is body-level, so it has no thread. The thread on the other finding is
    resolved by the command, so the unresolved-thread count alone says the review
    is clear. approve_allowed is False, so only the per-review dismiss can act.
    """
    review_body = "x\n- \u26d4 **[High]** **[F9]** [security-reviewer] body-level leak\n" + INLINE_MARKER
    world = _World(pr_author="bob", review_body=review_body)
    result = dismiss_inline_reply(_provider(world.handler), 77, None, actor="alice", command="dismiss",
                                  approve_allowed=False)
    assert world.dismissals == 0
    assert world.state == "CHANGES_REQUESTED"
    assert result.review_dismissed is False


def test_dismiss_still_works_when_no_blocker_is_open() -> None:
    world = _World(pr_author="bob")
    result = dismiss_inline_reply(_provider(world.handler), 77, None, actor="alice", command="dismiss",
                                  approve_allowed=False)
    assert world.dismissals == 1
    assert result.review_dismissed is True


def test_approve_is_refused_when_the_verdict_could_not_be_saved() -> None:
    world = _World(pr_author="bob", body=_HIGH_F4, review_put_status=500)
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="alice", command="dismiss",
                                   approve_allowed=True)
    assert world.review_puts == []
    assert world.approvals == []
    assert result.pr_approved is False
    assert "could not be saved" in result.reply
    assert "F4 (High)" in result.reply


def test_approve_goes_ahead_when_the_verdict_was_saved() -> None:
    # The same finding as above, but the write works, so the next read sees the verdict.
    world = _World(pr_author="bob", body=_HIGH_F4)
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="alice", command="dismiss",
                                   approve_allowed=True)
    assert len(world.review_puts) == 1
    assert len(world.approvals) == 1
    assert result.pr_approved is True


def test_the_blockers_check_fails_closed_on_a_read_error() -> None:
    from ai_pr_review.slash.github_ops import _BLOCKERS_UNREADABLE_NOTE, _open_blockers_note

    class _Broken:
        def _prior_blockers_from(self, reviews: Any, threads: Any) -> Any:
            raise RuntimeError("boom")

    broken: Any = _Broken()
    assert _open_blockers_note(
        broken, [], [], list_failed=False, threads_failed=False) == _BLOCKERS_UNREADABLE_NOTE
    # A review list or thread list that failed part way can hide a blocker, so it refuses without reading.
    assert _open_blockers_note(
        broken, [], [], list_failed=True, threads_failed=False) == _BLOCKERS_UNREADABLE_NOTE
    assert _open_blockers_note(
        broken, [], [], list_failed=False, threads_failed=True) == _BLOCKERS_UNREADABLE_NOTE


def test_approve_is_refused_when_the_thread_list_is_partial_through_an_inline_reply() -> None:
    world = _World(pr_author="bob", fail_threads_page2=True)
    result = dismiss_inline_reply(_provider(world.handler), 77, None, actor="alice", command="dismiss",
                                  approve_allowed=True)
    assert world.approvals == []
    assert result.pr_approved is False
    assert "earlier findings could not be read" in result.reply


def test_approve_is_refused_when_the_thread_list_is_partial_through_a_finding_id() -> None:
    world = _World(pr_author="bob", body=_HIGH_F4, fail_threads_page2=True)
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="alice", command="dismiss",
                                   approve_allowed=True)
    assert world.approvals == []
    assert result.pr_approved is False
    assert "earlier findings could not be read" in result.reply


# --- an unsaved verdict always leaves a cause in the run log -----------------------


@pytest.mark.parametrize(("fingerprint", "reviews", "cause"), [
    (None, [{"id": 1, "body": "x"}], "no fingerprint"),
    ("fp", [], "no bot review"),
])
def test_a_skipped_verdict_write_logs_why(
    caplog: pytest.LogCaptureFixture, fingerprint: str | None, reviews: list[dict[str, Any]], cause: str
) -> None:
    import logging

    from ai_pr_review.slash.github_ops import _record_verdict

    provider = _provider(lambda req: httpx.Response(404))
    with caplog.at_level(logging.WARNING):
        assert _record_verdict(provider, reviews, fingerprint, "dismissed") is False
    assert any(cause in r.getMessage() for r in caplog.records)


def test_approve_is_refused_when_the_review_list_is_partial() -> None:
    # Page 1 shows no open blocker, so only the failed page 2 can account for the refusal.
    world = _World(pr_author="bob", fail_reviews_page2=True)
    result = dismiss_inline_reply(_provider(world.handler), 77, None, actor="alice", command="dismiss",
                                  approve_allowed=True)
    assert world.approvals == []
    assert result.pr_approved is False
    assert "earlier findings could not be read" in result.reply


def test_a_partial_thread_list_leaves_the_review_active_through_an_inline_reply() -> None:
    # The thread on page 1 is resolved, but an unresolved thread on the failed page 2 is invisible.
    # The review stays CHANGES_REQUESTED, so it keeps blocking the merge.
    world = _World(pr_author="bob", fail_threads_page2=True)
    result = dismiss_inline_reply(_provider(world.handler), 77, None, actor="alice", command="dismiss",
                                  approve_allowed=False)
    assert result.thread_resolved is True
    assert world.dismissals == 0 and world.state == "CHANGES_REQUESTED"
    assert result.review_dismissed is False


def test_a_partial_thread_list_leaves_the_review_active_through_a_finding_id() -> None:
    world = _World(pr_author="bob", body=_HIGH_F4, fail_threads_page2=True)
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="alice", command="dismiss",
                                   approve_allowed=False)
    assert result.thread_resolved is True
    assert world.dismissals == 0 and world.state == "CHANGES_REQUESTED"
    assert result.review_dismissed is False


# --- a body-level verdict can make the PR fully resolved (GHSA-r6qw-75pj-xmjm) -----------

_FP9 = "security-reviewer|api.py|20|def987654321"
_BODY_F9 = (f"x\n### Findings not attached to specific lines\n- \u26d4 **[High]** **[F9]** [security-reviewer] body-level leak\n{INLINE_MARKER}\n"
            + build_id_map_marker({_FP9: 9}))
_BODY_F9_F8 = (f"x\n### Findings not attached to specific lines\n- \u26d4 **[High]** **[F9]** [security-reviewer] body-level leak\n"
               f"- \u26d4 **[High]** **[F8]** [security-reviewer] other leak\n{INLINE_MARKER}\n"
               + build_id_map_marker({_FP9: 9, "security-reviewer|api.py|30|aaa111222333": 8}))


def _all_threads_resolved(world: _World) -> _World:
    for node in world.nodes:
        node["isResolved"] = True
    return world


def test_a_body_level_verdict_approves_when_it_clears_the_last_blocker() -> None:
    world = _all_threads_resolved(_World(pr_author="bob", review_body=_BODY_F9))
    result = dismiss_by_finding_id(_provider(world.handler), 9, actor="alice", command="dismiss",
                                   approve_allowed=True)
    assert len(world.review_puts) == 1
    assert len(world.approvals) == 1
    assert result.pr_approved is True and result.review_dismissed is True
    assert "the PR has been approved" in result.reply


def test_a_body_level_verdict_does_not_approve_without_the_approve_flag() -> None:
    world = _all_threads_resolved(_World(pr_author="bob", review_body=_BODY_F9))
    result = dismiss_by_finding_id(_provider(world.handler), 9, actor="alice", command="dismiss",
                                   approve_allowed=False)
    assert len(world.review_puts) == 1
    assert world.approvals == [] and result.pr_approved is False


def test_a_body_level_verdict_does_not_approve_while_another_blocker_is_open() -> None:
    world = _all_threads_resolved(_World(pr_author="bob", review_body=_BODY_F9_F8))
    result = dismiss_by_finding_id(_provider(world.handler), 9, actor="alice", command="dismiss",
                                   approve_allowed=True)
    assert world.approvals == [] and result.pr_approved is False
    assert "F8 (High)" in result.reply and "F9" not in result.reply.split("still open")[-1]


def test_a_body_level_verdict_that_could_not_be_saved_does_not_approve() -> None:
    world = _all_threads_resolved(_World(pr_author="bob", review_body=_BODY_F9, review_put_status=500))
    result = dismiss_by_finding_id(_provider(world.handler), 9, actor="alice", command="dismiss",
                                   approve_allowed=True)
    assert world.approvals == [] and result.pr_approved is False
    assert "could not be saved" in result.reply


# --- an earlier review is not left at CHANGES_REQUESTED with nothing open (round 2) ---

_FP5 = "security-reviewer|api.py|20|def987654321"


class _TwoReviews:
    """Two open CHANGES_REQUESTED bot reviews (41 and 42), each with one inline High thread.

    Review 41 holds F4 on thread T1 and review 42 holds F5 on thread T2. A
    resolve call marks the named thread resolved, and a dismissal marks the
    review DISMISSED, so the states stay consistent across commands.
    """

    def __init__(self, *, body_level_second: bool = False) -> None:
        self.states = {41: "CHANGES_REQUESTED", 42: "CHANGES_REQUESTED"}
        self.bodies = {
            41: f"- **[High]** **[F4]** leak\n{INLINE_MARKER}\n" + build_id_map_marker({_FP: 4}),
            42: f"- **[High]** **[F5]** more\n{INLINE_MARKER}\n" + build_id_map_marker({_FP5: 5}),
        }
        self.body_level_second = body_level_second
        self.nodes = [_inline_thread("T1", body=_VERDICT_BODY, comment_db_id=77, review_db_id=41)]
        if body_level_second:
            self.bodies[42] = (
                "### Findings not attached to specific lines\n"
                "- **[High]** **[F5]** more\n" + build_id_map_marker({_FP5: 5})
            )
        if not body_level_second:
            # With body_level_second, F5 is a body-level finding of review 42: no thread backs it.
            thread5 = f"[High] more\n**[F5]**\n{INLINE_MARKER}\n" + build_id_map_marker({_FP5: 5})
            self.nodes.append(_inline_thread("T2", body=thread5, comment_db_id=78, review_db_id=42))

    def handler(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.method == "GET" and req.url.path == "/repos/o/r/pulls/1":
            return httpx.Response(200, json={"user": {"login": "bob"}, "head": {"sha": SHA_REVIEWED}})
        for rid in (41, 42):
            if req.method == "GET" and url.endswith(f"/reviews/{rid}"):
                return httpx.Response(200, json={"id": rid, "state": self.states[rid]})
        if req.method == "GET" and "/reviews" in url:
            return httpx.Response(200, json=[
                {"id": rid, "state": self.states[rid], "user": BOT, "body": self.bodies[rid],
                 "commit_id": SHA_REVIEWED} for rid in (41, 42)])
        if req.method == "POST" and url.endswith("/graphql"):
            payload = _json.loads(req.content)
            if "resolveReviewThread" in payload.get("query", ""):
                tid = payload["variables"]["threadId"] if "threadId" in payload.get("variables", {}) else ""
                for node in self.nodes:
                    if node["id"] == tid or not tid:
                        node["isResolved"] = True
                return httpx.Response(200, json={"data": {"resolveReviewThread": {
                    "thread": {"id": tid, "isResolved": True}}}})
            return httpx.Response(200, json=_threads(self.nodes))
        if req.method == "PUT" and "/dismissals" in url:
            rid = int(url.split("/reviews/")[1].split("/")[0])
            self.states[rid] = "DISMISSED"
            return httpx.Response(200, json={})
        if req.method == "PUT" and "/reviews/" in url:
            rid = int(url.rsplit("/", 1)[1])
            self.bodies[rid] = _json.loads(req.content).get("body", "")
            return httpx.Response(200, json={})
        return httpx.Response(404)


def test_two_reviews_with_one_high_each_are_both_dismissed_once_the_last_is_cleared() -> None:
    world = _TwoReviews()
    provider = _provider(world.handler)
    dismiss_by_finding_id(provider, 4, actor="alice", command="dismiss", approve_allowed=False)
    # F5 is still open, so nothing may be dismissed yet.
    assert world.states == {41: "CHANGES_REQUESTED", 42: "CHANGES_REQUESTED"}
    dismiss_by_finding_id(_provider(world.handler), 5, actor="alice", command="dismiss", approve_allowed=False)
    assert world.states == {41: "DISMISSED", 42: "DISMISSED"}


def test_a_review_with_an_open_inline_high_is_not_dismissed_by_the_sweep() -> None:
    world = _TwoReviews()
    dismiss_by_finding_id(_provider(world.handler), 4, actor="alice", command="dismiss", approve_allowed=False)
    assert world.states[42] == "CHANGES_REQUESTED"
    assert world.states[41] == "CHANGES_REQUESTED"


def test_a_body_level_verdict_dismisses_the_review_that_an_inline_verdict_left_open() -> None:
    world = _TwoReviews(body_level_second=True)
    dismiss_by_finding_id(_provider(world.handler), 4, actor="alice", command="dismiss", approve_allowed=False)
    assert world.states[41] == "CHANGES_REQUESTED"
    dismiss_by_finding_id(_provider(world.handler), 5, actor="alice", command="dismiss", approve_allowed=False)
    assert world.states == {41: "DISMISSED", 42: "DISMISSED"}


def test_a_body_level_verdict_dismisses_nothing_while_an_inline_high_is_open() -> None:
    world = _TwoReviews(body_level_second=True)
    dismiss_by_finding_id(_provider(world.handler), 5, actor="alice", command="dismiss", approve_allowed=False)
    assert world.states == {41: "CHANGES_REQUESTED", 42: "CHANGES_REQUESTED"}


# --- the opt-in author exception (AI_AUTHOR_VERDICT_ROLE) ---------------------------------------

from ai_pr_review.vcs._permission import (  # noqa: E402
    author_verdict_role_allows,
    fetch_role,
    normalize_author_verdict_role,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [("none", "none"), ("maintain", "maintain"), ("admin", "admin"), (" Admin ", "admin"), ("MAINTAIN", "maintain"),
     ("write", "none"), ("true", "none"), ("", "none"), ("owner", "none")],
)
def test_the_setting_is_normalized_and_an_unknown_value_is_none(value: str, expected: str) -> None:
    assert normalize_author_verdict_role(value) == expected


@pytest.mark.parametrize(
    ("setting", "permission", "role_name", "allowed"),
    [
        ("none", "admin", "admin", False),
        ("admin", "admin", "admin", True),
        ("admin", "write", "maintain", False),
        ("admin", "write", "write", False),
        ("maintain", "admin", "admin", True),
        ("maintain", "write", "maintain", True),
        ("maintain", "write", "write", False),
        ("maintain", "read", "triage", False),
        ("maintain", "write", "release-manager", False),  # a custom role fails closed
        ("maintain", "", "", False),
        ("garbage", "admin", "admin", False),
    ],
)
def test_the_role_matrix(setting: str, permission: str, role_name: str, allowed: bool) -> None:
    assert author_verdict_role_allows(setting, permission, role_name) is allowed


def test_fetch_role_reads_permission_and_role_name_lowercased() -> None:
    prov = _provider(_perm_handler(httpx.Response(200, json={"permission": "WRITE", "role_name": "Maintain"})))
    assert fetch_role(prov.client, "o", "r", "alice") == ("write", "maintain")


@pytest.mark.parametrize(
    "response",
    [httpx.Response(404), httpx.Response(500), httpx.Response(200, text="not json"),
     httpx.Response(200, json=["x"]), httpx.Response(200, json={}), httpx.ConnectError("down")],
)
def test_fetch_role_fails_closed(response: httpx.Response | Exception) -> None:
    prov = _provider(_perm_handler(response))
    assert fetch_role(prov.client, "o", "r", "alice") == ("", "")


def test_fetch_role_makes_no_request_for_an_invalid_login() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("no request for an invalid login")

    assert fetch_role(_provider(handler).client, "o", "r", "../evil") == ("", "")


def _author_world(role: tuple[str, str] | None, **kwargs: Any) -> _World:
    roles = None if role is None else {"bob": role}
    return _World(pr_author="bob", body=_VERDICT_BODY, roles=roles, **kwargs)


def test_the_default_setting_never_asks_for_a_role_and_still_refuses_the_author() -> None:
    world = _author_world(None)  # the role endpoint would raise
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="bob", command="dismiss")
    assert result.verdict_refused is True and world.review_puts == [] and world.role_requests == []
    assert "cannot clear a finding on their own pull request, so nothing was changed" in result.reply


def _waiver_world(role: tuple[str, str] | None, **kwargs: Any) -> _World:
    """Like `_author_world`, but the finding is a real High one that `prior_blocking_findings` reads."""
    from ai_pr_review.findings.models import Finding
    from ai_pr_review.vcs._finding_ids import fingerprint
    from ai_pr_review.vcs.github import _build_inline_comment_body

    finding = Finding(severity="High", confidence=90, category="injection", source="security-reviewer",
                      file="api.py", line=10, finding="leak", remediation="x")
    thread_body = _build_inline_comment_body(finding, finding_id=4)
    review_body = f"review\n{INLINE_MARKER}\n" + build_id_map_marker({fingerprint(finding): 4})
    roles = None if role is None else {"bob": role}
    world = _World(pr_author="bob", body=thread_body, review_body=review_body, roles=roles, **kwargs)
    # GraphQL reports the bot as `github-actions`, without the `[bot]` that REST adds.
    world.nodes[0]["comments"]["nodes"][0]["author"]["login"] = "github-actions"
    world.waiver_fp = fingerprint(finding)  # type: ignore[attr-defined]
    return world


_REASON = "the scanner reads a stale cache here"
_SHA40 = "a" * 40


@pytest.mark.parametrize(("setting", "role"), [("admin", ("admin", "admin")), ("maintain", ("write", "maintain")),
                                                ("maintain", ("admin", "admin"))])
def test_an_author_with_a_role_that_meets_the_setting_records_a_waiver_not_a_verdict(
    setting: str, role: tuple[str, str]
) -> None:
    """A verdict clears a blocker on every later run, and a later clean run would approve the
    author's own PR. The author exception therefore records a waiver, never a verdict."""
    from ai_pr_review.vcs._waivers import extract_waivers
    from ai_pr_review.vcs.marker import extract_verdicts

    world = _waiver_world(role)
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="bob", command="false-positive",
                                   author_verdict_role=setting, reason=_REASON)
    assert result.verdict_refused is False
    assert result.thread_resolved is True and result.acted is True
    assert result.feedback_eligible is False and result.pr_approved is False
    assert result.author_exception == setting
    assert extract_verdicts(world.review_body) == {}
    waiver = extract_waivers(world.review_body)[world.waiver_fp]
    assert (waiver.actor, waiver.command, waiver.severity) == ("bob", "false-positive", "High")
    assert waiver.reason == _REASON and waiver.finding_id == 4
    assert world.approvals == []
    # The waived finding no longer holds the stale CHANGES_REQUESTED review.
    assert result.review_dismissed is True and world.dismissals == 1
    assert "will not approve" in result.reply


def test_a_high_finding_needs_a_written_reason_from_the_author() -> None:
    world = _waiver_world(("admin", "admin"))
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="bob", command="dismiss",
                                   author_verdict_role="admin")
    assert result.verdict_refused is True and result.author_exception == ""
    assert "needs a written reason" in result.reply
    assert world.review_puts == [] and world.dismissals == 0


def test_fixed_from_the_author_needs_a_sha_that_the_pull_request_contains() -> None:
    from .test_fix_commit_verification import LATER, REVIEWED, _Fix

    world = _waiver_world(("admin", "admin"))
    fix = _Fix(world, commits=[REVIEWED, LATER], files={LATER: ["api.py"]})
    short = dismiss_by_finding_id(_provider(fix.handler), 4, actor="bob", command="fixed",
                                  author_verdict_role="admin", commit_sha="abc1234")
    assert short.verdict_refused is True and "not a commit of this pull request" in short.reply
    assert world.review_puts == []
    ok = dismiss_by_finding_id(_provider(fix.handler), 4, actor="bob", command="fixed",
                               author_verdict_role="admin", commit_sha=LATER)
    assert ok.verdict_refused is False and ok.pr_approved is False


def test_the_author_exception_applies_to_an_inline_reply_too() -> None:
    from ai_pr_review.vcs._waivers import extract_waivers

    from .test_fix_commit_verification import LATER, REVIEWED, _Fix

    world = _waiver_world(("admin", "admin"))
    fix = _Fix(world, commits=[REVIEWED, LATER], files={LATER: ["api.py"]})
    result = dismiss_inline_reply(_provider(fix.handler), 77, None, actor="bob", command="fixed",
                                  author_verdict_role="admin", commit_sha=LATER)
    assert result.verdict_refused is False and result.author_exception == "admin"
    assert result.thread_resolved is True
    assert extract_waivers(world.review_body)[world.waiver_fp].sha == LATER
    assert result.feedback_eligible is False


@pytest.mark.parametrize(
    ("setting", "role", "shown"),
    [("admin", ("write", "maintain"), "maintain"), ("maintain", ("write", "write"), "write"),
     ("maintain", ("write", "release-manager"), "release-manager"), ("admin", ("read", "read"), "read"),
     ("maintain", ("none", "none"), "none")],
)
def test_an_author_whose_role_is_too_low_is_refused_and_told_why(setting: str, role: tuple[str, str], shown: str) -> None:
    world = _waiver_world(role)
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="bob", command="dismiss",
                                   author_verdict_role=setting)
    assert result.verdict_refused is True and result.author_exception == ""
    assert world.review_puts == [] and world.dismissals == 0
    assert f"({setting})" in result.reply and f"`{shown}`" in result.reply


def test_an_unreadable_role_refuses_the_author() -> None:
    world = _waiver_world(("admin", "admin"), role_status=500)
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="bob", command="dismiss",
                                   author_verdict_role="admin")
    assert result.verdict_refused is True and world.review_puts == []
    assert "`unknown`" in result.reply


def test_an_unknown_setting_value_keeps_the_rule() -> None:
    world = _waiver_world(None)
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="bob", command="dismiss",
                                   author_verdict_role="true")
    assert result.verdict_refused is True and world.role_requests == []


def test_an_unreadable_pr_author_is_still_refused_under_the_exception() -> None:
    world = _World(pr_status=500, body=_VERDICT_BODY, roles=None)
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="bob", command="dismiss",
                                   author_verdict_role="admin")
    assert result.verdict_refused is True and world.review_puts == [] and world.role_requests == []
    assert "could not read the pull request author" in result.reply


def test_the_exception_never_lets_the_author_approve_their_own_pr() -> None:
    """GHSA-w78g-2cr2-mhpm: the clear may go through, but the APPROVE step has its own author check."""
    world = _World(pr_author="bob", roles={"bob": ("admin", "admin")})
    result = dismiss_inline_reply(_provider(world.handler), 77, None, actor="bob", command="dismiss",
                                  approve_allowed=True, author_verdict_role="admin")
    assert result.verdict_refused is False and result.author_exception == "admin"
    assert world.approvals == []
    assert result.pr_approved is False


def test_another_user_is_not_affected_by_the_setting_and_no_role_is_read() -> None:
    world = _World(pr_author="bob", body=_VERDICT_BODY, roles=None)
    result = dismiss_by_finding_id(_provider(world.handler), 4, actor="alice", command="dismiss",
                                   author_verdict_role="admin")
    assert result.verdict_refused is False and result.author_exception == ""
    assert world.role_requests == []
    assert "author-verdict-role" not in result.reply


def test_the_author_exception_waives_a_body_level_finding() -> None:
    """A body-level finding has no thread. The waiver is the only record, and it never approves."""
    from ai_pr_review.findings.models import Finding
    from ai_pr_review.vcs._body import format_body_finding
    from ai_pr_review.vcs._finding_ids import fingerprint
    from ai_pr_review.vcs._waivers import extract_waivers
    from ai_pr_review.vcs.marker import extract_verdicts

    finding = Finding(severity="High", confidence=80, category="other", finding="leak", source="phpcs",
                      file="legacy.py", line=5, remediation="x")
    review_body = ("### Findings not attached to specific lines\n\n"
                   + format_body_finding(finding, finding_id=3) + "\n"
                   + build_id_map_marker({fingerprint(finding): 3}) + "\n")
    world = _World(pr_author="bob", roles={"bob": ("admin", "admin")}, review_body=review_body)
    result = dismiss_by_finding_id(_provider(world.handler), 3, actor="bob", command="wont-fix",
                                   author_verdict_role="admin", reason=_REASON)
    assert result.verdict_refused is False and result.acted is True
    assert result.author_exception == "admin" and result.feedback_eligible is False
    assert extract_verdicts(world.review_body) == {}
    assert fingerprint(finding) in extract_waivers(world.review_body)
    assert world.approvals == []


def test_a_later_run_still_sees_the_finding_as_a_blocker_after_the_author_exception() -> None:
    """The end state that matters: with no verdict in the marker, the High finding is still a prior blocker,
    so no later run can approve over it. A verdict from another user does clear it (control)."""
    from ai_pr_review.vcs._blockers import collect_prior_blockers
    from ai_pr_review.vcs.marker import extract_verdicts

    world = _author_world(("admin", "admin"))
    dismiss_by_finding_id(_provider(world.handler), 4, actor="bob", command="dismiss", author_verdict_role="admin",
                          reason=_REASON)
    verdicts = extract_verdicts(world.review_body)
    assert verdicts == {}

    def blockers(v: dict[str, str]) -> tuple[Any, ...]:
        return collect_prior_blockers(thread_items=[("High", 4, [_FP], "api.py:10")], verdicts=v, id_map={_FP: 4})

    assert len(blockers(verdicts)) == 1  # the author exception left the High finding blocking
    other = _author_world(("admin", "admin"))
    dismiss_by_finding_id(_provider(other.handler), 4, actor="alice", command="dismiss")
    assert blockers(extract_verdicts(other.review_body)) == ()  # another user's verdict clears it


def test_a_reason_with_an_apostrophe_is_stored_without_html_entities() -> None:
    from ai_pr_review.vcs._waivers import extract_waivers

    world = _waiver_world(("admin", "admin"))
    dismiss_by_finding_id(_provider(world.handler), 4, actor="bob", command="false-positive",
                          author_verdict_role="admin", reason="it&#x27;s a stale cache")
    assert extract_waivers(world.review_body)[world.waiver_fp].reason == "it's a stale cache"
