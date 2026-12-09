"""Declarative suppression of findings via suppressions.json.

Ports lib/findings.sh apply_suppressions with:
- Bounded httpx timeouts (connect=5s, read=10s) — closes #187
- Max 1 retry on transient registry failure
- Unavailable registry → finding kept with WARNING logged
- Local suppressions from .ai-pr-review/suppressions.json, falling back to
  .github/ai-pr-review/suppressions.json when the neutral path is absent
  (issue #839 follow-up). The two are never merged, first match wins. The
  file is read by the policy.yml rule: from the PR base ref by default, from
  the checkout only with AI_POLICY_SOURCE=workspace (GHSA-2p82-w46c-x48v).
  See ai_pr_review.policy.trusted_config_source
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from ai_pr_review.findings.models import Finding

_HTTP_TIMEOUT = httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0)
_MAX_RETRIES = 1

# First match wins. The two are never merged. See the module docstring.
_LOCAL_SUPPRESSIONS_CANDIDATES: tuple[tuple[str, ...], ...] = (
    (".ai-pr-review", "suppressions.json"),
    (".github", "ai-pr-review", "suppressions.json"),
)


@dataclass
class SuppressionRule:
    id: str
    reason: str
    match_file: str = ""
    match_pattern: str = ""
    match_line: int = 0          # #318: suppress finding on exact line number (0 = any)
    match_line_start: int = 0    # #437: line-range lower bound (0 = unbounded)
    match_line_end: int = 0      # #437: line-range upper bound (0 = unbounded)
    match_code: str = ""         # #318: suppress finding whose finding text starts with this code
    # GHSA-2p82-w46c-x48v: regex that the text of the flagged line (finding.line in
    # finding.file, read from the checkout under _workspace) must match.
    match_line_text: str = ""
    verify: str = ""
    # Pre-compiled patterns for match_file / match_pattern.  Populated by
    # _parse_rule so _rule_matches never calls re.compile() in a hot loop.
    # Both default to None; _rule_matches checks the raw string first (fast
    # path: empty string means no constraint, skip compilation entirely).
    _match_file_re: re.Pattern[str] | None = field(default=None, repr=False, compare=False)
    _match_pattern_re: re.Pattern[str] | None = field(default=None, repr=False, compare=False)
    _match_line_text_re: re.Pattern[str] | None = field(default=None, repr=False, compare=False)
    _workspace: str = field(default=".", repr=False, compare=False)


def load_rules(
    script_dir: str,
    workspace: str = "",
    *,
    base_ref: str = "",
    local_source: str = "base-ref",
) -> list[SuppressionRule]:
    """Load global + optional local suppression rules.

    ``local_source`` comes from ``ai_pr_review.policy.trusted_config_source``. It is
    ``"base-ref"`` (``git show origin/{base_ref}:{path}``, the default, so a pull request
    cannot change the rules) or ``"workspace"`` (the checked-out tree, only when the operator
    sets ``AI_POLICY_SOURCE=workspace``). With no *base_ref* the base-ref source yields no
    local rules. The workspace source needs a *workspace*. A rule that fails to parse (a bad
    regex or a wrong shape) is dropped alone and the others stay.
    """
    from ai_pr_review.policy import read_trusted_repo_file

    global_path = Path(script_dir) / "config" / "suppressions.json"
    source = "workspace" if local_source == "workspace" else "base-ref"

    rules_data: list[dict[str, Any]] = []
    if global_path.is_file():
        try:
            rules_data = json.loads(global_path.read_text())
        except (json.JSONDecodeError, OSError) as exc:
            print(f"WARNING: Could not load suppressions.json: {exc}", file=sys.stderr)

    if source == "base-ref" or workspace:
        text, rel_path = read_trusted_repo_file(
            ["/".join(parts) for parts in _LOCAL_SUPPRESSIONS_CANDIDATES],
            workspace=workspace or ".", base_ref=base_ref, source=source,
        )
        if text is not None:
            where = f"{rel_path} (the base ref)" if source == "base-ref" else str(rel_path)
            try:
                local_data = json.loads(text)
            except json.JSONDecodeError as exc:
                print(f"WARNING: Could not load local suppressions from {where}: {exc}", file=sys.stderr)
            else:
                rules_data.extend(_accept_local_rules(local_data, where))
                if isinstance(local_data, list):
                    print(f"Loaded local suppressions from {where}", file=sys.stderr)

    parsed: list[SuppressionRule] = []
    for raw in rules_data:
        if not isinstance(raw, dict):
            continue
        try:
            parsed.append(_parse_rule(raw, workspace=workspace or "."))
        except (re.error, TypeError, AttributeError, ValueError) as exc:
            rule_id = str(raw.get("id", ""))[:60]
            print(
                f"WARNING: dropped suppression rule {rule_id!r}: {type(exc).__name__}. "
                "The other rules stay.",
                file=sys.stderr,
            )
    return parsed


def _accept_local_rules(local_data: Any, rel_path: str) -> list[dict[str, Any]]:
    """The local rules that narrow what they match.

    A local rule that matches every finding is a catch-all that would silence the whole
    review. ``_has_match_constraint`` defines what counts. Each dropped rule gets one
    WARNING that names its id. Catch-all rules stay valid only in the trusted global
    config shipped with the action.
    """
    if not isinstance(local_data, list):
        return []
    accepted: list[dict[str, Any]] = []
    for raw in local_data:
        if not isinstance(raw, dict):
            continue
        if _has_match_constraint(raw):
            accepted.append(raw)
            continue
        print(
            f"WARNING: dropped local suppression rule {str(raw.get('id', ''))[:60]!r} from "
            f"{rel_path}: its match would hide almost every finding (catch-all rules are not "
            "allowed in a local file).",
            file=sys.stderr,
        )
    return accepted


# Probe strings for the catch-all check in _has_match_constraint. They look like real
# finding file paths and finding texts. A narrow rule matches few or none of them.
_PROBE_FILES: tuple[str, ...] = (
    "src/app.py", "README.md", "Dockerfile", ".github/workflows/ci.yml", "lib/auth/session.go",
    "web/index.html", "k.txt", "config/settings.json", "tests/test_api.py", "docs/guide/install.md",
)
_PROBE_TEXTS: tuple[str, ...] = (
    "Remote code execution via os.system with user input",
    "AWS key committed to the repository",
    "SQL injection: query built with string concatenation",
    "Unpinned third-party action in workflow",
    "Missing error handling when the HTTP request fails",
    "Possible null dereference of user object",
    "Hardcoded password in configuration file",
    "Function is too long and hard to read",
    "CKV_AWS_20: S3 bucket allows public read access",
    "semgrep: python.lang.security.audit.eval-detected",
)


def _is_broad_regex(value: object, probes: tuple[str, ...]) -> bool:
    """True if *value* is blank or matches more than half of *probes*.

    A regex that does not compile is not broad here. ``_parse_rule`` drops that rule later.
    """
    text = str(value or "")
    if not text.strip():
        return True
    try:
        compiled = re.compile(text, re.IGNORECASE)
    except (re.error, TypeError, ValueError, OverflowError):
        return False
    hits = sum(1 for p in probes if compiled.search(p))
    return hits * 2 > len(probes)


# A local rule's line range narrows a match only when it spans fewer lines than this.
_MAX_NARROW_LINE_SPAN = 1000


def _has_match_constraint(raw: dict[str, Any]) -> bool:
    """True if a raw local rule narrows what it matches (GHSA-2p82-w46c-x48v).

    A rule counts as narrow when at least one of its match keys is a real constraint:

    - ``file``: a regex that matches at most half of ``_PROBE_FILES``.
    - ``pattern``: a regex that matches at most half of ``_PROBE_TEXTS``.
    - ``code``: a non-blank prefix.
    - ``line``: a line number above 0.
    - ``line_start`` and ``line_end`` together: a range of fewer than ``_MAX_NARROW_LINE_SPAN``
      lines. A range with one bound, or a huge range such as ``line_end: 999999999``,
      covers almost every line, so it does not count.

    So ``.``, ``.*``, ``^``, ``$``, ``.+``, ``\\S``, ``[\\s\\S]*`` and other regexes that
    match almost any text are rejected the same way an empty match is. ``line_text``
    narrows a rule but does not count on its own. A rule with no ``match`` object never
    counts. This check is defense in depth. The main control is that the local file is read
    from the base ref, so a pull request cannot add rules for itself.
    """
    match = raw.get("match")
    if not isinstance(match, dict):
        return False
    if match.get("file") and not _is_broad_regex(match.get("file"), _PROBE_FILES):
        return True
    if match.get("pattern") and not _is_broad_regex(match.get("pattern"), _PROBE_TEXTS):
        return True
    if str(match.get("code", "")).strip():
        return True
    if _safe_int(match.get("line", 0)) > 0:
        return True
    start = _safe_int(match.get("line_start", 0))
    end = _safe_int(match.get("line_end", 0))
    return start > 0 and start <= end and end - start < _MAX_NARROW_LINE_SPAN


def _safe_int(val: str | int | float | None) -> int:
    """Coerce *val* to a non-negative int; return 0 on failure."""
    try:
        return max(0, int(val or 0))
    except (TypeError, ValueError):
        return 0


def _parse_rule(raw: dict[str, Any], *, workspace: str = ".") -> SuppressionRule:
    match = raw.get("match", {})
    match_file = match.get("file", "")
    match_pattern = match.get("pattern", "")
    match_line_text = match.get("line_text", "")
    return SuppressionRule(
        id=raw.get("id", ""),
        reason=raw.get("reason", ""),
        match_file=match_file,
        match_pattern=match_pattern,
        match_line=_safe_int(match.get("line", 0)),
        match_line_start=_safe_int(match.get("line_start", 0)),
        match_line_end=_safe_int(match.get("line_end", 0)),
        match_code=str(match.get("code", "")),
        match_line_text=match_line_text,
        verify=raw.get("verify", ""),
        # Pre-compile non-empty patterns once here; _rule_matches uses them
        # directly rather than calling re.compile() on every finding×rule pair.
        _match_file_re=re.compile(match_file, re.IGNORECASE) if match_file else None,
        _match_pattern_re=re.compile(match_pattern, re.IGNORECASE) if match_pattern else None,
        _match_line_text_re=re.compile(match_line_text, re.IGNORECASE) if match_line_text else None,
        _workspace=workspace,
    )


def apply_suppressions(
    findings: list[Finding],
    rules: list[SuppressionRule],
    *,
    matched_rule_ids: list[str] | None = None,
) -> tuple[list[Finding], int]:
    """Return (kept_findings, suppressed_count).

    For rules with a verify field, confirm the version exists via the
    appropriate registry before accepting the suppression. When
    *matched_rule_ids* is given, the id of the rule that hid each suppressed
    finding is appended to it, for the notice in the review body.
    """
    kept: list[Finding] = []
    suppressed_count = 0

    for finding in findings:
        matching_rule = _find_matching_rule(finding, rules)
        if matching_rule is None:
            kept.append(finding)
            continue

        if matching_rule.verify and not _verify_version(finding, matching_rule.verify):
            # Registry unavailable or version not confirmed: keep the finding
            kept.append(finding)
            continue
        suppressed_count += 1
        if matched_rule_ids is not None:
            matched_rule_ids.append(matching_rule.id)

    return kept, suppressed_count


def _find_matching_rule(
    finding: Finding,
    rules: list[SuppressionRule],
) -> SuppressionRule | None:
    for rule in rules:
        if not _rule_matches(finding, rule):
            continue
        return rule
    return None


def _rule_matches(finding: Finding, rule: SuppressionRule) -> bool:
    if rule.match_file:
        # Use the pre-compiled pattern when available (populated by _parse_rule);
        # fall back to compiling on the fly for rules constructed directly in tests.
        file_pat = rule._match_file_re or re.compile(rule.match_file, re.IGNORECASE)
        if not file_pat.search(finding.file or ""):
            return False
    if rule.match_pattern:
        text_pat = rule._match_pattern_re or re.compile(rule.match_pattern, re.IGNORECASE)
        combined = f"{finding.finding} {finding.remediation}"
        if not text_pat.search(combined):
            return False
    if rule.match_line > 0 and finding.line != rule.match_line:
        return False
    # Line-range check (match_line_start / match_line_end)
    if rule.match_line_start > 0 or rule.match_line_end > 0:
        # An unanchored finding (no line number) cannot be placed in any window
        if finding.line is None:
            return False
        # Misconfigured rule (start > end): treat as no-match
        if (
            rule.match_line_start > 0
            and rule.match_line_end > 0
            and rule.match_line_start > rule.match_line_end
        ):
            return False
        # Use the finding's full span: start_line..line (single-line if no start_line)
        f_start = finding.start_line if finding.start_line is not None else finding.line
        f_end = finding.line
        # Rule window: [line_start or 1, line_end or +inf]
        r_start = rule.match_line_start if rule.match_line_start > 0 else 1
        r_end: int | float = rule.match_line_end if rule.match_line_end > 0 else float("inf")
        # Overlap: finding span overlaps rule window
        if f_end < r_start or f_start > r_end:
            return False
    if rule.match_code and not finding.finding.startswith(rule.match_code):
        return False
    if rule.match_line_text:
        if finding.line is None:
            return False
        line_pat = rule._match_line_text_re or re.compile(rule.match_line_text, re.IGNORECASE)
        line_text = _line_at(rule._workspace, finding.file, finding.line)
        if line_text is None or not line_pat.search(line_text):
            return False
    return True


_LINE_TEXT_MAX_BYTES = 1_048_576


def _line_at(workspace: str, rel_path: str, line_no: int) -> str | None:
    """Text of line *line_no* (1-based) of *rel_path* in the checkout, or None.

    Reads only a regular file inside *workspace*: no absolute path, no ``..``,
    and no symlink that leads outside. A file over 1 MiB, a missing file, or a
    line past the end gives None, so the rule does not match.
    """
    if not rel_path or line_no < 1 or Path(rel_path).is_absolute() or ".." in Path(rel_path).parts:
        return None
    try:
        root = Path(workspace or ".").resolve()
        target = (root / rel_path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return None
        if target.stat().st_size > _LINE_TEXT_MAX_BYTES:
            return None
        with target.open(encoding="utf-8", errors="replace") as fh:
            for i, text in enumerate(fh, start=1):
                if i == line_no:
                    return text.rstrip("\r\n")
    except OSError:
        return None
    return None


# verify_type -> the *name* of the module-level handler function (looked up
# via globals() at call time, not stored as a direct callable reference).
# This indirection is deliberate: tests patch handlers as e.g.
# "ai_pr_review.findings.suppress._verify_github_release", which replaces
# the module attribute. A dict built at import time with direct function
# references would keep pointing at the pre-patch function; resolving the
# name through globals() on every call picks up the patched version, same as
# calling the function by its bare name would.
#
# #796 (F3): config/suppressions.json shipped "github-release" and
# "go-module" while this dispatch only ever recognized "github-releases" and
# "go", so those two rules could never fire. The config is now normalized to
# the code's spelling; the old spellings stay mapped here to the same
# handler so a downstream consumer who copied the old shipped config into a
# repo-level suppressions.json override does not silently lose the rule.
_VERIFY_HANDLERS: dict[str, str] = {
    "github-releases": "_verify_github_release",
    "github-release": "_verify_github_release",
    "npm": "_verify_npm",
    "pypi": "_verify_pypi",
    "go": "_verify_go",
    "go-module": "_verify_go",
    "cargo": "_verify_cargo",
    "docker-hub": "_verify_docker_hub",
}


def _verify_version(finding: Finding, verify_type: str) -> bool:
    """Confirm the version referenced in the finding exists in its registry.

    Returns True if confirmed (suppress), False if unconfirmed (keep).
    """
    text = f"{finding.finding} {finding.remediation}"
    try:
        handler_name = _VERIFY_HANDLERS.get(verify_type)
        if handler_name is not None:
            handler: Callable[[str], bool] = globals()[handler_name]
            return handler(text)
        # Silent-failure review finding (Medium, #796 follow-up): falling
        # through here means verify_type named something no registered
        # verifier handles (a typo, or a removed verifier like the old
        # "ruby-org" — see docs/suppression.md). That used to return False
        # with zero diagnostic, identical in outward behavior to "confirmed
        # unconfirmed, keeping the finding" — a rule that can never suppress
        # anything looks the same as one that fires correctly and finds
        # nothing. Warn once so a stale or misspelled verify type in a
        # repo-level suppressions.json override is visible.
        print(
            f"WARNING: suppression rule uses unrecognized verify type {verify_type!r}; "
            "no registered verifier handles it, so this rule can never suppress a "
            "finding. Keeping finding.",
            file=sys.stderr,
        )
    except Exception as exc:  # noqa: BLE001
        print(
            f"WARNING: suppression verify ({verify_type}) error ({type(exc).__name__}: {exc!r}); keeping finding.",
            file=sys.stderr,
        )
    return False


def _get(url: str) -> httpx.Response:
    with httpx.Client(timeout=_HTTP_TIMEOUT, follow_redirects=True) as client:
        for attempt in range(_MAX_RETRIES + 1):
            try:
                return client.get(url)
            except httpx.TransportError:
                if attempt == _MAX_RETRIES:
                    raise
    raise RuntimeError("unreachable")


def _verify_github_release(text: str) -> bool:
    m = re.search(r"([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)@(v?[0-9][0-9a-zA-Z._-]*)", text)
    if not m:
        return False
    repo, tag = m.group(1), m.group(2)
    resp = _get(f"https://api.github.com/repos/{repo}/releases/tags/{tag}")
    if resp.status_code == 200:
        print("  Confirmed tag/release exists — suppressing finding.", file=sys.stderr)
        return True
    print(
        f"  WARNING: tag {tag} not found for {repo}; keeping finding.",
        file=sys.stderr,
    )
    return False


def _verify_npm(text: str) -> bool:
    m = re.search(r"@?([a-zA-Z0-9._-]+(?:/[a-zA-Z0-9._-]+)?)@([0-9][0-9a-zA-Z._-]*)", text)
    if not m:
        return False
    pkg, ver = m.group(1), m.group(2)
    resp = _get(f"https://registry.npmjs.org/{pkg}/{ver}")
    return resp.status_code == 200


def _verify_pypi(text: str) -> bool:
    m = re.search(r"([a-zA-Z0-9_.-]+)==([0-9][0-9a-zA-Z._-]*)", text)
    if not m:
        return False
    pkg, ver = m.group(1), m.group(2)
    resp = _get(f"https://pypi.org/pypi/{pkg}/{ver}/json")
    return resp.status_code == 200


def _verify_go(text: str) -> bool:
    m = re.search(r"([a-zA-Z0-9._/-]+)@(v[0-9][0-9a-zA-Z._-]*)", text)
    if not m:
        return False
    mod, ver = m.group(1), m.group(2)
    resp = _get(f"https://proxy.golang.org/{mod}/@v/{ver}.info")
    return resp.status_code == 200


def _verify_cargo(text: str) -> bool:
    m = re.search(r"([a-zA-Z0-9_-]+)\s+([0-9][0-9a-zA-Z._-]*)", text)
    if not m:
        return False
    crate, ver = m.group(1), m.group(2)
    resp = _get(f"https://crates.io/api/v1/crates/{crate}/{ver}")
    return resp.status_code == 200


def _verify_docker_hub(text: str) -> bool:
    # Require an explicit tag (image:tag or org/image:tag) to avoid false matches.
    m = re.search(
        r"([a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)?):([a-zA-Z0-9._-]+)", text
    )
    if not m:
        print(
            f"WARNING: docker-hub suppression verify: no 'image:tag' pattern found in finding text "
            f"({text[:120]!r}); suppression rule will not be applied. "
            "Add an explicit tag to the suppression rule.",
            file=sys.stderr,
        )
        return False
    image, tag = m.group(1), m.group(2)
    parts = image.split("/")
    if len(parts) == 1:
        url = f"https://hub.docker.com/v2/repositories/library/{parts[0]}/tags/{tag}/"
    else:
        url = f"https://hub.docker.com/v2/repositories/{image}/tags/{tag}/"
    resp = _get(url)
    return resp.status_code == 200
