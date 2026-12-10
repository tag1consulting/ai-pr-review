"""GitLab VCS provider.

Implements the VcsProvider protocol for GitLab REST v4. Marker-gated stale
cleanup (closes the GitLab half of #184); cleanup runs after a successful
post (2.FR-10).

Provider differences from GitHub:
- Single combined note (summary + findings) rather than separate review.
- Discussions API for inline; position JSON requires base_sha/start_sha/head_sha.
- Token type detection picks the auth header: glpat-* (PRIVATE-TOKEN),
  glcbt-* (JOB-TOKEN), else OAuth2 Bearer.
- Suggestion fence syntax: ```suggestion:-N+0 for multi-line.
- Pagination via ?per_page=100&page=N (no Link header).
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import quote

import httpx

from ai_pr_review.findings.models import Finding
from ai_pr_review.vcs._blockers import (
    BLOCKING_SEVERITIES,
    PriorBlockers,
    StaleScope,
    collect_prior_blockers,
    scan_body,
)
from ai_pr_review.vcs._body import (
    TOKEN_TABLE_OPEN_MARKER,
    also_reported_notes,
    badge_suffix,
    detail_lines,
    format_body_finding,
    format_source_tag,
    sanitize_bullet_text,
    severity_icon,
    truncate_body,
)
from ai_pr_review.vcs._finding_ids import fingerprint
from ai_pr_review.vcs._inline import (
    is_suggestion_range_valid,
    is_suggestion_safe,
    partition_findings,
)
from ai_pr_review.vcs._stale import is_owned_by_us
from ai_pr_review.vcs._upsert import advance_sha_marker, upsert_comment
from ai_pr_review.vcs.http import RecordingClient, RetryExhaustedError, RetryPolicy, TapeRecorder
from ai_pr_review.vcs.marker import (
    GITLAB_BODY_FINDINGS_MARKER,
    SUMMARY_MARKER_PREFIX,
    USAGE_MARKER,
    append_inline_marker,
    append_skip_marker,
    build_inline_meta_marker,
    build_summary_marker,
    build_usage_block,
    extract_id_map,
    extract_summary_sha,
    has_skip_marker,
)
from ai_pr_review.vcs.protocol import (
    DiffContext,
    FindingsResult,
    PostEvent,
    StaleResult,
    SummaryResult,
)

if TYPE_CHECKING:
    from ai_pr_review.vcs._canonical import Classified, PriorThread

logger = logging.getLogger(__name__)

# GitLab MR notes have a ~1MB limit but huge comments are bad UX.
_MAX_GITLAB_BODY_SIZE: Final[int] = 250_000

# Sentinel returned by _get_bot_username when a 4xx response indicates the
# token is invalid. Callers that distinguish hard-auth-failure from "unknown"
# check for this value and abort rather than degrading.
_BOT_IDENTITY_AUTH_FAILED: Final[str] = "__auth_failed__"


def _discussion_in_scope(note: dict[str, Any], scope: StaleScope) -> bool:
    """True when this run re-evaluated the line of a discussion's first note.

    A note with no new-side line (on a removed line, or not positioned)
    counts as outdated, so it is in scope when its file is in the diff.
    """
    position = note.get("position") or {}
    path = position.get("new_path") or position.get("old_path")
    if not isinstance(path, str) or not path:
        return scope.full
    line = position.get("new_line")
    if not isinstance(line, int):
        return scope.touches(path, (), outdated=True)
    return scope.touches(path, (line,), outdated=False)


@dataclass(frozen=True)
class GitLabConfig:
    """Identifies the GitLab MR target and auth credentials."""

    project_id_or_path: str  # numeric ID or "group/project" path
    mr_iid: int  # MR internal ID (the human-readable !123 number)
    token: str
    diff_base_sha: str  # required for inline discussion positions
    bot_username: str | None = None  # if None, fetch from /user
    base_url: str = "https://gitlab.com/api/v4"
    # Cross-run finding dedup (#710). Gates only the fuzzy-match "skip
    # reposting an unchanged finding" behavior; the keep-alive fix for the
    # resolve_stale-resolves-what-we-just-posted bug applies regardless.
    cross_run_dedup: bool = True


def _auth_header(token: str) -> tuple[str, str]:
    """Return (header_name, header_value) per GitLab token type."""
    if token.startswith("glpat-"):
        return ("PRIVATE-TOKEN", token)
    if token.startswith("glcbt-"):
        return ("JOB-TOKEN", token)
    return ("Authorization", f"Bearer {token}")


def _project_path_segment(project_id_or_path: str) -> str:
    """URL-encode the project segment for path-based project IDs."""
    if project_id_or_path.isdigit():
        return project_id_or_path
    # Use quote with safe="" so "/" gets encoded to %2F.
    return quote(project_id_or_path, safe="")


def build_client(
    config: GitLabConfig, retry: RetryPolicy | None = None
) -> RecordingClient:
    """Build a RecordingClient preconfigured for GitLab API calls."""
    header_name, header_value = _auth_header(config.token)
    http = httpx.Client(
        base_url=config.base_url,
        headers={
            header_name: header_value,
            "Accept": "application/json",
        },
        timeout=30.0,
    )
    return RecordingClient(
        http=http,
        recorder=TapeRecorder.from_env(provider="gitlab"),
        retry_policy=retry or RetryPolicy(),
    )


def _gitlab_body_bullets(
    body_findings: Sequence[Finding], eligible_new: Collection[tuple[str, int]]
) -> list[str]:
    """Render the summary-note bullets for findings that have no inline thread.

    Each bullet carries a per-note ``**[F<n>]**`` token. ``scan_body`` needs it
    to read a High or Critical finding back as a prior blocker on the next run,
    and without it the finding stops blocking APPROVE (GHSA-r6qw-75pj-xmjm).
    The number only has to be unique inside this note, because GitLab has no
    verdict commands that name a finding.
    """
    bullets = []
    for number, f in enumerate(body_findings, start=1):
        loc_note = ""
        if f.file and f.line is not None and (f.file, f.line) not in eligible_new:
            loc_note = " *(line not in diff)*"
        bullets.append(format_body_finding(f, location_note=loc_note, finding_id=number))
    return bullets


@dataclass
class GitLabProvider:
    """GitLab REST v4 implementation of VcsProvider."""

    config: GitLabConfig
    client: RecordingClient
    _errors: list[str] = field(default_factory=list, init=False, repr=False)
    _resolved_bot_username: str | None = field(
        default=None, init=False, repr=False
    )
    # True once the marker lookups have warned about an unresolved bot
    # identity this run, so the warning prints once and not on every lookup.
    _warned_marker_identity: bool = field(default=False, init=False, repr=False)
    # Cross-run dedup keep-alive set (#710). Reset at the top of every
    # post_findings call, read by the same instance's subsequent
    # resolve_stale() call within one orchestrate.py run -- mirrors
    # GitHubProvider._kept_alive_thread_ids exactly (github.py). Populated
    # by discussions this same call just created (unconditionally -- this
    # half of the fix is what actually closes Finding 0, and applies even
    # with cross_run_dedup=False) and, only when cross_run_dedup is enabled,
    # by fuzzy-matched "update"/"escalate" discussions from a prior run.
    _kept_alive_discussion_ids: set[str] = field(
        default_factory=set, init=False, repr=False
    )

    # ------------------------------------------------------------------
    # URL helpers
    # ------------------------------------------------------------------
    def _project_segment(self) -> str:
        return _project_path_segment(self.config.project_id_or_path)

    def _mr_url(self) -> str:
        return f"/projects/{self._project_segment()}/merge_requests/{self.config.mr_iid}"

    def _notes_url(self) -> str:
        return f"/projects/{self._project_segment()}/merge_requests/{self.config.mr_iid}/notes"

    def _note_url(self, note_id: int) -> str:
        return f"{self._notes_url()}/{note_id}"

    def _discussions_url(self) -> str:
        return (
            f"/projects/{self._project_segment()}/merge_requests/"
            f"{self.config.mr_iid}/discussions"
        )

    def _discussion_resolve_url(self, discussion_id: str) -> str:
        return f"{self._discussions_url()}/{discussion_id}"

    def _discussion_notes_url(self, discussion_id: str) -> str:
        return f"{self._discussion_resolve_url(discussion_id)}/notes"

    def _discussion_note_url(self, discussion_id: str, note_id: int) -> str:
        return f"{self._discussion_notes_url(discussion_id)}/{note_id}"

    # ------------------------------------------------------------------
    # Marker author check
    # ------------------------------------------------------------------
    def _marker_author(self) -> str | None:
        """Return the username whose notes may carry a trusted marker.

        Returns None when the bot identity is not known. Callers must then
        accept no marker at all (fail closed). A note marker decides what the
        review treats as already reviewed (the SHA watermark) and which note
        the review rewrites. Any MR commenter can type a marker, so an
        unauthenticated marker could hide commits from review.

        The user-visible effect of an unresolved identity is a full review
        instead of an incremental one, and a new summary or skip note in
        place of an in-place update. It also means the usage block and the
        body-level findings have no summary note to join, so they are
        skipped with a warning. Set GITLAB_BOT_USERNAME to avoid the
        GET /user lookup and to cover a token that cannot call it.
        """
        username = self._get_bot_username()
        if username is None or username == _BOT_IDENTITY_AUTH_FAILED:
            if not self._warned_marker_identity:
                self._warned_marker_identity = True
                logger.warning(
                    "gitlab: could not resolve the bot username, so no summary "
                    "or skip marker is trusted this run. The review runs in "
                    "full instead of incrementally. Set GITLAB_BOT_USERNAME "
                    "or use a token that can call GET /user."
                )
            return None
        return username

    @staticmethod
    def _is_bot_authored(item: dict[str, Any], bot_username: str) -> bool:
        """True only when the note author username equals the bot username.

        Fails closed: a null or missing author, or a missing username, is
        rejected. The comparison ignores case, as the GitHub provider does.
        """
        author = item.get("author")
        username = author.get("username") if isinstance(author, dict) else None
        return (
            isinstance(username, str)
            and username.casefold() == bot_username.casefold()
        )

    # ------------------------------------------------------------------
    # Pagination helpers
    # ------------------------------------------------------------------
    def _list_summary_notes(self) -> list[dict[str, Any]]:
        """Return this bot's own MR notes that contain SUMMARY_MARKER_PREFIX.

        Iterates pages until a partial page is returned. Order: most recent
        first (sort=desc, order_by=updated_at).

        Security-critical: a note counts only when its author is the bot.
        Without that, any commenter could post a forged summary marker and
        move the SHA watermark. Fails closed when the bot identity is
        unknown (see `_marker_author`).
        """
        bot_username = self._marker_author()
        if bot_username is None:
            return []
        results: list[dict[str, Any]] = []
        page = 1
        while True:
            resp = self.client.request(
                "GET",
                self._notes_url(),
                params={
                    "per_page": 100,
                    "page": page,
                    "sort": "desc",
                    "order_by": "updated_at",
                },
            )
            if resp.status_code >= 400:
                self._errors.append(
                    f"list_summary_notes p{page}: HTTP {resp.status_code}: "
                    f"{resp.text[:200]}"
                )
                return results
            try:
                page_data = resp.json() or []
            except ValueError:
                self._errors.append(
                    f"list_summary_notes p{page}: non-JSON body "
                    f"(status={resp.status_code}, url={resp.url!s}): "
                    f"{resp.text[:100]!r}"
                )
                return results
            for item in page_data:
                body = item.get("body") or ""
                if SUMMARY_MARKER_PREFIX in body and self._is_bot_authored(
                    item, bot_username
                ):
                    results.append(item)
            if len(page_data) < 100:
                break
            page += 1
        return results

    # ------------------------------------------------------------------
    # Bot identity (lazy-resolved)
    # ------------------------------------------------------------------
    def _get_bot_username(self) -> str | None:
        """Fetch the bot's username via GET /user.

        Returns:
          - The username string on success.
          - ``_BOT_IDENTITY_AUTH_FAILED`` sentinel when the token is invalid
            (4xx response). Callers must treat this as a hard failure and
            abort rather than degrading to marker-only gating.
          - ``None`` for any other failure (network error, unexpected body).
        """
        if self._resolved_bot_username is not None:
            return self._resolved_bot_username
        if self.config.bot_username:
            self._resolved_bot_username = self.config.bot_username
            return self._resolved_bot_username
        resp = self.client.request("GET", "/user")
        if 400 <= resp.status_code < 500:
            # 4xx means the token is wrong — propagate as hard failure so
            # resolve_stale can abort instead of silently degrading.
            self._errors.append(
                f"GET /user: HTTP {resp.status_code}: {resp.text[:200]}"
            )
            self._resolved_bot_username = _BOT_IDENTITY_AUTH_FAILED
            return _BOT_IDENTITY_AUTH_FAILED
        if resp.status_code >= 500:
            self._errors.append(
                f"GET /user: HTTP {resp.status_code}: {resp.text[:200]}"
            )
            return None
        try:
            data = resp.json() or {}
        except ValueError:
            self._errors.append("GET /user: response was not JSON")
            return None
        if not isinstance(data, dict):
            return None
        username = data.get("username") or None
        if isinstance(username, str):
            self._resolved_bot_username = username
            return username
        return None

    # ------------------------------------------------------------------
    # Cross-run finding dedup (#710) — load and parse prior discussions
    # ------------------------------------------------------------------
    def _load_prior_discussions(
        self, *, head_sha: str, eligible_new: set[tuple[str, int]]
    ) -> list[PriorThread]:
        """Fetch and parse this bot's prior owned discussions for fuzzy-match
        classification. Fail-soft throughout: any failure degrades to `[]`,
        which is exactly today's pre-dedup behavior (every finding classifies
        "new", every eligible finding gets a fresh discussion).
        """
        from ai_pr_review.vcs._canonical import parse_gitlab_prior_thread

        if not self.config.cross_run_dedup:
            return []

        bot_username = self._get_bot_username()
        if bot_username is None or bot_username == _BOT_IDENTITY_AUTH_FAILED:
            # Unknown identity: a forged inline marker must not become a prior
            # thread, so every finding classifies as new this cycle.
            return []

        try:
            discussions = self._fetch_discussions()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "gitlab: failed to fetch prior discussions for cross-run "
                "dedup; every finding will classify as new this cycle: %s",
                exc, exc_info=True,
            )
            return []

        threads: list[PriorThread] = []
        for disc in discussions:
            try:
                parsed = parse_gitlab_prior_thread(
                    disc,
                    bot_username=bot_username,
                    current_head_sha=head_sha,
                    current_base_sha=self.config.diff_base_sha,
                    eligible_new=eligible_new,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "gitlab: failed to parse prior discussion %r for "
                    "cross-run dedup; skipping it: %s",
                    disc.get("id"), exc, exc_info=True,
                )
                continue
            if parsed is not None:
                threads.append(parsed)
        return threads

    # ------------------------------------------------------------------
    # get_last_reviewed_sha
    # ------------------------------------------------------------------
    def get_last_reviewed_sha(self) -> str | None:
        notes = self._list_summary_notes()
        if not notes:
            return None
        # sort=desc means notes[0] is the most recent.
        latest = notes[0]
        return extract_summary_sha(
            latest.get("body") or "",
            context_hint=f"gitlab_note#{latest.get('id')}",
        )

    def get_summary_body(self) -> str | None:
        notes = self._list_summary_notes()
        if not notes:
            return None
        return notes[0].get("body") or None

    def get_pr_description(self) -> tuple[str, str] | None:
        """GET the MR's title and description. Returns `None` on any HTTP
        error (appended to `self._errors`) or a response missing a usable
        title. GitLab calls the body field "description", not "body"
        (#813) -- returned here as the same `(title, body)` shape every
        other provider uses.
        """
        resp = self.client.request("GET", self._mr_url())
        if resp.status_code >= 400:
            self._errors.append(
                f"get_pr_description: HTTP {resp.status_code}: {resp.text[:200]}"
            )
            return None
        try:
            data = resp.json()
        except ValueError:
            self._errors.append(
                f"get_pr_description: non-JSON body (status={resp.status_code})"
            )
            return None
        if not isinstance(data, dict):
            self._errors.append(
                f"get_pr_description: unexpected response shape {type(data).__name__}"
            )
            return None
        title = data.get("title")
        if not isinstance(title, str):
            return None
        description = data.get("description")
        return title, (description if isinstance(description, str) else "")

    # ------------------------------------------------------------------
    # post_summary — upsert single combined note keyed by marker
    # ------------------------------------------------------------------
    def post_summary(self, summary_body: str, head_sha: str) -> SummaryResult:
        if not summary_body.strip():
            return SummaryResult(
                comment_id=None,
                created=False,
                updated=False,
                error="empty summary body",
            )

        marker = build_summary_marker(head_sha)
        truncated = truncate_body(summary_body, limit=_MAX_GITLAB_BODY_SIZE)
        body = (
            f"{marker}\n{truncated}\n\n---\n"
            "*AI Review — generated by "
            "[ai-pr-review](https://github.com/tag1consulting/ai-pr-review)*"
        )

        return upsert_comment(
            list_existing=self._list_summary_notes,
            item_id=lambda item: int(item["id"]),
            payload={"body": body},
            update_verb="PUT",
            item_url=self._note_url,
            create_url=self._notes_url,
            request=self.client.request,
            errors=self._errors,
            update_label="update summary",
            create_label="create summary",
        )

    # ------------------------------------------------------------------
    # _list_skip_notes / post_skip_comment
    # ------------------------------------------------------------------
    def _list_skip_notes(self) -> list[dict[str, Any]]:
        """Return this bot's own MR notes that contain SKIP_MARKER.

        Same author check and fail-closed rule as `_list_summary_notes`.
        """
        bot_username = self._marker_author()
        if bot_username is None:
            return []
        results: list[dict[str, Any]] = []
        page = 1
        while True:
            resp = self.client.request(
                "GET",
                self._notes_url(),
                params={
                    "per_page": 100,
                    "page": page,
                    "sort": "desc",
                    "order_by": "updated_at",
                },
            )
            if resp.status_code >= 400:
                self._errors.append(
                    f"list_skip_notes p{page}: HTTP {resp.status_code}: "
                    f"{resp.text[:200]}"
                )
                return results
            try:
                page_data = resp.json() or []
            except ValueError:
                self._errors.append(
                    f"list_skip_notes p{page}: non-JSON body "
                    f"(status={resp.status_code}): {resp.text[:100]!r}"
                )
                return results
            for item in page_data:
                body = item.get("body") or ""
                if has_skip_marker(body) and self._is_bot_authored(
                    item, bot_username
                ):
                    results.append(item)
            if len(page_data) < 100:
                break
            page += 1
        return results

    def post_skip_comment(
        self, reason: str, *, findings: Sequence[Finding] = ()
    ) -> SummaryResult:
        from ai_pr_review.vcs._body import render_skip_findings_section

        body = f"**AI Review skipped.** {reason.strip() or 'No changes to review.'}"
        body += render_skip_findings_section(findings)
        body = truncate_body(body, limit=_MAX_GITLAB_BODY_SIZE)
        body = append_skip_marker(body)
        return upsert_comment(
            list_existing=self._list_skip_notes,
            item_id=lambda item: int(item["id"]),
            payload={"body": body},
            update_verb="PUT",
            item_url=self._note_url,
            create_url=self._notes_url,
            request=self.client.request,
            errors=self._errors,
            update_label="update skip comment",
            create_label="skip comment",
        )

    # ------------------------------------------------------------------
    # advance_sha_watermark — patches sha= field in existing summary marker
    # ------------------------------------------------------------------
    def advance_sha_watermark(self, new_sha: str) -> bool:
        return advance_sha_marker(
            list_existing=self._list_summary_notes,
            item_id=lambda item: int(item["id"]),
            extract_body=lambda item: item.get("body") or "",
            make_payload=lambda body: {"body": body},
            update_verb="PUT",
            item_url=self._note_url,
            request=self.client.request,
            errors=self._errors,
            new_sha=new_sha,
            context_hint_prefix="gitlab_note",
        )

    # ------------------------------------------------------------------
    # post_findings — inline MR discussions + body overflow in summary
    # ------------------------------------------------------------------
    def post_findings(
        self,
        findings: Sequence[Finding],
        diff: DiffContext,
        *,
        event: PostEvent,
        failed_agents: Sequence[str] = (),
        usage_block: str = "",
        usage_warning: str = "",
        agent_prompt: str = "",
        max_inline: int = 25,
        enable_suggestions: bool = True,
        summary_comment_id: int | None = None,  # (#930) fallback when the bot identity is unknown
    ) -> FindingsResult:
        """Post inline discussions for eligible findings.

        Findings that can't be anchored inline (out-of-diff, or over
        `max_inline`) are rendered as a bullet list and appended into the
        summary note by this same method (#711) — GitLab has no separate
        review-body concept the way GitHub does, and `post_summary` (which
        runs before this method, per orchestrate.py's call order) has no
        knowledge of findings at all. Posting-failure errors are logged to
        `self._errors` for the caller to inspect via `FindingsResult.error`.
        """
        from ai_pr_review.diff.linemap import parse_diff_sets
        from ai_pr_review.vcs._canonical import classify, dedupe_thread_claims

        _added, _new_file = parse_diff_sets(diff.diff_text)
        eligible_new = {(lr.file, lr.line) for lr in _added}
        eligible_ctx = {(lr.file, lr.line) for lr in _new_file}

        # Reset, not accumulate: describes only this call, read by the very
        # next resolve_stale() call orchestrate.py runs right after it (#710
        # Finding 0).
        self._kept_alive_discussion_ids = set()

        errors_before = len(self._errors)

        # Cross-run dedup (#710): fuzzy-match every finding against this
        # bot's still-open prior discussions before deciding what to post.
        # GitLab has no verdicts map (no dismiss/false-positive/wont-fix/fixed
        # slash commands here), so passing verdicts={} makes classify() only
        # ever return "new", "update", or "escalate" -- never
        # "suppressed"/"recurred", both of which require a verdict to reach.
        # _load_prior_discussions returns [] when cross_run_dedup=False (or
        # on any fetch/parse failure), which makes every finding classify
        # "new" -- i.e. today's pre-dedup behavior.
        prior_threads = self._load_prior_discussions(
            head_sha=diff.head_sha, eligible_new=eligible_new
        )
        classified = dedupe_thread_claims(
            [classify(f, verdicts={}, all_threads=prior_threads) for f in findings]
        )
        inline_updated = 0
        replies_posted = 0
        for c in classified:
            if c.kind in ("update", "escalate") and c.thread is not None:
                # This discussion corresponds to a still-active finding --
                # resolve_stale must never resolve it out from under one, and
                # this call must not repost it as a new discussion.
                self._kept_alive_discussion_ids.add(c.thread.thread_id)
                patched = self._apply_discussion_update(
                    c,
                    enable_suggestions=enable_suggestions,
                    eligible_context=eligible_ctx,
                )
                if patched:
                    inline_updated += 1
                    # Only claim an escalation happened if the underlying
                    # PATCH actually landed -- otherwise the reply would
                    # assert "severity escalated" for a note that still
                    # shows the old severity (mirrors github.py's identical
                    # guard in `_apply_classification_side_effects`).
                    if c.kind == "escalate":
                        self._notify_escalation(c.thread, c.finding, diff.head_sha)
                        replies_posted += 1
        new_findings = [c.finding for c in classified if c.kind == "new"]

        inline_candidates, body_findings = partition_findings(
            new_findings, eligible_new=eligible_new, max_inline=max_inline
        )
        inline_posted = 0

        for f in inline_candidates:
            payload = self._build_discussion_payload(
                f,
                eligible_context=eligible_ctx,
                head_sha=diff.head_sha,
                enable_suggestions=enable_suggestions,
            )
            resp = self.client.request(
                "POST", self._discussions_url(), json_body=payload
            )
            if resp.status_code < 400:
                inline_posted += 1
                new_disc_id = (resp.json() or {}).get("id")
                if isinstance(new_disc_id, str) and new_disc_id:
                    # Fixes Finding 0: without this, the resolve_stale() call
                    # orchestrate.py runs immediately after this method
                    # returns would see this discussion as owned + unresolved
                    # + resolvable + marker-bearing and resolve it on the
                    # spot, collapsing a review comment before a human ever
                    # sees it as open.
                    self._kept_alive_discussion_ids.add(new_disc_id)
            else:
                # 400 commonly means position invalid for line not in MR diff.
                # Fall back to body.
                self._errors.append(
                    f"discussion {f.file}:{f.line}: HTTP {resp.status_code}: "
                    f"{resp.text[:200]}"
                )
                body_findings.append(f)

        # #711: GitHub and Bitbucket render findings that can't be anchored
        # to an inline diff line (out-of-diff, or over max_inline) somewhere
        # visible in the review body/summary. GitLab used to compute this
        # same body_findings list and then just drop the text -- nothing
        # ever rendered it. GitLab has no F-ID/fingerprint infrastructure
        # (unlike GitHub/Bitbucket), so this is a plain bullet list, not the
        # richer id_map-annotated rendering those providers use.
        body_findings_section = ""
        if body_findings:
            bullets = _gitlab_body_bullets(body_findings, eligible_new)
            body_findings_section = (
                f"{GITLAB_BODY_FINDINGS_MARKER}\n"
                "### Findings not attached to specific lines\n" + "\n".join(bullets)
            )

        # GitLab has no separate review-body concept: append the usage block
        # (and, separately, any high-usage warning -- #758, never concatenated
        # into usage_block itself) to the summary note. Fail-soft -- a failure
        # here must not abort the review.
        #
        # Always list existing notes (unlike the very first #758 cut, which
        # gated this whole block on `if usage_block or usage_warning:` to
        # avoid an extra PUT when `token-usage-display: off` has nothing to
        # add). That gate had a real bug: GitHub/Bitbucket always render a
        # full body regardless, so switching to `off` naturally drops any
        # previously-posted usage content on their next render, but GitLab's
        # summary note is otherwise not rewritten, so gating on the new
        # payload alone left a stale cost/token figure from an earlier
        # compact/full run permanently visible after switching to `off`
        # (nothing ever looked at the note again to clear it). The PUT
        # itself is still skipped below when there is truly nothing to
        # change -- no new payload and no old marker to strip -- so `off`
        # with no prior usage content still costs no extra write, just the
        # one GET this fetch always performs now.
        usage_marker_block = build_usage_block(usage_block, hidden=False) if (usage_block or usage_warning) else ""
        usage_payload = (
            f"{usage_marker_block}\n\n{usage_warning}" if usage_marker_block and usage_warning
            else usage_marker_block
        )
        try:
            existing_notes = self._list_summary_notes()
        except Exception as exc:
            logger.warning(
                "gitlab: token usage: could not list summary notes: %s", exc, exc_info=True,
            )
            existing_notes = []
        if not existing_notes and summary_comment_id is not None:
            # The author-checked listing returns [] when the bot identity is
            # unknown. `summary_comment_id` is the note this same run's own
            # `post_summary` just created with these credentials, so a direct
            # GET on it needs no author check and cannot be forged.
            try:
                note_resp = self.client.request("GET", self._note_url(summary_comment_id))
                if note_resp.status_code < 400:
                    note = note_resp.json()
                    if isinstance(note, dict) and SUMMARY_MARKER_PREFIX in (
                        note.get("body") or ""
                    ):
                        existing_notes = [note]
            except Exception as exc:
                logger.warning(
                    "gitlab: token usage: could not fetch summary note %s: %s",
                    summary_comment_id, exc, exc_info=True,
                )
        if existing_notes:
            keep = existing_notes[0]
            keep_id_raw = keep.get("id")
            if keep_id_raw is None:
                logger.warning(
                    "gitlab: token usage: summary note missing 'id' field; skipping"
                )
                existing_notes = []
            else:
                try:
                    keep_id = int(keep_id_raw)
                except (TypeError, ValueError):
                    logger.warning(
                        "gitlab: token usage: summary note 'id' not convertible to int: %r; skipping",
                        keep_id_raw,
                    )
                    existing_notes = []
        if existing_notes:
            keep = existing_notes[0]
            old_body = keep.get("body") or ""
            # Avoid doubling if a previous run already appended a usage
            # block. Anchor on the mode-independent USAGE_MARKER (#758),
            # not the token table's own `<details>` tag: the marker
            # precedes the payload in every token-usage-display mode
            # (full/compact/off), whereas the accordion only exists under
            # `full`. A collapsed Walkthrough accordion can also appear in
            # this body, and truncating at *its* `<details>` would
            # silently delete the walkthrough (and everything after it)
            # on every usage-block append.
            #
            # Also check the legacy TOKEN_TABLE_OPEN_MARKER (the bare
            # accordion tag every pre-#758 body used instead) and take
            # whichever comes first: a body posted by the version of
            # this code running before this upgrade carries only the old
            # form, and without this fallback the first post-upgrade run
            # would append a new usage block after it rather than
            # replacing it, doubling the content once.
            #
            # GITLAB_BODY_FINDINGS_MARKER (#711) joins the same min() so a
            # prior run's body-findings section is replaced, not
            # accumulated, on every subsequent run -- the set of findings
            # that missed an inline anchor can change from run to run.
            details_idx = min(
                (
                    idx for idx in (
                        old_body.find(GITLAB_BODY_FINDINGS_MARKER),
                        old_body.find(USAGE_MARKER),
                        old_body.find(TOKEN_TABLE_OPEN_MARKER),
                    )
                    if idx != -1
                ),
                default=-1,
            )
            if details_idx == -1 and not usage_payload and not body_findings_section:
                # Nothing to add and no stale marker/content to strip --
                # the one no-op case where skipping the PUT is genuinely free.
                pass
            else:
                base_body = old_body[:details_idx].rstrip() if details_idx != -1 else old_body.rstrip()
                new_body = base_body
                if body_findings_section:
                    new_body += f"\n\n{body_findings_section}"
                if usage_payload:
                    new_body += f"\n\n{usage_payload}"
                try:
                    resp = self.client.request(
                        "PUT", self._note_url(keep_id), json_body={"body": new_body}
                    )
                    if resp.status_code >= 400:
                        logger.warning(
                            "gitlab: token usage: could not update summary note (HTTP %d): %s",
                            resp.status_code, resp.text[:200],
                        )
                except Exception as exc:
                    logger.warning(
                        "gitlab: token usage: could not PUT summary note: %s", exc, exc_info=True,
                    )
        elif usage_payload or body_findings_section:
            logger.warning(
                "gitlab: token usage: no summary note found; skipping usage-block/body-findings append"
            )

        # body_findings text is already rendered and appended above (#711);
        # the count returned here is for telemetry/step-summary reporting.
        if not findings:
            return FindingsResult(
                review_id=None,
                inline_posted=0,
                body_findings=0,
                event=event,
                degraded_to_comment=False,
                inline_updated=inline_updated,
                replies_posted=replies_posted,
            )

        # Scope failure detection to errors generated in this call only, not
        # accumulated from prior calls (post_summary, _get_bot_username, etc.).
        # Gate on `attempted` (inline candidates actually attempted), not
        # `len(findings)`: once cross-run dedup (#710) can legitimately post
        # zero discussions because every inline candidate matched an existing
        # one, `inline_posted == 0` is a correct, successful outcome, not a
        # failure -- and `len(findings) > 0` alone can't distinguish that from
        # "we tried and every POST failed". A run with zero inline candidates
        # (everything fell to body_findings) is likewise not itself a failure.
        attempted = len(inline_candidates)
        new_errors = len(self._errors) - errors_before
        any_failure = attempted > 0 and inline_posted == 0 and new_errors > 0
        return FindingsResult(
            review_id=None,
            inline_posted=inline_posted,
            body_findings=len(body_findings),
            event=event,
            degraded_to_comment=False,
            error=("all discussion posts failed" if any_failure else None),
            inline_updated=inline_updated,
            replies_posted=replies_posted,
        )

    def _build_discussion_payload(
        self,
        f: Finding,
        *,
        eligible_context: set[tuple[str, int]],
        head_sha: str,
        enable_suggestions: bool,
    ) -> dict[str, Any]:
        """Build the JSON body for POST /discussions with a position object."""
        comment = self._render_inline_comment_body(
            f, eligible_context=eligible_context, enable_suggestions=enable_suggestions
        )
        position = {
            "position_type": "text",
            "base_sha": self.config.diff_base_sha,
            "start_sha": self.config.diff_base_sha,
            "head_sha": head_sha,
            "new_path": f.file,
            "old_path": f.file,
            "new_line": f.line,
        }
        return {"body": comment, "position": position}

    def _render_inline_comment_body(
        self,
        f: Finding,
        *,
        eligible_context: set[tuple[str, int]],
        enable_suggestions: bool,
    ) -> str:
        """Render the markdown body for a GitLab inline discussion."""
        icon = severity_icon(f.severity)
        tag = format_source_tag(f)
        header = f"{icon} **[{f.severity}]** {tag} {sanitize_bullet_text(f.finding)}{badge_suffix(f)}".strip()
        parts = [header]
        parts.extend(f"\n**{label}:** {text}" for label, text in detail_lines(f))
        if f.remediation:
            parts.append(f"\n**Remediation:** {sanitize_bullet_text(f.remediation)}")
        parts.extend(f"\n**Also reported by:** {note}" for note in also_reported_notes(f))
        if (
            enable_suggestions
            and is_suggestion_safe(f)
            and f.suggested_code
        ):
            # Multi-line suggestion uses GitLab's :-N+0 fence syntax.
            if (
                f.start_line is not None
                and f.line is not None
                and f.start_line != f.line
                and is_suggestion_range_valid(f, eligible_context=eligible_context)
            ):
                lines_above = f.line - f.start_line
                fence = f"```suggestion:-{lines_above}+0"
            else:
                fence = "```suggestion:-0+0"
            parts.append(f"\n{fence}\n{f.suggested_code}\n```")
        body = "".join(parts)
        body = append_inline_marker(body)
        # Per-finding metadata marker: carries this finding's exact
        # fingerprint/category/severity so a later run can fuzzy-match
        # against it (ai_pr_review.vcs._canonical.parse_gitlab_prior_thread),
        # consumed by `_load_prior_discussions`/`classify()` since #746/#749
        # and, for an in-place `update`/`escalate` PATCH, re-rendered fresh by
        # `_apply_discussion_update` below.
        body += "\n" + build_inline_meta_marker(
            fingerprint=fingerprint(f), category=f.category, severity=f.severity,
            judge_verdict=f.judge_verdict, corroborated=f.corroborated,
            confidence=f.confidence,
        )
        return body

    def _apply_discussion_update(
        self,
        classified: Classified,
        *,
        enable_suggestions: bool,
        eligible_context: set[tuple[str, int]],
    ) -> bool:
        """PATCH a still-open discussion's note in place for an `update` or
        `escalate` classification (#710 GitLab parity). Closes the
        known-limitation `docs/features.md` documents ("no in-place update of
        an existing discussion's body yet") for the fuzzy cross-run dedup
        that has classified `update`/`escalate` findings since #746/#749 —
        until this method, a matched discussion was only kept alive
        (unresolved, not reposted); its rendered content and severity never
        changed even when the finding's own severity, remediation, or wording
        did.

        Mirrors GitHub's `_apply_thread_update`: the suggestion fence is only
        kept when the matched discussion's anchored line exactly matches
        this finding's -- GitLab's note-update endpoint cannot move a note's
        position any more than GitHub's comment PATCH can, so a fuzzy match
        (up to `PROXIMITY_LINES` of drift) or an outdated discussion would
        otherwise offer a one-click "Apply suggestion" against the wrong
        lines, or fail to apply at all.

        Unlike GitHub, this does not carry forward prior fingerprints
        (`#720` on GitHub, `InlineMeta.prior_fps`): GitLab has no
        dismiss/false-positive/wont-fix/fixed verdict system to ever look one
        up against, so there is nothing yet for that plumbing to serve --
        tracked in the same `docs/features.md` known-limitations list, not
        silently dropped.

        Returns whether the PATCH succeeded -- the caller only counts
        `inline_updated` and posts an escalation reply when it did, since a
        failed PATCH leaves the note showing the old content/severity and a
        reply claiming otherwise would itself be a silent-failure risk.
        """
        thread = classified.thread
        if thread is None:
            return False
        include_fence = (
            enable_suggestions
            and not thread.is_outdated
            and thread.line == classified.finding.line
            and thread.start_line == classified.finding.start_line
        )
        new_body = self._render_inline_comment_body(
            classified.finding,
            eligible_context=eligible_context,
            enable_suggestions=include_fence,
        )
        ok, status, snippet = self._update_discussion_note(
            thread.thread_id, thread.comment_id, new_body
        )
        if not ok:
            logger.warning(
                "gitlab: failed to update discussion %s note %d for a %s "
                "classification: HTTP %d",
                thread.thread_id, thread.comment_id, classified.kind, status,
            )
            self._errors.append(
                f"update discussion {thread.thread_id} note {thread.comment_id}: "
                f"HTTP {status}: {snippet}"
            )
        return ok

    def _notify_escalation(
        self, thread: PriorThread, finding: Finding, head_sha: str
    ) -> None:
        """Reply on an `escalate`-classified discussion noting the severity
        change. GitLab analog of GitHub's `_notify_escalation`."""
        old_severity = thread.severity or "an unknown severity"
        message = (
            f"Severity escalated from **{old_severity}** to **{finding.severity}** "
            f"in the latest run (`{head_sha[:7]}`)."
        )
        ok, status, snippet = self._reply_to_discussion(thread.thread_id, message)
        if not ok:
            logger.warning(
                "gitlab: failed to post escalation reply on discussion %s: "
                "HTTP %d", thread.thread_id, status,
            )
            self._errors.append(
                f"escalation reply {thread.thread_id}: HTTP {status}: {snippet}"
            )

    # ------------------------------------------------------------------
    # resolve_stale — marker-gated discussion resolution
    # ------------------------------------------------------------------
    def prior_blocking_findings(self) -> PriorBlockers:
        """Unresolved bot discussions whose finding is High or Critical.

        GHSA-r6qw-75pj-xmjm. GitLab has no verdict system, so an unresolved
        bot discussion is what counts as open. Fails closed: an unknown bot
        identity or a read error returns `PriorBlockers.unknown()`.
        """
        from ai_pr_review.vcs._canonical import _HEADER_SEVERITY_RE
        from ai_pr_review.vcs.marker import extract_inline_meta

        bot_username = self._get_bot_username()
        if bot_username is None or bot_username == _BOT_IDENTITY_AUTH_FAILED:
            logger.warning(
                "gitlab: bot username unresolved, so earlier findings cannot be "
                "read and APPROVE is blocked this run"
            )
            return PriorBlockers.unknown()
        errors_before = len(self._errors)
        try:
            discussions = self._fetch_discussions()
        except Exception as exc:  # noqa: BLE001 -- fail closed on any error
            logger.warning("gitlab: could not read discussions, APPROVE is blocked: %s", exc)
            return PriorBlockers.unknown()
        if len(self._errors) != errors_before:
            logger.warning(
                "gitlab: could not read discussions, APPROVE is blocked: %s",
                "; ".join(self._errors[errors_before:]),
            )
            return PriorBlockers.unknown()

        thread_items: list[tuple[str, int | None, list[str | None], str]] = []
        resolved_fps: set[str] = set()
        open_fps: set[str] = set()
        for disc in discussions:
            notes = disc.get("notes") or []
            if not notes:
                continue
            first = notes[0]
            if not first.get("resolvable", False):
                continue
            body = str(first.get("body") or "")
            author = ((first.get("author") or {}).get("username")) or None
            if not is_owned_by_us(body, author, bot_username, kind="inline"):
                continue
            meta = extract_inline_meta(body)
            if first.get("resolved", False):
                # Anyone who can resolve a discussion clears its finding on
                # GitLab. That is the documented limit: there is no verdict system.
                if meta and meta.fp:
                    resolved_fps.add(meta.fp)
                continue
            if meta and meta.fp:
                open_fps.add(meta.fp)
            severity = meta.sev if meta else None
            if severity is None:
                match = _HEADER_SEVERITY_RE.search(body.splitlines()[0] if body else "")
                severity = match.group(1) if match else None
            if severity not in BLOCKING_SEVERITIES:
                continue
            position = first.get("position") or {}
            path = position.get("new_path") or position.get("old_path") or ""
            line = position.get("new_line") or position.get("old_line")
            location = f"{path}:{line}" if path and isinstance(line, int) else str(path)
            thread_items.append(
                (str(severity), None, [meta.fp if meta else None], location)
            )

        # The bot's own summary note lists findings that have no inline thread,
        # and the notice carries earlier blockers forward. Without it, a High
        # finding that only the summary lists would stop blocking on the next run.
        # A fingerprint that is still open in another discussion stays open.
        verdicts = {fp: "dismissed" for fp in resolved_fps - open_fps}
        summary_body = ""
        try:
            summaries = self._list_summary_notes()
        except Exception as exc:  # noqa: BLE001 -- fail closed on any error
            logger.warning("gitlab: could not read the summary note, APPROVE is blocked: %s", exc)
            return PriorBlockers.unknown()
        if len(self._errors) != errors_before:
            logger.warning(
                "gitlab: could not read the summary note, APPROVE is blocked: %s",
                "; ".join(self._errors[errors_before:]),
            )
            return PriorBlockers.unknown()
        if summaries:
            summary_body = str(summaries[0].get("body") or "")
        blockers = collect_prior_blockers(
            body_items=scan_body(summary_body),
            thread_items=thread_items,
            verdicts=verdicts,
            id_map=extract_id_map(summary_body),
        )
        return PriorBlockers(
            blockers=blockers,
            hint="Resolve each discussion when its finding is fixed. A finding "
            "that only the summary lists has no discussion to resolve, so it keeps blocking.",
        )

    def resolve_stale(
        self, current_review_id: int | None = None, *, scope: StaleScope | None = None
    ) -> StaleResult:
        bot_username = self._get_bot_username()
        if bot_username == _BOT_IDENTITY_AUTH_FAILED:
            # 4xx on GET /user means the token is invalid. The error is already
            # recorded in self._errors. Abort rather than silently degrading
            # the author-match check.
            return StaleResult(errors=tuple(self._errors))
        if bot_username is None:
            # Unknown identity (network or parse failure): resolve nothing
            # rather than trusting an inline marker that any commenter can type.
            self._errors.append(
                "resolve_stale: bot username unresolved; no thread resolved"
            )
            return StaleResult(errors=tuple(self._errors))

        discussions = self._fetch_discussions()
        resolved = 0
        skipped_no_marker = 0
        errors: list[str] = []

        for disc in discussions:
            disc_id = disc.get("id")
            if not isinstance(disc_id, str) or not disc_id:
                continue
            if disc_id in self._kept_alive_discussion_ids:
                # post_findings (this same run, same instance) either just
                # created this discussion or fuzzy-matched it as still
                # corresponding to an active finding -- resolving it here
                # would undo that in the same breath (#710 Finding 0).
                continue
            notes = disc.get("notes") or []
            if not notes:
                continue
            first = notes[0]
            if not first.get("resolvable", False):
                continue
            if first.get("resolved", False):
                continue
            body = first.get("body") or ""
            author = ((first.get("author") or {}).get("username")) or None
            if not is_owned_by_us(body, author, bot_username, kind="inline"):
                skipped_no_marker += 1
                continue
            if scope is not None and not _discussion_in_scope(first, scope):
                # GHSA-r6qw-75pj-xmjm: an incremental run did not look at
                # this line again, so the discussion stays open.
                continue
            try:
                ok, status, body_snippet = self._resolve_discussion(disc_id)
            except RetryExhaustedError as exc:
                errors.append(f"resolve discussion {disc_id}: retry exhausted: {exc}")
                continue
            if not ok:
                errors.append(f"resolve discussion {disc_id}: HTTP {status}: {body_snippet}")
                continue
            resolved += 1

        return StaleResult(
            threads_resolved=resolved,
            reviews_dismissed=0,  # GitLab has no separate "review" entity
            threads_skipped_no_marker=skipped_no_marker,
            errors=tuple(self._errors + errors),
        )

    def _fetch_discussions(self) -> list[dict[str, Any]]:
        all_disc: list[dict[str, Any]] = []
        page = 1
        while True:
            resp = self.client.request(
                "GET",
                self._discussions_url(),
                params={"per_page": 100, "page": page},
            )
            if resp.status_code >= 400:
                self._errors.append(
                    f"fetch_discussions p{page}: HTTP {resp.status_code}: "
                    f"{resp.text[:200]}"
                )
                break
            page_data = resp.json() or []
            all_disc.extend(page_data)
            if len(page_data) < 100:
                break
            page += 1
        return all_disc

    def _resolve_discussion(self, discussion_id: str) -> tuple[bool, int, str]:
        resp = self.client.request(
            "PUT",
            self._discussion_resolve_url(discussion_id),
            json_body={"resolved": True},
        )
        return resp.status_code < 400, resp.status_code, resp.text[:200]

    def _update_discussion_note(
        self, discussion_id: str, note_id: int, body: str
    ) -> tuple[bool, int, str]:
        """PUT a new body onto one existing note within a discussion.

        Backs `_apply_discussion_update`'s `update`/`escalate` PATCH (#710
        parity). GitLab's note-update endpoint (unlike `_resolve_discussion`
        above) only ever changes `body` -- there is no way to move a note's
        anchored position, mirroring GitHub's own comment-PATCH limitation.
        """
        resp = self.client.request(
            "PUT",
            self._discussion_note_url(discussion_id, note_id),
            json_body={"body": body},
        )
        return resp.status_code < 400, resp.status_code, resp.text[:200]

    def _reply_to_discussion(
        self, discussion_id: str, body: str
    ) -> tuple[bool, int, str]:
        """POST a new note into an existing discussion (a reply).

        Backs `_notify_escalation` -- GitLab's analog of GitHub's
        `reply_to_review_comment` for the escalation notice on an `escalate`
        classification.
        """
        resp = self.client.request(
            "POST",
            self._discussion_notes_url(discussion_id),
            json_body={"body": body},
        )
        return resp.status_code < 400, resp.status_code, resp.text[:200]
