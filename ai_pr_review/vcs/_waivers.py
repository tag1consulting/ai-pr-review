"""Author waivers: an opt-in way for a maintainer to waive a finding on their own PR.

GHSA-w78g-2cr2-mhpm stops the pull request author from clearing a finding with a verdict,
because a verdict clears a blocker on every later run and a clean run then approves the
author's own PR. A repository with one maintainer can opt in to a *waiver* instead
(``AI_AUTHOR_VERDICT_ROLE``). A waiver differs from a verdict in three ways:

* It names the actor, and it lives in its own marker. Code that does not know about waivers
  does not see it, so a waived finding stays an ordinary blocker there (fails safe).
* It never lets the bot approve. A run with a waiver posts COMMENT, never APPROVE.
* It is honored only while the setting is on, the actor is still the PR author, and the actor's
  current repository role still meets the setting. Otherwise it lapses.

This module holds the record, its marker, and the notice. The honor check is in
``vcs/github.py`` and the outcome rule is in ``review/outcome.py``.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from ai_pr_review.vcs._permission import is_valid_login

_log = logging.getLogger(__name__)

WAIVERS_MARKER_PREFIX: Final[str] = "[//]: # (ai-pr-review-waivers:"
_WAIVERS_MARKER_RE = re.compile(r"\[//\]: # \(ai-pr-review-waivers:([A-Za-z0-9+/=]+)\)")

WAIVER_COMMANDS: Final[frozenset[str]] = frozenset({"dismiss", "false-positive", "wont-fix", "fixed"})
# A tombstone. It replaces a waiver that lapsed, so the lapse holds across every older review body
# that still carries the original (`merge_waivers` lets the newest entry win).
REVOKED_COMMAND: Final[str] = "revoked"
SEVERITIES: Final[tuple[str, ...]] = ("Critical", "High", "Medium", "Low")
# A High or Critical finding cannot be waived without a reason (decision 6).
REASON_REQUIRED_SEVERITIES: Final[frozenset[str]] = frozenset({"Critical", "High"})
MAX_REASON_CHARS: Final[int] = 300
MAX_WAIVERS: Final[int] = 200
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")

NOTICE_PREFIX: Final[str] = "**Waived by the pull request author:**"


@dataclass(frozen=True)
class Waiver:
    """One waived finding."""

    fingerprint: str
    actor: str
    command: str
    severity: str
    reason: str = ""
    sha: str = ""
    finding_id: int | None = None

    @property
    def label(self) -> str:
        """`F<n>` when the finding has an id, else a neutral phrase."""
        return f"F{self.finding_id}" if self.finding_id is not None else "an earlier finding"

    @property
    def is_revoked(self) -> bool:
        return self.command == REVOKED_COMMAND

    @property
    def is_fixed_claim(self) -> bool:
        """A `fixed` waiver is a claim about the code. It stops counting if the finding recurs."""
        return self.command == "fixed"


_REASON_ALLOWED_RE = re.compile(r"[^A-Za-z0-9 .,;:'\"_/+=!?%&*~-]+")


def clean_reason(text: str) -> str:
    """One line from a conservative character set.

    The reason is author text that lands in the bot's review body, next to the hidden markers.
    Brackets, parentheses, ``#``, backticks, pipes and angle brackets are removed, so a reason
    cannot spell a ``[//]: # (...)`` marker, a link, or markup. Everything else is dropped too.
    """
    one_line = _CONTROL_RE.sub(" ", text or "")
    one_line = _REASON_ALLOWED_RE.sub("", one_line)
    return re.sub(r"\s+", " ", one_line)[:MAX_REASON_CHARS].strip()


def reason_problem(severity: str, command: str, reason: str, sha: str) -> str:
    """Why a waiver may not be recorded, or ``""``. Decision 6: High and Critical need a reason.

    For ``fixed`` the reason is the full commit SHA. For the other three it is written text.
    """
    if severity not in REASON_REQUIRED_SEVERITIES:
        return ""
    if command == "fixed":
        if _SHA_RE.fullmatch(sha or ""):
            return ""
        return (
            f"a {severity} finding needs the full 40-character commit SHA as the reason, "
            "for example `/ai-pr-review fixed F3 <sha>`"
        )
    if clean_reason(reason):
        return ""
    return (
        f"a {severity} finding needs a written reason, for example "
        f"`/ai-pr-review {command} F3 the lock file is part of this PR`"
    )


def _valid(waiver: Waiver) -> bool:
    return bool(
        waiver.fingerprint
        and is_valid_login(waiver.actor)
        and (waiver.command in WAIVER_COMMANDS or waiver.command == REVOKED_COMMAND)
        and waiver.severity in SEVERITIES
        and (not waiver.sha or _SHA_RE.fullmatch(waiver.sha))
    )


def build_waivers_marker(waivers: Mapping[str, Waiver]) -> str:
    """The hidden marker for a fingerprint to waiver map. Base64, so a fingerprint with a ``)``
    or a reason with any character cannot close it early."""
    payload = {
        fp: {"a": w.actor, "c": w.command, "s": w.severity, "r": w.reason, "h": w.sha, "i": w.finding_id}
        for fp, w in sorted(waivers.items())
        if _valid(w)
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return f"{WAIVERS_MARKER_PREFIX}{base64.b64encode(raw.encode('ascii')).decode('ascii')})"


def extract_waivers(body: str) -> dict[str, Waiver]:
    """The waivers in a review body. The LAST marker wins, like the other markers, so a forged
    marker-shaped string earlier in the body cannot replace the real one. Every malformed entry is
    dropped on its own. An unreadable marker gives an empty map."""
    matches = list(_WAIVERS_MARKER_RE.finditer(body or ""))
    if not matches:
        return {}
    try:
        data: Any = json.loads(base64.b64decode(matches[-1].group(1), validate=True).decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        _log.warning("ai-pr-review: waivers marker present but unreadable: %s", exc)
        return {}
    if not isinstance(data, dict):
        _log.warning("ai-pr-review: waivers marker is not a JSON object")
        return {}
    result: dict[str, Waiver] = {}
    for fp, entry in data.items():
        if not isinstance(fp, str) or not isinstance(entry, dict):
            continue
        waiver = Waiver(
            fingerprint=fp,
            actor=str(entry.get("a", "")),
            command=str(entry.get("c", "")),
            severity=str(entry.get("s", "")),
            reason=clean_reason(str(entry.get("r", ""))),
            sha=str(entry.get("h", "")),
            finding_id=entry["i"] if isinstance(entry.get("i"), int) and not isinstance(entry.get("i"), bool) else None,
        )
        if _valid(waiver):
            result[fp] = waiver
        if len(result) >= MAX_WAIVERS:
            break
    return result


def upsert_waivers_marker(body: str, waivers: Mapping[str, Waiver]) -> str:
    """Replace the (last) waivers marker in *body*, or append one."""
    new_marker = build_waivers_marker(waivers)
    matches = list(_WAIVERS_MARKER_RE.finditer(body or ""))
    if matches:
        last = matches[-1]
        return body[: last.start()] + new_marker + body[last.end():]
    sep = "" if (body or "").endswith("\n") else "\n"
    return f"{body}{sep}{new_marker}"


def merge_waivers(reviews: Sequence[Mapping[str, Any]]) -> dict[str, Waiver]:
    """Union the waivers across every prior bot review body, a later review winning.

    There is no removal. An independent verdict from another user supersedes a waiver because
    ``collect_prior_blockers`` checks verdicts first, so a stale waiver entry is harmless.
    """
    from ai_pr_review.vcs._finding_ids import safe_review_id

    result: dict[str, Waiver] = {}
    for review in sorted(reviews, key=safe_review_id):
        result.update(extract_waivers(str(review.get("body") or "")))
    return result


def render_waived_notice(waivers: Iterable[Waiver]) -> str:
    """The review-body notice that lists the honored waivers: finding, severity, actor, reason.

    It deliberately avoids the ``**[High]**`` token form that ``_blockers.scan_body`` reads, so a
    waived finding listed here is never read back as an open blocker.
    """
    lines = []
    for waiver in sorted(waivers, key=lambda w: (w.finding_id is None, w.finding_id or 0, w.fingerprint)):
        why = f"commit {waiver.sha[:12]}" if waiver.command == "fixed" and waiver.sha else waiver.reason
        suffix = f": {why}" if why else ""
        lines.append(f"- {waiver.label} ({waiver.severity.lower()}) by @{waiver.actor} with `{waiver.command}`{suffix}")
    if not lines:
        return ""
    return (
        f"{NOTICE_PREFIX} the bot does not approve this pull request while a waiver is in force. "
        "Another user with write access can clear a finding with a normal verdict.\n" + "\n".join(lines)
    )
