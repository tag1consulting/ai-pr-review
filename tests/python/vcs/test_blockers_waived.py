"""Author waivers in `collect_prior_blockers` and `PriorBlockers` (decisions 3, 7, 9)."""

from __future__ import annotations

from ai_pr_review.vcs._blockers import (
    PriorBlocker,
    PriorBlockers,
    WaivedBlocker,
    collect_prior_blockers,
)
from ai_pr_review.vcs._waivers import Waiver

FP = "code-reviewer|api.py|10|abc123456789"
FP2 = "code-reviewer|api.py|20|def123456789"
SHA = "a" * 40


def _waiver(fp: str = FP, command: str = "false-positive", fid: int = 4) -> Waiver:
    return Waiver(fingerprint=fp, actor="bob", command=command, severity="High",
                  reason="not a real issue" if command != "fixed" else "", sha=SHA if command == "fixed" else "",
                  finding_id=fid)


def _collect(verdicts: dict[str, str], waivers: dict[str, Waiver] | None, out: list[WaivedBlocker] | None):
    return collect_prior_blockers(
        thread_items=[("High", 4, [FP], "api.py:10"), ("Critical", 5, [FP2], "api.py:20")],
        verdicts=verdicts, id_map={FP: 4, FP2: 5}, waivers=waivers, waived_out=out,
    )


def test_a_waived_finding_goes_to_waived_and_is_not_a_blocker() -> None:
    out: list[WaivedBlocker] = []
    blockers = _collect({}, {FP: _waiver()}, out)
    assert [b.finding_id for b in blockers] == [5]  # the other finding still blocks
    assert [(w.blocker.finding_id, w.waiver.actor) for w in out] == [(4, "bob")]


def test_without_a_waived_list_the_waiver_is_ignored_and_the_finding_still_blocks() -> None:
    """A caller that does not know about waivers fails safe: the finding stays a blocker."""
    assert [b.finding_id for b in _collect({}, {FP: _waiver()}, None)] == [5, 4]  # worst first
    assert [b.finding_id for b in _collect({}, None, None)] == [5, 4]


def test_an_independent_verdict_clears_the_finding_and_the_waiver_no_longer_matters() -> None:
    out: list[WaivedBlocker] = []
    blockers = _collect({FP: "dismissed"}, {FP: _waiver()}, out)
    assert [b.finding_id for b in blockers] == [5] and out == []


def test_a_waiver_for_another_finding_does_not_clear_this_one() -> None:
    out: list[WaivedBlocker] = []
    assert [b.finding_id for b in _collect({}, {"other|x.py|1|zzz": _waiver("other|x.py|1|zzz")}, out)] == [5, 4]
    assert out == []


def _prior(command: str = "false-positive") -> PriorBlockers:
    waiver = _waiver(command=command)
    blocker = PriorBlocker(severity="High", finding_id=4, fingerprint=FP, location="api.py:10", path="api.py", line=10)
    other = PriorBlocker(severity="Critical", finding_id=5, fingerprint=FP2)
    return PriorBlockers(blockers=(other,), waived=(WaivedBlocker(blocker, waiver),), honored_waivers={FP: waiver})


def test_the_waiver_labels_name_every_waiver_in_force() -> None:
    assert _prior().waiver_labels() == ("F4",)
    assert PriorBlockers().waiver_labels() == ()


def test_a_fixed_waiver_is_dropped_and_the_finding_blocks_again_when_it_recurs() -> None:
    back = _prior("fixed").without_recurred_fixed([FP])
    assert [b.finding_id for b in back.blockers] == [5, 4]  # worst first, so the Critical one leads
    assert back.waived == () and back.honored_waivers == {} and back.waiver_labels() == ()


def test_a_fixed_waiver_stays_when_the_finding_does_not_recur() -> None:
    prior = _prior("fixed")
    assert prior.without_recurred_fixed(["something|else|1|x"]) is prior


def test_the_other_waivers_keep_suppressing_when_the_finding_recurs() -> None:
    for command in ("dismiss", "false-positive", "wont-fix"):
        prior = _prior(command)
        assert prior.without_recurred_fixed([FP]) is prior


def test_a_waiver_does_not_make_the_state_unknown_or_block_approval_by_itself() -> None:
    only_waived = PriorBlockers(waived=_prior().waived, honored_waivers=_prior().honored_waivers)
    assert only_waived.blocks_approval is False and only_waived.labels() == ()


def test_a_waiver_lapses_when_the_finding_is_now_more_severe() -> None:
    fp = FP
    for recorded, now, honored in (("High", "Critical", False), ("Critical", "High", True),
                                   ("High", "High", True), ("", "High", False)):
        waived: list = []
        result = collect_prior_blockers(
            thread_items=[(now, 4, [fp], "api.py:10")],
            verdicts={}, id_map={fp: 4},
            waivers={fp: Waiver(fingerprint=fp, actor="a", command="dismiss", severity=recorded)},
            waived_out=waived,
        )
        assert bool(waived) is honored, (recorded, now)
        assert bool(result) is not honored, (recorded, now)
