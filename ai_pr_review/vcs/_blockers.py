"""Earlier blocking findings that are still open on a PR (GHSA-r6qw-75pj-xmjm).

An incremental run reviews only the newest commits. A High or Critical
finding from an earlier run must still block APPROVE, and still drive the
`AI_FAIL_ON_FINDINGS` exit code, until it is cleared. On GitHub only a
verdict clears it (`dismiss`, `false-positive`, `wont-fix` or `fixed`). On
Bitbucket a verdict clears it when `AI_BITBUCKET_VERDICTS=true`. With the
default `false`, a full review that covers the file and reports nothing in it
clears it (`drop_rereviewed`). GitLab has no verdict system, so there an
unresolved bot discussion is what counts as open, and a finding that only the
summary lists keeps blocking.

This module holds the provider-neutral parts:

- `PriorBlocker` and `PriorBlockers`, the result of
  `VcsProvider.prior_blocking_findings()`. `PriorBlockers.known=False` means
  the provider could not read its earlier state. Callers must then block
  APPROVE (fail closed).
- `scan_body` reads the blocking findings that a bot-authored body lists,
  as body bullets or in the notice that `render_notice` writes.
- `collect_prior_blockers` joins the sources and drops each finding that
  has a clearing verdict.
- `StaleScope` tells `resolve_stale` which lines the current run
  re-evaluated.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Final

from ai_pr_review.vcs._body import sanitize_bullet_text
from ai_pr_review.vcs._waivers import Waiver
from ai_pr_review.vcs.marker import BLOCKERS_SENTINEL

BLOCKING_SEVERITIES: frozenset[str] = frozenset({"Critical", "High"})
# "recurred" is a tombstone that cancels an earlier "fixed", so it does not clear.
CLEARING_VERDICTS: frozenset[str] = frozenset({"dismissed", "fixed"})

# The review-body line that says an APPROVE was withheld because changed text files
# showed no hunks (GHSA-7qgj-qpm8-2hfc). The slash approve step reads it back.
UNREVIEWED_NOTICE_PREFIX: Final[str] = "> Not approved: "
UNREVIEWED_NOTICE_MARK: Final[str] = "changed text file(s) showed no changes in the reviewed diff"

NOTICE_PREFIX = "**Earlier blocking findings are still open:**"
# Bitbucket's `post_findings` finds an unknown run by matching this text in the
# `usage_warning` string, so a wording change changes what it carries forward.
# `test_the_unknown_notice_wording_is_pinned` fails when the text changes.
UNKNOWN_NOTICE = (
    "**Earlier findings could not be read.** This review does not approve. "
    "A later run approves again when it can read them."
)

_SEVERITY_TOKEN_RE = re.compile(r"\*\*\[(Critical|High|Medium|Low)\]\*\*")
_ID_TOKEN_RE = re.compile(r"\*\*\[F(\d+)\]\*\*")
_NOTICE_ITEM_RE = re.compile(r"\bF(\d+) \((Critical|High)\)")
_RANK = {"Critical": 0, "High": 1}


@dataclass(frozen=True)
class PriorBlocker:
    """One earlier High or Critical bot finding with no clearing verdict."""

    severity: str
    finding_id: int | None = None
    fingerprint: str | None = None
    location: str = ""
    # Parsed from the fingerprint when it names one. A blocker with no path
    # and line can only be cleared by a verdict.
    path: str = ""
    line: int | None = None

    @property
    def label(self) -> str:
        """`F<n>` when the finding has an id, else its `path:line`."""
        if self.finding_id is not None:
            return f"F{self.finding_id}"
        if self.location:
            # A path comes from the PR, so keep it inside one code span.
            safe = sanitize_bullet_text(self.location.replace("`", "'"))
            return f"`{safe}`"
        return "an earlier finding"


@dataclass(frozen=True)
class WaivedBlocker:
    """An earlier High or Critical finding that an author waiver covers (opt-in, see `_waivers`)."""

    blocker: PriorBlocker
    waiver: Waiver


@dataclass(frozen=True)
class PriorBlockers:
    """What `VcsProvider.prior_blocking_findings()` returns.

    `known=False`: the provider could not read its earlier state. This
    blocks APPROVE the same way an open blocker does. `hint` is one
    provider-specific sentence that says how to clear a blocker.
    """

    blockers: tuple[PriorBlocker, ...] = ()
    known: bool = True
    hint: str = ""
    # True when no verdict command exists (Bitbucket with `AI_BITBUCKET_VERDICTS`
    # off): a blocker clears when the current run re-reviewed its file and
    # line and did not report it again. See `drop_rereviewed`.
    clears_on_rereview: bool = False
    # Author waivers (`AI_AUTHOR_VERDICT_ROLE`). `honored_waivers` is every waiver in force this
    # run, by fingerprint. `waived` is the subset that covers an earlier High or Critical finding.
    # A waiver in force never lets the bot approve (`classify_review_outcome(prior_waived=...)`).
    waived: tuple[WaivedBlocker, ...] = ()
    honored_waivers: Mapping[str, Waiver] = field(default_factory=dict)

    @classmethod
    def unknown(cls) -> PriorBlockers:
        return cls(known=False)

    @property
    def blocks_approval(self) -> bool:
        return not self.known or bool(self.blockers)

    def waiver_labels(self) -> tuple[str, ...]:
        """Input for `classify_review_outcome(prior_waived=...)`: one label per waiver in force."""
        return tuple(sorted(w.label for w in self.honored_waivers.values()))

    def without_recurred_fixed(self, current_fingerprints: Iterable[str]) -> PriorBlockers:
        """Drop each `fixed` waiver whose finding is reported again unchanged this run.

        A `fixed` waiver claims the code was changed. If the same finding comes back, the claim was
        wrong, so the waiver stops counting and the finding blocks again (decision 9). A waiver for
        `dismiss`, `false-positive` or `wont-fix` says the finding does not apply, so it stays.
        """
        current = set(current_fingerprints)

        def recurred(w: Waiver) -> bool:
            return w.is_fixed_claim and w.fingerprint in current

        if not any(recurred(w) for w in self.honored_waivers.values()):
            return self
        return self._release(recurred)

    def without_waivers(self) -> PriorBlockers:
        """Drop every waiver, so each waived blocker blocks again.

        Used when waiver matching fails. The failure path must not keep a waiver that the run
        could not check, so the gate and the approval both fall back to the unwaived state.
        """
        return self._release(lambda w: True)

    def _release(self, released: Callable[[Waiver], bool]) -> PriorBlockers:
        back = tuple(wb.blocker for wb in self.waived if released(wb.waiver))
        return replace(
            self,
            blockers=tuple(sorted(
                (*self.blockers, *back),
                key=lambda b: (_RANK.get(b.severity, 9),
                               b.finding_id if b.finding_id is not None else 1 << 30, b.location),
            )),
            waived=tuple(wb for wb in self.waived if not released(wb.waiver)),
            honored_waivers={fp: w for fp, w in self.honored_waivers.items() if not released(w)},
        )

    def labels(self) -> tuple[str, ...] | None:
        """Input for `classify_review_outcome(prior_blockers=...)`.

        `None` when the state is unknown, so the classifier fails closed.
        """
        if not self.known:
            return None
        return tuple(b.label for b in self.blockers)


def render_notice(prior: PriorBlockers) -> str:
    """The body line that names the earlier blocking findings.

    Empty when nothing blocks. `scan_body` reads the `F<n> (<severity>)`
    items back, so a later run still sees a blocker after the body that
    first listed it was replaced.
    """
    if not prior.known:
        return UNKNOWN_NOTICE
    if not prior.blockers and not prior.waived:
        return ""
    # A waived blocker stays in the scannable list. If its waiver lapses (setting off, role lost,
    # actor no longer the author), the next run reads it back as a blocker again.
    listed = [*prior.blockers, *(wb.blocker for wb in prior.waived)]
    items = ", ".join(f"{b.label} ({b.severity})" for b in listed)
    text = f"{NOTICE_PREFIX} {items}. This review does not approve until each one is cleared."
    if prior.waived:
        waived_ids = ", ".join(wb.blocker.label for wb in prior.waived)
        text += f" The pull request author waived {waived_ids}, which counts as cleared for the check but never for approval."
    if prior.hint:
        text += f" {prior.hint}"
    return text


def scan_body(body: str) -> list[tuple[int, str]]:
    """Return `(finding_id, severity)` for each blocking finding a body lists.

    Reads two shapes, both written by this bot:

    - a body bullet (`- ... **[Critical]** **[F3]** ...`). Only the first
      severity token and the first id token on the line count, because the
      bot writes those before any finding text.
    - the notice line from `render_notice`.

    The caller must pass only bodies the bot wrote. A forged token in
    finding text can only add a blocker, never remove one.
    """
    found: list[tuple[int, str]] = []
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith(NOTICE_PREFIX):
            for m in _NOTICE_ITEM_RE.finditer(line):
                found.append((int(m.group(1)), m.group(2)))
            continue
        if not line.startswith("- "):
            continue
        sev = _SEVERITY_TOKEN_RE.search(line)
        fid = _ID_TOKEN_RE.search(line)
        if sev and fid and sev.group(1) in BLOCKING_SEVERITIES and sev.start() < fid.start():
            found.append((int(fid.group(1)), sev.group(1)))
    return found


@dataclass
class _Candidate:
    severity: str
    finding_id: int | None
    fingerprints: set[str] = field(default_factory=set)
    location: str = ""


def _worse(a: str, b: str) -> str:
    return a if _RANK.get(a, 9) <= _RANK.get(b, 9) else b


def collect_prior_blockers(
    *,
    body_items: Iterable[tuple[int, str]] = (),
    fingerprint_items: Iterable[tuple[str, str]] = (),
    thread_items: Iterable[tuple[str, int | None, Sequence[str | None], str]] = (),
    verdicts: Mapping[str, str],
    id_map: Mapping[str, int],
    waivers: Mapping[str, Waiver] | None = None,
    waived_out: list[WaivedBlocker] | None = None,
) -> tuple[PriorBlocker, ...]:
    """Join every source into one list and drop the cleared findings.

    - `body_items`: `(finding_id, severity)` from `scan_body`.
    - `fingerprint_items`: `(fingerprint, severity)`, for example from the
      GitHub headline-map marker.
    - `thread_items`: `(severity, finding_id, fingerprints, location)` for
      each bot-owned thread or discussion.

    `id_map` maps fingerprint to F-id across every prior body. A finding is
    cleared when any fingerprint it is known by has a verdict in
    `CLEARING_VERDICTS`. Findings below High are ignored. The result is
    sorted worst first, then by id.

    `waivers` holds the author waivers that are in force. A verdict is checked first, so an
    independent verdict from another user clears a finding for good and its waiver no longer
    matters. A finding with a waiver and no verdict is not returned as a blocker. It goes to
    `waived_out` instead, when the caller passes a list.
    """
    from ai_pr_review.vcs._canonical import fingerprint_location

    fp_for_id: dict[int, str] = {}
    for fp, fid in id_map.items():
        fp_for_id.setdefault(fid, fp)

    by_id: dict[int, _Candidate] = {}
    by_fp: dict[str, _Candidate] = {}
    other: list[_Candidate] = []

    def _add(sev: str, fid: int | None, fps: Iterable[str | None], location: str = "") -> None:
        if sev not in BLOCKING_SEVERITIES:
            return
        fp_set = {fp for fp in fps if fp}
        if fid is None:
            fid = next((id_map[fp] for fp in sorted(fp_set) if fp in id_map), None)
        if fid is not None and fid in fp_for_id:
            fp_set.add(fp_for_id[fid])
        if fid is not None:
            cand = by_id.get(fid)
            if cand is None:
                cand = by_id[fid] = _Candidate(sev, fid)
        elif fp_set:
            key = sorted(fp_set)[0]
            cand = by_fp.get(key)
            if cand is None:
                cand = by_fp[key] = _Candidate(sev, None)
        else:
            cand = _Candidate(sev, None)
            other.append(cand)
        cand.severity = _worse(cand.severity, sev)
        cand.fingerprints |= fp_set
        if location and not cand.location:
            cand.location = location

    for body_id, body_sev in body_items:
        _add(body_sev, body_id, ())
    for item_fp, item_sev in fingerprint_items:
        _add(item_sev, None, (item_fp,))
    for t_sev, t_id, t_fps, t_location in thread_items:
        _add(t_sev, t_id, t_fps, t_location)

    # A fingerprint-only entry can be an older name of a finding that has an
    # id now (a thread comment re-rendered with a new fingerprint keeps the
    # old one in its prior fingerprints). Fold it in, so one verdict clears both.
    unmatched: list[_Candidate] = []
    for cand in by_fp.values():
        owner = next(
            (c for c in by_id.values() if c.fingerprints & cand.fingerprints), None
        )
        if owner is None:
            unmatched.append(cand)
        else:
            owner.severity = _worse(owner.severity, cand.severity)
            owner.fingerprints |= cand.fingerprints

    result: list[PriorBlocker] = []
    for cand in [*by_id.values(), *unmatched, *other]:
        if any(verdicts.get(fp) in CLEARING_VERDICTS for fp in cand.fingerprints):
            continue
        waiver = next((waivers[fp] for fp in sorted(cand.fingerprints) if waivers and fp in waivers), None)
        # A waiver covers the severity it was recorded at. A finding that is now worse needs a
        # new decision, and an unknown recorded severity fails closed.
        if waiver is not None and _RANK.get(cand.severity, 9) < _RANK.get(waiver.severity, 9):
            waiver = None
        first_fp = sorted(cand.fingerprints)[0] if cand.fingerprints else None
        location = cand.location
        # Path and line only when every fingerprint of the finding agrees. An
        # older name of the finding may point at another line, and then no
        # re-review can say the finding is gone.
        spots = {fingerprint_location(fp) for fp in cand.fingerprints}
        path, line = next(iter(spots)) if len(spots) == 1 else ("", None)
        if not location and first_fp:
            location = f"{path}:{line}" if path and line is not None else path
        blocker = PriorBlocker(
            severity=cand.severity, finding_id=cand.finding_id,
            fingerprint=first_fp, location=location, path=path, line=line,
        )
        if waiver is not None and waived_out is not None:
            waived_out.append(WaivedBlocker(blocker=blocker, waiver=waiver))
            continue
        result.append(blocker)
    result.sort(key=lambda b: (
        _RANK.get(b.severity, 9),
        b.finding_id if b.finding_id is not None else 1 << 30,
        b.location,
    ))
    return tuple(result)


def drop_rereviewed(
    prior: PriorBlockers,
    scope: StaleScope,
    current: Iterable[tuple[str, int]],
) -> PriorBlockers:
    """Drop each blocker that a full review re-reviewed and did not report again.

    Only for a provider with `clears_on_rereview`, and only when `scope.full`
    is true. An incremental run never clears a blocker: the stored line comes
    from an earlier commit and is not mapped through later diffs, so an added
    line with the same number can be unrelated code.

    A blocker clears when its file is in the reviewed diff and no `current`
    finding is in that file. The stored line comes from an earlier commit and
    later edits can move the code, so a nearby line number does not say that the
    finding is gone. Any finding in the same file keeps the blocker. The caller
    passes every finding before the confidence, suppression and judge steps.
    A blocker with no single path and line stays, and so does an unknown state.
    The model can miss a real finding on a re-review. That is the cost of having
    no verdict command, and `docs/bitbucket-setup.md` says so.

    The sentinel (`BLOCKERS_SENTINEL`, finding id 0) is different. It stands for
    entries that the marker could not hold or could not read. A full run with a
    known state drops it only for a provider with `clears_on_rereview`, because
    only there does a full run re-derive blockers by re-reviewing files. With
    verdicts on, it stays until a maintainer recovers the state by hand. If the
    entries overflow the marker again, `build_blockers_marker` adds it back.
    """
    if prior.known and prior.clears_on_rereview and scope.full and any(b.finding_id == BLOCKERS_SENTINEL[0] for b in prior.blockers):
        prior = replace(
            prior, blockers=tuple(b for b in prior.blockers if b.finding_id != BLOCKERS_SENTINEL[0]),
        )
    if not prior.known or not prior.clears_on_rereview or not prior.blockers:
        return prior
    if not scope.full:
        return prior
    reported = list(current)
    kept: list[PriorBlocker] = []
    for b in prior.blockers:
        if not b.path or b.line is None or b.path not in scope.files:
            kept.append(b)
            continue
        if any(f == b.path for f, _n in reported):
            kept.append(b)
    return replace(prior, blockers=tuple(kept))


@dataclass(frozen=True)
class StaleScope:
    """What the current run re-evaluated, for `resolve_stale`.

    `full=True`: the run reviewed the whole PR diff, so a bot thread whose
    finding did not come back may be resolved. `full=False` (incremental):
    only a thread on a line this diff changed may be resolved. A thread
    whose line no longer exists (outdated) counts as changed when its file
    is in this diff.
    """

    full: bool
    added_lines: frozenset[tuple[str, int]] = frozenset()
    files: frozenset[str] = frozenset()

    @classmethod
    def from_diff(cls, diff_text: str, *, full: bool) -> StaleScope:
        from ai_pr_review.diff.parse import parse_diff

        added: set[tuple[str, int]] = set()
        files: set[str] = set()
        for fd in parse_diff(diff_text):
            changed = False
            for hunk in fd.hunks:
                for row in hunk.rows:
                    if row.marker == "+" and fd.new_path and row.new_no is not None:
                        added.add((fd.new_path, row.new_no))
                        changed = True
                    elif row.marker == "-":
                        changed = True
            if changed or not fd.hunks:
                files.update(p for p in (fd.old_path, fd.new_path) if p)
        return cls(full=full, added_lines=frozenset(added), files=frozenset(files))

    def touches(self, path: str, lines: Iterable[int], *, outdated: bool) -> bool:
        if self.full:
            return True
        if path not in self.files:
            return False
        if outdated:
            return True
        return any((path, line) in self.added_lines for line in lines)
