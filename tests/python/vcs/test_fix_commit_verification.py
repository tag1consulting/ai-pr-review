"""`fixed <sha>` from the PR author is checked against the pull request (AI_AUTHOR_VERDICT_ROLE).

The bot never took the SHA on faith for the author. It must name a commit of this pull request,
pushed after the review that last listed the finding, and that commit must change the finding's file.
"""

from __future__ import annotations

from typing import Any

import httpx

from ai_pr_review.slash.github_ops import dismiss_by_finding_id
from ai_pr_review.vcs._waivers import extract_waivers

from .test_slash_authorization import _provider, _waiver_world

REVIEWED = "a" * 40
LATER = "2" * 40
OTHER = "3" * 40


class _Fix:
    """Wraps the `_World` handler and adds the commit endpoints."""

    def __init__(self, world: Any, *, commits: list[str], files: dict[str, list[str]], status: int = 200) -> None:
        self.world = world
        self.commits = commits
        self.files = files
        self.status = status

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if req.method == "GET" and path.endswith("/pulls/1/commits"):
            if self.status >= 400:
                return httpx.Response(self.status, text="no")
            return httpx.Response(200, json=[{"sha": s} for s in self.commits])
        if req.method == "GET" and "/commits/" in path:
            sha = path.rsplit("/", 1)[-1]
            return httpx.Response(200, json={"sha": sha, "files": [{"filename": f} for f in self.files.get(sha, [])]})
        return self.world.handler(req)


def _world() -> Any:
    world = _waiver_world(("admin", "admin"))
    return world


def _run(fix: _Fix, sha: str, command: str = "fixed") -> Any:
    return dismiss_by_finding_id(_provider(fix.handler), 4, actor="bob", command=command,
                                 author_verdict_role="admin", commit_sha=sha, reason="")


def test_a_real_later_commit_that_changes_the_file_is_accepted_and_recorded_in_full() -> None:
    world = _world()
    fix = _Fix(world, commits=[REVIEWED, LATER], files={LATER: ["api.py"]})
    result = _run(fix, LATER[:12])
    assert result.verdict_refused is False, result.reply
    waiver = extract_waivers(world.review_body)[world.waiver_fp]
    assert waiver.sha == LATER  # the full SHA is stored, not the short one


def test_a_sha_that_is_not_in_the_pull_request_is_refused() -> None:
    world = _world()
    result = _run(_Fix(world, commits=[REVIEWED, LATER], files={}), OTHER)
    assert result.verdict_refused is True and "not a commit of this pull request" in result.reply
    assert world.review_puts == []


def test_a_commit_that_is_not_after_the_reviewed_one_is_refused() -> None:
    world = _world()
    result = _run(_Fix(world, commits=[REVIEWED, LATER], files={REVIEWED: ["api.py"]}), REVIEWED)
    assert result.verdict_refused is True and "after the commit the bot reviewed" in result.reply


def test_a_commit_that_does_not_touch_the_findings_file_is_refused() -> None:
    world = _world()
    result = _run(_Fix(world, commits=[REVIEWED, LATER], files={LATER: ["README.md"]}), LATER)
    assert result.verdict_refused is True and "does not change `api.py`" in result.reply


def test_a_missing_sha_is_refused_for_fixed() -> None:
    world = _world()
    result = _run(_Fix(world, commits=[REVIEWED, LATER], files={LATER: ["api.py"]}), "")
    assert result.verdict_refused is True and "commit SHA" in result.reply


def test_an_unreadable_commit_list_refuses() -> None:
    world = _world()
    result = _run(_Fix(world, commits=[], files={}, status=500), LATER)
    assert result.verdict_refused is True and "could not read" in result.reply


def test_other_commands_do_not_need_a_sha() -> None:
    world = _world()
    result = dismiss_by_finding_id(_provider(_Fix(world, commits=[], files={}, status=500).handler), 4,
                                   actor="bob", command="false-positive", author_verdict_role="admin",
                                   reason="stale cache here")
    assert result.verdict_refused is False
