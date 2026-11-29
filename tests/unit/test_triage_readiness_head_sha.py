"""High-risk merge readiness counts one ruling per (story, head) and compares like with like.

A story that stays held is ruled on again at every CI state change, so one
story could contribute many results. A ruling made on one commit is not
answered by a human merge of another. Records with no ``head_sha`` are history
and are scored exactly as before.
"""

from __future__ import annotations

from pipeline import triage_readiness as tr

_CLASS = "high_risk_merge"
_STORY = "HRM-HEAD1"


def _ruling(n: int, ruling: str = "park", head_sha: str | None = "aaa", story: str = _STORY) -> dict:
    record = {
        "question": "high-risk merge adjudication",
        "story_key": story,
        "ruling": ruling,
        "decided_by": "overlord",
        "decided_at": f"2026-11-28T10:{n:02d}:00+00:00",
    }
    if head_sha is not None:
        record["head_sha"] = head_sha
    return record


def _human(ruling: dict, head_sha: str | None = None, action: str = "merge_held") -> dict:
    record = {
        "question": "human resolution",
        "story_key": ruling["story_key"],
        "ruling_ref": ruling["decided_at"],
        "ruling_action": ruling["ruling"],
        "park_class": _CLASS,
        "human_action": action,
    }
    if head_sha is not None:
        record["head_sha"] = head_sha
    return record


def _report(decisions: list[dict]) -> dict:
    return tr.readiness(decisions)[_CLASS]


def test_three_parks_on_one_head_and_a_merge_at_that_head_count_one_false_park():
    rulings = [_ruling(n) for n in range(3)]
    report = _report([*rulings, _human(rulings[-1], "aaa")])

    assert (report["shadow_count"], report["paired_count"], report["false_park"]) == (1, 1, 1)


def test_the_latest_ruling_in_a_group_is_the_one_counted():
    first, last = _ruling(0, "proceed"), _ruling(1, "park")
    report = _report([first, last, _human(first, "aaa"), _human(last, "aaa")])

    assert (report["paired_count"], report["false_park"], report["agree"]) == (1, 1, 0)


def test_rulings_on_different_heads_count_separately():
    report = _report([_ruling(0, head_sha="aaa"), _ruling(1, head_sha="bbb")])

    assert report["shadow_count"] == 2


def test_the_same_head_on_different_stories_is_not_grouped():
    report = _report([_ruling(0, story="A"), _ruling(1, story="B")])

    assert report["shadow_count"] == 2


def test_a_park_on_one_head_and_a_merge_at_another_is_superseded():
    ruling = _ruling(0, "park", "aaa")
    report = _report([ruling, _human(ruling, "bbb")])

    assert report["superseded"] == 1
    assert (report["paired_count"], report["false_park"], report["agree"]) == (0, 0, 0)
    assert report["false_park_rate"] is None


def test_a_superseded_pair_leaves_the_rate_unchanged():
    kept = _ruling(0, "park", "aaa", story="K")
    moved = _ruling(1, "park", "aaa", story="M")
    report = _report([kept, _human(kept, "aaa"), moved, _human(moved, "bbb")])

    assert (report["paired_count"], report["false_park"], report["superseded"]) == (1, 1, 1)
    assert report["false_park_rate"] == 1.0


def test_a_proceed_and_a_merge_at_the_same_head_agree():
    ruling = _ruling(0, "proceed", "aaa")
    report = _report([ruling, _human(ruling, "aaa")])

    assert (report["agree"], report["superseded"], report["false_proceed"]) == (1, 0, 0)


def test_a_proceed_and_a_merge_at_another_head_is_superseded():
    ruling = _ruling(0, "proceed", "aaa")
    report = _report([ruling, _human(ruling, "bbb", action="merge_held")])

    assert (report["superseded"], report["paired_count"], report["false_proceed"]) == (1, 0, 0)


def test_empty_or_missing_head_on_either_side_scores_as_before():
    for ruling_head, human_head in [("", "bbb"), ("aaa", ""), ("", ""), (None, "bbb"), ("aaa", None)]:
        ruling = _ruling(0, "park", ruling_head)
        report = _report([ruling, _human(ruling, human_head)])

        assert report["superseded"] == 0
        assert (report["paired_count"], report["false_park"]) == (1, 1)


def test_rulings_without_a_head_are_not_deduplicated():
    rulings = [_ruling(n, head_sha=None) for n in range(3)]
    report = _report([*rulings, *(_human(r) for r in rulings)])

    assert (report["shadow_count"], report["paired_count"], report["false_park"]) == (3, 3, 3)


def test_empty_head_rulings_are_not_deduplicated():
    report = _report([_ruling(n, head_sha="") for n in range(2)])

    assert report["shadow_count"] == 2


def test_other_classes_do_not_gain_a_superseded_outcome_from_head_sha():
    ruling = {
        "question": "failure triage",
        "story_key": "S",
        "park_class": "own_test_failure",
        "action": "park",
        "decided_at": "2026-11-28T10:00:00+00:00",
        "head_sha": "aaa",
    }
    human = {**_human(_ruling(0)), "story_key": "S", "ruling_ref": ruling["decided_at"],
             "human_action": "park", "head_sha": "bbb"}
    report = tr.readiness([ruling, human])["own_test_failure"]

    assert (report["superseded"], report["paired_count"]) == (0, 1)


def test_inferred_superseded_pairing_is_counted_apart_and_never_paired():
    ruling = _ruling(0, "park", "aaa")
    human = {**_human(ruling, "bbb"), "inferred": True}

    off = tr.readiness([ruling, human])[_CLASS]
    on = tr.readiness([ruling, human], include_inferred=True)[_CLASS]

    assert (off["superseded_inferred"], off["superseded"], off["paired_inferred"]) == (1, 0, 0)
    assert (on["superseded_inferred"], on["superseded"], on["paired_count"]) == (1, 1, 0)
