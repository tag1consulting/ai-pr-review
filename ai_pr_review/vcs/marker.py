"""Ownership marker for VCS comments — resolves #183, #184.

The inline marker gates stale-cleanup. The GitHub and GitLab provider
implementations MUST only resolve/dismiss comments whose body contains
INLINE_MARKER, protecting other bots' reviews and threads from being touched
by our cleanup paths.

The summary marker format is unchanged from the removed bash engine, so
comments posted by that engine are still recognized.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

_log = logging.getLogger(__name__)

INLINE_MARKER: Final[str] = "<!-- ai-pr-review-inline -->"
# Bitbucket's comment renderer HTML-escapes raw `<!-- -->` comments instead of
# hiding them (#699), so its call sites use this reference-link-definition
# form instead — a no-op link definition that GitHub, GitLab, and Bitbucket
# all render as nothing.
INLINE_MARKER_HIDDEN: Final[str] = "[//]: # (ai-pr-review-inline)"
SUMMARY_MARKER_PREFIX: Final[str] = "<!-- ai-pr-review-summary"
SUMMARY_MARKER_HIDDEN_PREFIX: Final[str] = "[//]: # (ai-pr-review-summary"
ID_MAP_MARKER_PREFIX: Final[str] = "<!-- ai-pr-review-id-map:"
# Skip comments get their own marker so _list_skip_comments() can find them
# independently of _list_summary_comments(). INLINE_MARKER is also appended
# (for backward-compat stale-cleanup), but SKIP_MARKER is the upsert anchor.
SKIP_MARKER: Final[str] = "<!-- ai-pr-review-skip -->"
SKIP_MARKER_HIDDEN: Final[str] = "[//]: # (ai-pr-review-skip)"
# Precedes the token-usage payload (#758) in every `token-usage-display` mode
# — `full` (the `<details>` accordion), `compact` (the one-line summary), and
# `off` (nothing but this marker). A stable, mode-independent anchor is the
# point: GitLab's summary-note upsert, Bitbucket's incremental
# walkthrough-boundary extraction, and both prior-body finding scanners
# (vcs/_finding_ids.py, slash/github_orchestration.py) all need to find
# "where the usage block starts/ends" without caring which mode produced the
# body they are re-reading. Before this, GitLab and Bitbucket anchored on
# TOKEN_TABLE_OPEN_MARKER (the accordion's own opening tag) below, which only
# exists in `full` mode.
USAGE_MARKER: Final[str] = "<!-- ai-pr-review-usage -->"
USAGE_MARKER_HIDDEN: Final[str] = "[//]: # (ai-pr-review-usage)"
# Precedes the body-findings section (#711) that GitLab's summary-note
# upsert appends for findings that couldn't be anchored to an inline diff
# line (out-of-diff, or over max_inline) -- GitHub and Bitbucket already
# render these; GitLab silently dropped them entirely before this marker
# existed. A stable anchor lets the upsert truncate and replace this section
# on every run the same way it already does for USAGE_MARKER, without
# needing GitLab's own F-ID/fingerprint infrastructure (which doesn't exist).
GITLAB_BODY_FINDINGS_MARKER: Final[str] = "<!-- ai-pr-review-gitlab-body-findings -->"

_SHA_PATTERN = re.compile(r"\A[0-9a-f]{7,40}\Z")

# Single source of truth for the hidden reference-link marker's opener (#886
# hardening). Every hidden-form regex below (`_ID_MAP_MARKER_HIDDEN_RE`,
# `_VERDICTS_MARKER_HIDDEN_RE`, `_ACKS_MARKER_HIDDEN_RE`, and the hidden half
# of `_SUMMARY_MARKER_RE`) tolerates optional spaces/tabs around the `#`
# (`[ \t]*`), matching what a Markdown renderer actually accepts as a link
# reference definition. `_body.py`'s `sanitize_display_text` used to defang
# only the single literal spelling `"[//]: # ("`, so a spacing variant like
# `"[//]:#("` survived sanitization and still parsed as a real marker --
# building the sanitizer's defang from this same pattern, rather than a
# separately maintained literal string, is what keeps the two from drifting
# apart again.
HIDDEN_MARKER_OPENER_RE: Final[re.Pattern[str]] = re.compile(r"\[//\]:[ \t]*#[ \t]*\(")

# Matches a summary marker with optional sha= field, in either delimiter
# style, e.g.:
#   <!-- ai-pr-review-summary -->
#   <!-- ai-pr-review-summary sha=abc1234 -->
#   [//]: # (ai-pr-review-summary)
#   [//]: # (ai-pr-review-summary sha=abc1234)
# Each delimiter style is a fully self-contained alternative (own open+close,
# own sha group) rather than mixing-and-matching open/close independently —
# that would let a malformed body like "<!-- ai-pr-review-summary)" match.
# [ \t] (not \s) keeps a match from spanning multiple lines.
_SUMMARY_MARKER_RE = re.compile(
    r"<!--[ \t]*ai-pr-review-summary(?:[ \t]+sha=(?P<sha>[0-9a-f]+))?[ \t]*-->"
    r"|" + HIDDEN_MARKER_OPENER_RE.pattern
    + r"ai-pr-review-summary(?:[ \t]+sha=(?P<sha2>[0-9a-f]+))?[ \t]*\)"
)


def _is_valid_sha(sha: str) -> bool:
    return bool(_SHA_PATTERN.match(sha))


def build_summary_marker(head_sha: str, *, hidden: bool = False) -> str:
    """Produce the summary marker, embedding head_sha when valid.

    Pass ``hidden=True`` (Bitbucket) to emit the reference-link-definition
    form, which Bitbucket's renderer actually hides — see INLINE_MARKER_HIDDEN.
    """
    if hidden:
        if _is_valid_sha(head_sha):
            return f"[//]: # (ai-pr-review-summary sha={head_sha})"
        return "[//]: # (ai-pr-review-summary)"
    if _is_valid_sha(head_sha):
        return f"<!-- ai-pr-review-summary sha={head_sha} -->"
    return "<!-- ai-pr-review-summary -->"


def extract_summary_sha(body: str, context_hint: str = "") -> str | None:
    """Return the SHA from a summary marker, or None if missing/malformed.

    Logs a warning to stderr when a marker is present but the embedded SHA
    fails validation — that indicates corruption (marker was tampered with
    or written by a buggy caller) and the next incremental review will
    re-process from the PR base instead of the last watermark.

    Args:
        body: Comment body to scan.
        context_hint: Optional caller-supplied string (e.g., comment URL,
            comment id) included in any warning to aid debugging. When empty,
            the first 80 chars of `body` are included instead.
    """
    match = _SUMMARY_MARKER_RE.search(body)
    if not match:
        return None
    sha = match.group("sha") or match.group("sha2")
    if not sha:
        return None
    if not _is_valid_sha(sha):
        hint = context_hint or body[:80].replace("\n", " ")
        print(
            f"WARNING: ai-pr-review summary marker contains invalid SHA {sha!r} "
            f"in {hint!r}; ignoring (next review will fall back to full diff)",
            file=sys.stderr,
        )
        return None
    return sha


def has_inline_marker(body: str) -> bool:
    """Case-sensitive check for the inline ownership marker (either form)."""
    return INLINE_MARKER in body or INLINE_MARKER_HIDDEN in body


def has_summary_marker(body: str) -> bool:
    """Case-sensitive check for the summary marker (with or without sha=)."""
    return _SUMMARY_MARKER_RE.search(body) is not None


_ID_MAP_MARKER_RE = re.compile(
    r"<!-- ai-pr-review-id-map: (\{[^}]*\}) -->"
)

# Bitbucket-only hidden form (#699: Bitbucket's renderer shows raw `<!-- -->`
# comments as literal text instead of hiding them). The payload is base64
# rather than raw JSON: a fingerprint embeds the finding's file path
# verbatim (`_finding_ids.fingerprint`), and a path containing `)` would
# otherwise prematurely close the `[//]: # (...)` reference-link definition,
# corrupting the marker and leaking JSON fragments into the visible comment.
ID_MAP_MARKER_HIDDEN_PREFIX: Final[str] = "[//]: # (ai-pr-review-id-map:"
_ID_MAP_MARKER_HIDDEN_RE = re.compile(
    HIDDEN_MARKER_OPENER_RE.pattern + r"ai-pr-review-id-map:([A-Za-z0-9+/=]+)\)"
)


def _marker_json(value: object, **kwargs: Any) -> str:
    """Compact JSON for an HTML-comment marker with ``<``, ``>`` and ``&`` as ``\\uXXXX`` escapes.

    ``json.loads`` decodes the escapes, so readers see the same value. The text has no raw angle
    bracket, so the fork output clamp grammar accepts it and a ``-->`` in a value cannot close the
    comment early.
    """
    text = json.dumps(value, separators=(",", ":"), **kwargs)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def build_id_map_marker(id_map: dict[str, int], *, hidden: bool = False) -> str:
    """Produce a marker embedding the finding ID map.

    The marker is machine-readable and (in the default form) invisible to
    users.  It is embedded in the review body so the ID map can be
    reconstructed from a single REST call to list reviews — no per-thread
    fetching required.

    Default format: ``<!-- ai-pr-review-id-map: {"<fingerprint>": <id>, ...} -->``

    Pass ``hidden=True`` (Bitbucket) to emit the reference-link-definition
    form instead, with the JSON payload base64-encoded (see module-level note
    above for why raw JSON isn't safe to embed there).
    """
    payload = _marker_json(id_map, sort_keys=True)
    if hidden:
        encoded = base64.b64encode(payload.encode("utf-8")).decode("ascii")
        return f"{ID_MAP_MARKER_HIDDEN_PREFIX}{encoded})"
    return f"<!-- ai-pr-review-id-map: {payload} -->"


def _last_match_across_forms(
    body: str, *patterns: re.Pattern[str]
) -> re.Match[str] | None:
    """Return the match with the highest body position across all given
    patterns, or None if none match.

    The single source of "the last marker-shaped string in the body wins",
    used by every marker's extractor (and, for verdicts, its upsert) so this
    rule can't drift per-marker the way it did before #886/#913 -- a forged
    marker-shaped string earlier in the body (from unsanitized LLM-derived
    text) must never be preferred over a real one that renders later.
    """
    candidates = [m for p in patterns for m in p.finditer(body)]
    return max(candidates, key=lambda m: m.start()) if candidates else None


def extract_id_map(body: str) -> dict[str, int]:
    """Extract the finding ID map from a review body.

    Checks both marker forms (default HTML-comment, and the Bitbucket-only
    hidden/base64 form — see ``build_id_map_marker``). When both are
    present, the one appearing last in the body wins (issue #913 — mirrors
    ``extract_verdicts``' own cross-form last-match rule; a forged marker
    embedded via an unsanitized ``source``/``sources`` field must not be
    able to win over a real, later marker). Returns an empty dict when no
    marker is present. Logs a warning and returns an empty dict when a
    marker is present but its payload is unparseable, so callers can
    distinguish "no marker" from "corrupt marker" via the log.

    Accepts both integer and whole-number float JSON values (e.g. ``1.0``)
    to tolerate serializer rounding.
    """
    match = _last_match_across_forms(body, _ID_MAP_MARKER_RE, _ID_MAP_MARKER_HIDDEN_RE)
    if match is None:
        return {}
    is_hidden = match.re is _ID_MAP_MARKER_HIDDEN_RE
    if is_hidden:
        try:
            payload_raw = base64.b64decode(match.group(1), validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            _log.warning(
                "ai-pr-review: hidden id-map marker present but "
                "undecodable: %s", exc,
            )
            return {}
    else:
        payload_raw = match.group(1)

    try:
        data = json.loads(payload_raw)
        if isinstance(data, dict):
            result: dict[str, int] = {}
            for k, v in data.items():
                if isinstance(v, int):
                    result[str(k)] = v
                elif isinstance(v, float) and v.is_integer():
                    result[str(k)] = int(v)
            return result
    except (json.JSONDecodeError, ValueError) as exc:
        _log.warning(
            "ai-pr-review: id-map marker present but unparseable: %s — raw: %.200s",
            exc,
            payload_raw,
        )
    return {}


JUDGE_MAP_MARKER_PREFIX: Final[str] = "<!-- ai-pr-review-judge-map:"
# Deliberately (\{.*\}), not (\{[^}]*\}) like the id-map/verdicts markers:
# unlike those (flat dicts), a judge-map payload is a dict of dicts (e.g.
# {"fp": {"jv": "keep", "conf": 50}}), so a non-nesting-aware char class
# would truncate at the first inner "}" and drop the rest of the payload.
# This does mean two judge-map markers on one line could still collapse
# into a single greedy match -- accepted, since this marker is GitHub-only,
# machine-written (never user/slash-command-facing), and fixing it properly
# needs a balanced-brace matcher, not a regex tweak (issue #913 follow-up).
_JUDGE_MAP_MARKER_RE = re.compile(r"<!-- ai-pr-review-judge-map: (\{.*\}) -->")


def build_judge_map_marker(judge_map: dict[str, dict[str, object]]) -> str:
    """Produce a marker embedding judge-pass state for body-level findings.

    Sibling to ``build_id_map_marker`` (same fingerprint key, same
    HTML-comment JSON form — no hidden/Bitbucket variant needed since this
    is GitHub-only for now, matching the id-map marker's own GitHub-only
    reach today). A body-level finding has no per-comment marker of its own
    (unlike an inline finding — see ``build_inline_meta_marker``), so this
    is the only recovery mechanism for judge state on that path.

    Only fingerprints whose finding actually went through the judge pass
    belong in `judge_map` — a finding with `judge_verdict is None` has
    nothing to record and should be omitted by the caller, keeping this
    marker's growth bounded by "findings actually judged", not "all body
    findings ever". Each per-fingerprint value omits `corr`/`conf` at their
    defaults (`False`/`None`), matching ``build_inline_meta_marker``'s same
    additive-omit convention.
    """
    payload = _marker_json(judge_map, sort_keys=True)
    return f"{JUDGE_MAP_MARKER_PREFIX} {payload} -->"


def extract_judge_map(body: str) -> dict[str, dict[str, object]]:
    """Extract the fingerprint -> judge-state map from a review body.

    Returns an empty dict when no marker is present. Logs a warning and
    returns an empty dict when a marker is present but its JSON is
    malformed or not the expected shape — mirroring ``extract_id_map``'s
    same "no marker" vs. "corrupt marker" distinction via the log.

    Each fingerprint's value is validated the same way
    ``extract_inline_meta`` validates a single comment's marker: `jv` must
    be `"keep"`/`"downrank"` or the whole entry is dropped (a fingerprint
    with no recoverable verdict is the same as it never having been
    recorded), `corr` is coerced to a strict bool via `is True`, and `conf`
    must be a real (non-bool) int in [0, 100] or it drops to `None`.

    When multiple judge-map markers are present, the one appearing last in
    the body wins (issue #913 — same last-match rule as `extract_verdicts`/
    `extract_id_map`).
    """
    match = _last_match_across_forms(body, _JUDGE_MAP_MARKER_RE)
    if not match:
        return {}
    try:
        data = json.loads(match.group(1))
    except (json.JSONDecodeError, ValueError) as exc:
        _log.warning(
            "ai-pr-review: judge-map marker present but unparseable: %s — raw: %.200s",
            exc, match.group(1),
        )
        return {}
    if not isinstance(data, dict):
        _log.warning(
            "ai-pr-review: judge-map marker present but not a JSON object (got %s)",
            type(data).__name__,
        )
        return {}
    result: dict[str, dict[str, object]] = {}
    for fp, entry in data.items():
        if not isinstance(entry, dict):
            continue
        jv_raw = entry.get("jv")
        if jv_raw not in ("keep", "downrank"):
            continue
        conf_raw = entry.get("conf")
        confidence = (
            conf_raw
            if isinstance(conf_raw, int)
            and not isinstance(conf_raw, bool)
            and 0 <= conf_raw <= 100
            else None
        )
        result[str(fp)] = {
            "jv": jv_raw,
            "corr": entry.get("corr") is True,
            "conf": confidence,
        }
    return result


HEADLINE_MAP_MARKER_PREFIX: Final[str] = "<!-- ai-pr-review-headline-map:"
_HEADLINE_MAP_MARKER_RE = re.compile(r"<!-- ai-pr-review-headline-map: (\{.*\}) -->")

_HEADLINE_SEVERITIES: Final[frozenset[str]] = frozenset(
    {"Critical", "High", "Medium", "Low"}
)


def build_headline_map_marker(entries: dict[str, tuple[str, bool]]) -> str:
    """Produce a marker recording what the review headline counts (#1049).

    `entries` maps a finding fingerprint to `(severity, inline)` for every
    finding behind the "Overall Risk | Findings: N (M inline)" line. When a
    human dismisses one of them, `_record_verdict` drops its entry and
    recomputes the headline from the rest. GitHub-only and display-only:
    losing it (body too large, legacy review) only means the headline falls
    back to a plain decrement.
    """
    payload = _marker_json(
        {fp: [sev, 1 if inline else 0] for fp, (sev, inline) in entries.items()}, sort_keys=True
    )
    return f"{HEADLINE_MAP_MARKER_PREFIX} {payload} -->"


def extract_headline_map(body: str) -> dict[str, tuple[str, bool]] | None:
    """Extract the fingerprint -> `(severity, inline)` headline map.

    Returns `None` when no usable marker exists (absent, malformed, or any
    entry of the wrong shape), so the caller can tell "no information" from
    a valid empty map. The last marker in the body wins, like every marker.
    """
    match = _last_match_across_forms(body, _HEADLINE_MAP_MARKER_RE)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except (json.JSONDecodeError, ValueError):
        _log.warning("ai-pr-review: headline-map marker present but unparseable")
        return None
    if not isinstance(data, dict):
        return None
    result: dict[str, tuple[str, bool]] = {}
    for fp, entry in data.items():
        if (
            not isinstance(entry, list)
            or len(entry) != 2
            or entry[0] not in _HEADLINE_SEVERITIES
            or entry[1] not in (0, 1)
        ):
            return None
        result[str(fp)] = (entry[0], entry[1] == 1)
    return result


def replace_headline_map_marker(
    body: str, entries: dict[str, tuple[str, bool]]
) -> str:
    """Return `body` with its headline-map marker replaced by `entries`.

    No-op when the body has no marker: this never adds one.
    """
    match = _last_match_across_forms(body, _HEADLINE_MAP_MARKER_RE)
    if not match:
        return body
    return body[: match.start()] + build_headline_map_marker(entries) + body[match.end():]


def _hidden_marker_separator(body: str) -> str:
    """Separator to append a `[//]: # (...)` reference-link marker after.

    Per CommonMark, a link reference definition cannot interrupt a paragraph
    — appended right after a paragraph line with a single newline, it
    becomes a lazy continuation line and renders as literal text (unlike an
    HTML comment, which has no such restriction). It needs a preceding blank
    line. Bitbucket's own renderer does not enforce this rule (verified: it
    hides the marker either way), but this keeps the hidden-marker form
    correct for any CommonMark-compliant renderer that might reuse it.
    """
    if body.endswith("\n\n") or not body:
        return ""
    if body.endswith("\n"):
        return "\n"
    return "\n\n"


def append_inline_marker(body: str, *, marker: str = INLINE_MARKER) -> str:
    """Append an inline marker to body (idempotent re: either marker form).

    Pass ``marker=INLINE_MARKER_HIDDEN`` (Bitbucket) to append the hidden
    (reference-link) form instead of the default HTML-comment form.
    """
    if has_inline_marker(body):
        return body
    if not body:
        return marker
    if marker.startswith("[//]"):
        separator = _hidden_marker_separator(body)
    else:
        separator = "" if body.endswith("\n") else "\n"
    return f"{body}{separator}{marker}"


def build_usage_block(payload: str, *, hidden: bool = False) -> str:
    """Prefix a rendered token-usage payload with the mode-independent marker.

    `payload` is whatever `review/reporting.py` rendered for the configured
    `token-usage-display` mode: the full `<details>` accordion (`full`), the
    compact one-line summary (`compact`), or `""` (`off`). The marker
    precedes the payload in every mode — including `off`, where it is the
    only thing emitted — so downstream consumers (see USAGE_MARKER's
    docstring above) always have the same anchor to search for regardless of
    which mode produced the body.

    Pass `hidden=True` (Bitbucket) for the reference-link-definition form.
    """
    marker = USAGE_MARKER_HIDDEN if hidden else USAGE_MARKER
    if not payload:
        return marker
    return f"{marker}\n\n{payload}"


def has_skip_marker(body: str) -> bool:
    """Case-sensitive check for the skip ownership marker (either form)."""
    return SKIP_MARKER in body or SKIP_MARKER_HIDDEN in body


def append_skip_marker(
    body: str,
    *,
    inline_marker: str = INLINE_MARKER,
    skip_marker: str = SKIP_MARKER,
) -> str:
    """Append a skip marker (and an inline marker) to body (idempotent).

    Both markers are appended so that:
    - SKIP_MARKER serves as the upsert anchor for _list_skip_comments().
    - INLINE_MARKER preserves backward-compat with the stale-cleanup path
      which gates on INLINE_MARKER.

    Pass ``inline_marker=INLINE_MARKER_HIDDEN, skip_marker=SKIP_MARKER_HIDDEN``
    (Bitbucket) to append the hidden (reference-link) forms instead.
    """
    if not has_inline_marker(body):
        if inline_marker.startswith("[//]"):
            separator = _hidden_marker_separator(body)
        else:
            separator = "" if body.endswith("\n") else "\n"
        body = f"{body}{separator}{inline_marker}"
    if not has_skip_marker(body):
        body = f"{body}\n{skip_marker}"
    return body


def replace_summary_sha(body: str, new_sha: str, context_hint: str = "") -> str:
    """Replace the sha= field inside an existing summary marker.

    No-op when the body contains no summary marker or when new_sha is invalid.
    Only touches the match — surrounding text (including any unrelated
    `sha=...` substrings) is preserved. Logs a warning on each no-op so
    watermark-advance failures are observable.

    Args:
        body: Comment body to modify.
        new_sha: SHA to write into the marker's sha= field.
        context_hint: Optional caller-supplied string (e.g., comment URL,
            comment id) included in any warning to aid debugging. When empty,
            the first 80 chars of `body` are included instead.
    """
    if not _is_valid_sha(new_sha):
        hint = context_hint or body[:80].replace("\n", " ")
        print(
            f"WARNING: refusing to replace summary SHA with invalid value {new_sha!r} "
            f"({hint!r})",
            file=sys.stderr,
        )
        return body
    match = _SUMMARY_MARKER_RE.search(body)
    if not match:
        hint = context_hint or body[:80].replace("\n", " ")
        print(
            f"WARNING: replace_summary_sha called on body with no summary marker "
            f"({hint!r}); returning body unchanged",
            file=sys.stderr,
        )
        return body
    # Preserve whichever delimiter style is already in the body (HTML-comment
    # vs. the hidden reference-link form) rather than forcing a conversion.
    # The two alternatives are now fully self-contained (own open+close), so
    # checking the matched text's own prefix is exact.
    if match.group(0).startswith("[//]"):
        replacement = f"[//]: # (ai-pr-review-summary sha={new_sha})"
    else:
        replacement = f"<!-- ai-pr-review-summary sha={new_sha} -->"
    return _SUMMARY_MARKER_RE.sub(replacement, body, count=1)


# Originally GitHub-only (issue #710). Records, per finding fingerprint,
# which durable verdict a human gave it via a slash command: "dismissed"
# (dismiss/false-positive/wont-fix — suppress forever) or "fixed"
# (recur-check: reappearing with the exact same fingerprint is worth
# re-surfacing, per the PR-comment-clutter design). This can't be read back
# from GraphQL's `isResolved` state: that flag is set identically by all
# four commands AND by resolve_stale's routine per-cycle cleanup sweep, so
# by the next review cycle it no longer distinguishes "resolved because a
# human said so" from "resolved because a human said this specific thing"
# from "resolved as part of unrelated housekeeping." Embedded in whichever
# review is currently canonical, parallel to ID_MAP_MARKER_PREFIX; written
# by `ai_pr_review.slash.github_ops` at command-handling time via
# `GitHubProvider.update_review_body`.
#
# Bitbucket-parity note (#839 follow-up): Bitbucket's verdict work reuses
# this marker in its single summary comment, gaining a hidden variant below
# for the same reason ID_MAP_MARKER_PREFIX has one -- Bitbucket's renderer
# shows a raw `<!-- -->` comment as literal text instead of hiding it (#699),
# and the payload here is raw JSON, which a fingerprint's embedded file path
# (containing `)`) could prematurely close if wrapped directly in the
# `[//]: # (...)` reference-link form. The hidden variant base64-encodes the
# payload for the same reason ID_MAP_MARKER_HIDDEN_PREFIX does. GitLab still
# has no verdict system of any kind.
VERDICTS_MARKER_PREFIX: Final[str] = "<!-- ai-pr-review-verdicts:"
_VERDICTS_MARKER_RE = re.compile(r"<!-- ai-pr-review-verdicts: (\{[^}]*\}) -->")
VERDICTS_MARKER_HIDDEN_PREFIX: Final[str] = "[//]: # (ai-pr-review-verdicts:"
_VERDICTS_MARKER_HIDDEN_RE = re.compile(
    HIDDEN_MARKER_OPENER_RE.pattern + r"ai-pr-review-verdicts:([A-Za-z0-9+/=]+)\)"
)
# "recurred" is a tombstone, not a third human verdict: written in place of
# deleting a "fixed" entry when that finding reappears unchanged. Because
# merge_verdicts (ai_pr_review/vcs/_canonical.py) unions verdicts across
# every prior bot review body rather than trusting only the newest one (the
# newest review is not guaranteed to carry every verdict -- see
# _record_verdict's union-seeding fix), a bare delete on the newest body
# would not remove the key from an older body still in that union, and every
# subsequent run would re-classify the finding as recurred forever. Recording
# "recurred" instead is a real, retained value that permanently overrides the
# stale "fixed" entry once it has been seen once. classify() treats it
# identically to "no verdict at all" (falls through to normal open/new
# classification).
_VALID_VERDICTS: Final[frozenset[str]] = frozenset({"dismissed", "fixed", "recurred"})


def build_verdicts_marker(verdicts: dict[str, str], *, hidden: bool = False) -> str:
    """Produce a hidden HTML comment embedding the fingerprint -> verdict map.

    Default format: ``<!-- ai-pr-review-verdicts: {"<fingerprint>": "dismissed"|"fixed", ...} -->``

    Pass ``hidden=True`` (Bitbucket) to emit the reference-link-definition
    form instead, with the JSON payload base64-encoded -- see
    ``ID_MAP_MARKER_HIDDEN_PREFIX``'s module-level note for why raw JSON
    isn't safe to embed directly in that form.
    """
    payload = _marker_json(verdicts, sort_keys=True)
    if hidden:
        encoded = base64.b64encode(payload.encode("utf-8")).decode("ascii")
        return f"{VERDICTS_MARKER_HIDDEN_PREFIX}{encoded})"
    return f"{VERDICTS_MARKER_PREFIX} {payload} -->"


def extract_verdicts(body: str) -> dict[str, str]:
    """Extract the fingerprint -> verdict map from a review body.

    Checks both marker forms (default HTML-comment, and the Bitbucket-only
    hidden/base64 form -- see ``build_verdicts_marker``). When both are
    present, the one appearing last in the body wins -- the same
    "a forged marker-shaped string earlier in the body cannot appear after
    the real one" reasoning ``extract_inline_meta`` documents, applied
    across the union of both forms rather than within a single form.

    Returns an empty dict when no marker is present. Logs a warning and
    returns an empty dict when a marker is present but its JSON is
    malformed. Entries whose value is not one of the known verdict strings
    are dropped individually (forward-compatible with a future verdict type
    this version doesn't recognize, without discarding the whole map).
    """
    match = _last_match_across_forms(body, _VERDICTS_MARKER_RE, _VERDICTS_MARKER_HIDDEN_RE)
    if match is None:
        return {}
    is_hidden = match.re is _VERDICTS_MARKER_HIDDEN_RE

    if is_hidden:
        try:
            payload_raw = base64.b64decode(match.group(1), validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            _log.warning(
                "ai-pr-review: hidden verdicts marker present but undecodable: %s", exc,
            )
            return {}
    else:
        payload_raw = match.group(1)

    try:
        data = json.loads(payload_raw)
    except (json.JSONDecodeError, ValueError) as exc:
        _log.warning(
            "ai-pr-review: verdicts marker present but unparseable: %s — raw: %.200s",
            exc,
            payload_raw,
        )
        return {}
    if not isinstance(data, dict):
        _log.warning(
            "ai-pr-review: verdicts marker present but not a JSON object (got %s) — raw: %.200s",
            type(data).__name__,
            payload_raw,
        )
        return {}
    return {str(k): str(v) for k, v in data.items() if str(v) in _VALID_VERDICTS}


def upsert_verdicts_marker(body: str, verdicts: dict[str, str], *, hidden: bool = False) -> str:
    """Return `body` with its verdicts marker replaced, or appended if the
    body doesn't have one yet, carrying `verdicts`.

    Unlike the id-map marker (always freshly appended during a full
    body re-render in `post_findings`), this marker is surgically patched
    into an otherwise-unchanged review body by the slash-command dismiss
    path — so it needs an explicit replace-or-append, not just an append.

    Pass ``hidden=True`` (Bitbucket) to write the reference-link-definition
    form. Replaces whichever form (default or hidden) is already present in
    `body`, if either is -- a body should only ever carry one form at a
    time in practice (a provider always calls this with the same `hidden`
    value for its own bodies), but if both are somehow present, the one
    replaced is whichever occurs LAST by position, matching the same rule
    `extract_verdicts` uses to decide which one is "live". Preferring
    whichever form is checked first regardless of position (as an
    `A.search(body) or B.search(body)` chain would) could patch a stale,
    shadowed marker while `extract_verdicts` keeps reading the untouched
    one that sorts later -- the write would appear to succeed while the
    verdicts it wrote are silently orphaned.

    #886 hardening: within a single form, this must also prefer the LAST
    occurrence, not the first. ``.search()`` only ever returns the first
    match, so a forged marker-shaped string earlier in the body (from
    unsanitized LLM-derived text) used to get patched here while
    ``extract_verdicts`` kept reading the real, untouched marker further
    down -- the write silently updated the wrong (attacker's) string and the
    caller's new verdicts were lost. ``finditer`` + taking the last match per
    form closes that gap.
    """
    new_marker = build_verdicts_marker(verdicts, hidden=hidden)
    match = _last_match_across_forms(body, _VERDICTS_MARKER_RE, _VERDICTS_MARKER_HIDDEN_RE)
    if match:
        return body[: match.start()] + new_marker + body[match.end() :]
    separator = (
        _hidden_marker_separator(body) if hidden else ("" if body.endswith("\n") else "\n")
    )
    return f"{body}{separator}{new_marker}"


# Bitbucket-only acknowledgement marker (#874). Bitbucket Pipelines has no
# comment-triggered event, so a verdict command posted as its own PR comment
# only ever gets read the next time post_findings runs, and that run must
# reply to it exactly once, not once per rerun. Recording every acknowledged
# comment id here (rather than checking "does this command comment already
# have a bot reply") avoids an extra API call per command and doesn't break
# if the reply POST succeeds but the body write carrying this marker fails --
# see the module docstring in ai_pr_review.vcs._bitbucket_verdicts for the
# rejected alternative and why it was rejected. Always hidden form: GitHub
# and GitLab never write this marker, since both have a real comment-reply
# mechanism and no need to poll top-level comments for commands at all.
ACKS_MARKER_HIDDEN_PREFIX: Final[str] = "[//]: # (ai-pr-review-acks:"
_ACKS_MARKER_HIDDEN_RE = re.compile(
    HIDDEN_MARKER_OPENER_RE.pattern + r"ai-pr-review-acks:([A-Za-z0-9+/=]+)\)"
)
# Same bounded-growth pattern as _MAX_PRIOR_FINGERPRINTS: cap the set rather
# than let it grow forever. Bitbucket comment ids are assigned monotonically
# increasing by the server, so "oldest acknowledged" and "numerically
# smallest" are the same ordering -- sorting ascending and keeping the tail
# keeps the most recent acknowledgements, which are the ones a rerun still
# needs to check against.
_MAX_ACKED_IDS: Final[int] = 200


def build_acks_marker(ids: Sequence[int]) -> str:
    """Produce the hidden reference-link marker embedding acknowledged
    comment ids, capped and sorted ascending (see module comment above)."""
    capped = sorted(set(ids))[-_MAX_ACKED_IDS:]
    payload = json.dumps(capped, separators=(",", ":"))
    encoded = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    return f"{ACKS_MARKER_HIDDEN_PREFIX}{encoded})"


def extract_acks(body: str) -> frozenset[int]:
    """Extract the set of already-acknowledged comment ids from a review
    body. Returns an empty set when no marker is present, or when it's
    present but corrupt (logged as a warning, same fail-soft contract as
    extract_verdicts/extract_id_map). When multiple acks markers are
    present, the one appearing last in the body wins (issue #913 — same
    last-match rule as extract_verdicts/extract_id_map)."""
    match = _last_match_across_forms(body, _ACKS_MARKER_HIDDEN_RE)
    if not match:
        return frozenset()
    try:
        payload_raw = base64.b64decode(match.group(1), validate=True).decode("utf-8")
        data = json.loads(payload_raw)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _log.warning("ai-pr-review: acks marker present but undecodable: %s", exc)
        return frozenset()
    if not isinstance(data, list):
        _log.warning(
            "ai-pr-review: acks marker present but not a JSON array (got %s)",
            type(data).__name__,
        )
        return frozenset()
    return frozenset(i for i in data if isinstance(i, int))


def upsert_acks_marker(body: str, ids: Sequence[int]) -> str:
    """Return `body` with its acks marker replaced, or appended if absent,
    carrying `ids`. Mirrors upsert_verdicts_marker(hidden=True)'s
    replace-or-append shape, minus the dual-form handling this marker
    never needs (always hidden, see module comment above). Patches the LAST
    matching marker, not the first (issue #913 — same #886-style hardening
    upsert_verdicts_marker already has, applied here for the same reason: a
    forged acks marker earlier in the body must not absorb a real write)."""
    new_marker = build_acks_marker(ids)
    match = _last_match_across_forms(body, _ACKS_MARKER_HIDDEN_RE)
    if match:
        return body[: match.start()] + new_marker + body[match.end() :]
    separator = _hidden_marker_separator(body)
    return f"{body}{separator}{new_marker}"


# Bitbucket-only marker for the earlier High and Critical blockers
# (GHSA-r6qw-75pj-xmjm). The visible notice line carries them too, but a run
# that cannot read its earlier state replaces that line, and the notice can be
# dropped when the body is too large. This marker has its own size reserve and
# is carried forward untouched when the state is unknown. Always hidden form.
BLOCKERS_MARKER_HIDDEN_PREFIX: Final[str] = "[//]: # (ai-pr-review-blockers:"
_BLOCKERS_MARKER_HIDDEN_RE = re.compile(
    HIDDEN_MARKER_OPENER_RE.pattern + r"ai-pr-review-blockers:([A-Za-z0-9+/=]+)\)"
)
_MAX_BLOCKER_ENTRIES: Final[int] = 100
_BLOCKER_SEVERITIES: Final[frozenset[str]] = frozenset({"Critical", "High"})
# Entry that no verdict can clear. It means "more blockers existed than the marker
# could hold, or the marker was unreadable". See `drop_rereviewed` in `_blockers.py`.
BLOCKERS_SENTINEL: Final[tuple[int, str]] = (0, "Critical")


def build_blockers_marker(items: Sequence[tuple[int, str]]) -> str:
    """Produce the hidden marker that carries `(finding_id, severity)` pairs.

    Capped at `_MAX_BLOCKER_ENTRIES` to bound the size. Past the cap, the worst entries stay and entry `(0, "Critical")` marks that more exist.
    """
    ordered = sorted({(i, sev) for i, sev in items}, key=lambda e: (e[1] != "Critical", e[0]))
    capped = ordered
    if len(ordered) > _MAX_BLOCKER_ENTRIES:
        # Fail closed: keep the worst entries and add a sentinel that no verdict
        # can clear, so a later run still blocks instead of dropping the extra ones.
        # An input that already holds the sentinel sorts it first, so take the real
        # entries only and add the sentinel once.
        real = [e for e in ordered if e != BLOCKERS_SENTINEL]
        capped = [*real[: _MAX_BLOCKER_ENTRIES - 1], BLOCKERS_SENTINEL]
    capped = sorted(capped)
    payload = json.dumps([[i, sev] for i, sev in capped], separators=(",", ":"))
    encoded = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    return f"{BLOCKERS_MARKER_HIDDEN_PREFIX}{encoded})"


def read_blockers(body: str) -> tuple[tuple[tuple[int, str], ...], bool]:
    """Read the `(finding_id, severity)` pairs from a body, and say if the marker is damaged.

    Returns `(items, corrupt)`. `corrupt` is true when a marker is present but
    cannot be decoded, is not a list, or has an entry with another shape or a
    severity below High. The valid entries are still returned. No marker means
    `((), False)`. The last marker in the body wins, like the other markers.
    A caller that cannot trust the marker must treat the state as unknown.
    """
    match = _last_match_across_forms(body, _BLOCKERS_MARKER_HIDDEN_RE)
    if not match:
        return (), False
    try:
        data = json.loads(base64.b64decode(match.group(1), validate=True).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _log.warning("ai-pr-review: blockers marker present but undecodable: %s", exc)
        return (), True
    if not isinstance(data, list):
        _log.warning("ai-pr-review: blockers marker present but not a list")
        return (), True
    out: list[tuple[int, str]] = []
    corrupt = False
    for entry in data:
        if (
            isinstance(entry, list) and len(entry) == 2
            and isinstance(entry[0], int) and not isinstance(entry[0], bool)
            and isinstance(entry[1], str) and entry[1] in _BLOCKER_SEVERITIES
        ):
            out.append((entry[0], entry[1]))
        else:
            corrupt = True
    if corrupt:
        _log.warning("ai-pr-review: blockers marker has an entry with an unexpected shape")
    return tuple(out), corrupt


def extract_blockers(body: str) -> tuple[tuple[int, str], ...]:
    """The valid `(finding_id, severity)` pairs from a body. See `read_blockers`."""
    return read_blockers(body)[0]


# Per-inline-comment metadata marker (canonical-review reuse, read side).
# Embeds a finding's exact fingerprint(), category, and severity directly on
# its own inline comment so a later run can classify against it (exact
# recurrence check, cross-run fuzzy match, escalation detection) without
# reconstructing any of the three from rendered text. None of the three is
# otherwise recoverable: category is never rendered anywhere in a comment
# body, and severity is only recoverable by re-parsing the `**[Sev]**` token
# in the comment's first line
# (ai_pr_review.slash.github_orchestration.parse_inline_comment_header
# already isolates it as a throwaway group).
#
# Payload is base64-encoded, not raw JSON like VERDICTS_MARKER_PREFIX, because
# an inline comment's own body embeds `suggested_code` (a Finding field)
# UNESCAPED ahead of this marker (see github.py's _build_inline_comment_body):
# `is_suggestion_safe` only rejects triple backticks, so nothing stops a
# hostile finding's suggested code from containing text that looks like
# `<!-- ai-pr-review-finding: {...} -->`. A raw-JSON marker could then be
# forged or duplicated inside the rendered code fence, and a plain
# `.search()` can't tell a real marker from one sitting inside markdown a
# code fence just happens to render literally. Base64 closes that off the
# same way ID_MAP_MARKER_HIDDEN already does, and extract_inline_meta below
# additionally takes the LAST match in the body (the renderer always appends
# the real marker after everything else, including any suggestion fence) and
# validates the decoded severity/category against the known enums before
# trusting either.
INLINE_META_MARKER_PREFIX: Final[str] = "<!-- ai-pr-review-finding:"
_INLINE_META_MARKER_RE = re.compile(r"<!-- ai-pr-review-finding:([A-Za-z0-9+/=]+) -->")

# Cap on how many superseded fingerprints one comment's marker carries
# forward (see `prior_fingerprints` below). Bounds the marker's growth
# against a pathological case where a finding gets reworded on every single
# run forever; far larger than any real drift chain needs (#720's fix only
# ever needs the fingerprint recorded by the most recent human verdict to
# still be reachable).
_MAX_PRIOR_FINGERPRINTS: Final[int] = 20


@dataclass(frozen=True)
class InlineMeta:
    """Decoded payload of an inline finding's metadata marker.

    `cat`/`sev` are `None` when absent or when the decoded value doesn't
    match a currently-known `Category`/`Severity` literal — callers must
    treat `None` as "unrecoverable" (wildcard-compatible for category, "do
    not treat as a severity waiver" for severity), never as a real enum
    member.

    `prior_fps` (#720 fix) carries every fingerprint this same comment has
    ever been rendered with, oldest first, capped at
    `_MAX_PRIOR_FINGERPRINTS`. `github.py`'s `_apply_thread_update` PATCHes a
    fuzzy-matched "update"/"escalate" thread's comment in place, which
    changes `fp` to the new finding's exact fingerprint while the visible
    `**[F<n>]**` token stays the same, so a human who dismisses that thread
    based on the still-unchanged F-id can end up with a verdict recorded
    against whichever fingerprint was current *at dismiss time*, which may
    no longer be `fp` by the time this thread is read again.
    `ai_pr_review.vcs._canonical._find_thread_by_fingerprint` checks `fp` and
    `prior_fps` together so the thread stays discoverable by any fingerprint
    it has ever carried, not just its current one.

    `judge_verdict`/`corroborated`/`confidence` carry the judge-pass state a
    later `/ai-pr-review dismiss` invocation (a fresh CLI process with no
    access to the original in-memory `Finding`) needs to populate a
    feedback-store entry's `extras`. All three are `None`/`False`/`None` when
    absent from the payload — either because the finding predates this field
    (a marker posted before this feature shipped) or because it never went
    through the judge pass at all (see `Finding.judge_verdict`'s docstring).
    """

    fp: str
    cat: str | None
    sev: str | None
    prior_fps: tuple[str, ...] = ()
    judge_verdict: str | None = None
    corroborated: bool = False
    confidence: int | None = None


def _valid_categories() -> frozenset[str]:
    from ai_pr_review.findings.models import CATEGORIES

    return frozenset(CATEGORIES)


def _valid_severities() -> frozenset[str]:
    from typing import get_args

    from ai_pr_review.findings.models import Severity

    return frozenset(get_args(Severity))


def build_inline_meta_marker(
    *,
    fingerprint: str,
    category: str,
    severity: str,
    prior_fingerprints: Sequence[str] = (),
    judge_verdict: str | None = None,
    corroborated: bool = False,
    confidence: int | None = None,
) -> str:
    """Produce the base64-encoded per-comment metadata marker.

    `fingerprint` is `_finding_ids.fingerprint(f)`'s output verbatim
    (embeds the finding's file path, which may contain characters unsafe in
    an unescaped HTML comment — another reason this is base64, not raw JSON).

    `prior_fingerprints` (#720 fix): every fingerprint this comment has
    previously been rendered with, oldest first. Deduplicated and truncated
    to the last `_MAX_PRIOR_FINGERPRINTS` entries (dropping the oldest) so a
    finding reworded on every single run can't grow the marker without
    bound. Omitted from the payload entirely when empty, matching the
    pre-#720 marker shape exactly (no behavior change for a thread that has
    never been through the fuzzy "update"/"escalate" path).

    `judge_verdict`/`corroborated`/`confidence` (judge-verdict-instrumentation
    plumbing): the finding's judge-pass state, threaded from `Finding.
    judge_verdict`/`.corroborated`/`.confidence` so a later `/ai-pr-review
    dismiss` can attach it to a feedback-store entry's `extras`. Each is
    omitted from the payload at its default (`None`, `False`, `None`
    respectively) — additive-only, so a marker built with none of these set
    is byte-for-byte identical to the pre-instrumentation payload shape.
    """
    payload: dict[str, object] = {"fp": fingerprint, "cat": category, "sev": severity}
    if prior_fingerprints:
        deduped = list(dict.fromkeys(prior_fingerprints))
        payload["pfp"] = deduped[-_MAX_PRIOR_FINGERPRINTS:]
    if judge_verdict is not None:
        payload["jv"] = judge_verdict
    if corroborated:
        payload["corr"] = True
    if confidence is not None:
        payload["conf"] = confidence
    encoded_payload = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    encoded = base64.b64encode(encoded_payload.encode("utf-8")).decode("ascii")
    return f"{INLINE_META_MARKER_PREFIX}{encoded} -->"


def extract_inline_meta(body: str) -> InlineMeta | None:
    """Extract and validate the metadata marker from an inline comment body.

    Returns `None` when no marker is present, the payload doesn't decode, or
    it decodes to something without a usable `fp`. `cat`/`sev` are
    individually dropped to `None` (not treated as a reason to discard the
    whole result) when unrecognized, so a future new category/severity value
    degrades to "unrecoverable" for that one field rather than losing the
    fingerprint too.
    """
    matches = list(_INLINE_META_MARKER_RE.finditer(body))
    if not matches:
        return None
    # Last match: see the module-level comment above this section — a forged
    # marker-shaped string earlier in the body (e.g. inside a suggestion
    # fence) cannot appear after the real one.
    match = matches[-1]
    try:
        payload_raw = base64.b64decode(match.group(1), validate=True).decode("utf-8")
        data = json.loads(payload_raw)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _log.warning(
            "ai-pr-review: inline finding-meta marker present but undecodable: %s", exc,
        )
        return None
    if not isinstance(data, dict):
        return None
    fp = data.get("fp")
    if not isinstance(fp, str) or not fp:
        return None
    cat = data.get("cat")
    cat = cat if isinstance(cat, str) and cat in _valid_categories() else None
    sev = data.get("sev")
    sev = sev if isinstance(sev, str) and sev in _valid_severities() else None
    pfp_raw = data.get("pfp")
    prior_fps = (
        tuple(x for x in pfp_raw if isinstance(x, str) and x)
        if isinstance(pfp_raw, list)
        else ()
    )
    # judge_verdict/corroborated/confidence: absent from a pre-instrumentation
    # marker (or an unrecognized/malformed value) degrades to None/False/None
    # — never a crash, and never trusted as a real value. See InlineMeta's
    # docstring.
    jv_raw = data.get("jv")
    judge_verdict = jv_raw if jv_raw in ("keep", "downrank") else None
    corroborated = data.get("corr") is True
    conf_raw = data.get("conf")
    confidence = (
        conf_raw
        if isinstance(conf_raw, int)
        and not isinstance(conf_raw, bool)
        and 0 <= conf_raw <= 100
        else None
    )
    return InlineMeta(
        fp=fp,
        cat=cat,
        sev=sev,
        prior_fps=prior_fps,
        judge_verdict=judge_verdict,
        corroborated=corroborated,
        confidence=confidence,
    )
