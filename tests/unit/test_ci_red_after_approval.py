"""An approved, held merge whose CI fails becomes a CI-failed park triage can act on."""

from __future__ import annotations

import copy
from datetime import UTC, datetime

import pytest

import pipeline.server  # noqa: F401
from pipeline import ci as ci_mod
from pipeline import ci_red_after_approval as cra
from pipeline import merge_readjudication as readj
from pipeline import triage as triage_mod
from pipeline import triage_scope_actions
from pipeline.triage_park_classes import classify_park

HOLD = "high risk held for human review"
FAIL = {"state": "fail", "error": "lint: failure; unit: failure\n\nFAILED tests/unit/test_a.py::test_x - boom"}
PASS = {"state": "pass", "error": ""}
PENDING = {"state": "pending", "error": ""}


def _story(**extra):
    story = {
        "status": "parked",
        "parked_reason": HOLD,
        "review_verdict": "APPROVE",
        "pr_url": "https://example.test/pr/1",
        "merge_park_evidence": {"pr_checks": PENDING},
        "merge_parked_at": datetime.now(UTC).isoformat(),
    }
    story.update(extra)
    return story


class Harness:
    def __init__(self, monkeypatch, result):
        self.result = result
        self.polls = 0
        self.notes = []

        def fake_once(branch, *, sha, settings=None):
            self.polls += 1
            if isinstance(self.result, Exception):
                raise self.result
            return copy.deepcopy(self.result)

        monkeypatch.setattr(ci_mod, "_ci_status_once", fake_once)
        monkeypatch.setattr(
            cra, "_notify_user", lambda plan, msg, **kw: self.notes.append((msg, kw))
        )

    def tick(self, story):
        cra.watch_ci_after_approval("P", "S1", story)


@pytest.fixture
def h(monkeypatch):
    return Harness(monkeypatch, FAIL)


def test_fail_flips_hold_to_ci_failed_park_once(h):
    story = _story()
    h.tick(story)
    assert story["parked_reason"].startswith("CI failed after approval: ")
    assert "lint: failure" in story["parked_reason"]
    assert story["merge_hold_reason"] == HOLD
    assert story["merge_park_evidence"] == {"pr_checks": FAIL}
    assert story["review_verdict"] == "APPROVE"
    assert len(h.notes) == 1
    msg, kw = h.notes[0]
    assert kw["event"] == "story_ci_failed_after_approval"
    assert "S1" in msg and "https://example.test/pr/1" in msg and "lint: failure" in msg


def test_risk_threshold_hold_also_flips(h):
    story = _story(parked_reason="risk above threshold")
    h.tick(story)
    assert story["merge_hold_reason"] == "risk above threshold"


def test_second_tick_at_fail_sends_nothing(h):
    story = _story()
    h.tick(story)
    snapshot = copy.deepcopy(story)
    h.tick(story)
    assert story == snapshot
    assert len(h.notes) == 1


def test_pending_changes_nothing(monkeypatch):
    h = Harness(monkeypatch, PENDING)
    story = _story()
    before = copy.deepcopy(story)
    h.tick(story)
    assert story == before and h.notes == []


def test_fail_then_pass_restores_original_reason(h):
    story = _story()
    h.tick(story)
    h.result = PASS
    h.tick(story)
    assert story["parked_reason"] == HOLD
    assert "merge_hold_reason" not in story
    assert story["merge_park_evidence"] == {"pr_checks": FAIL}
    assert len(h.notes) == 2
    assert h.notes[1][1]["event"] == "story_ci_green_after_approval"


def test_pass_on_ordinary_hold_changes_nothing(monkeypatch):
    h = Harness(monkeypatch, PASS)
    story = _story()
    before = copy.deepcopy(story)
    h.tick(story)
    assert story == before and h.notes == []


def test_pending_while_ci_failed_keeps_state(h):
    story = _story()
    h.tick(story)
    h.result = PENDING
    before = copy.deepcopy(story)
    h.tick(story)
    assert story == before and len(h.notes) == 1


def test_no_merge_park_evidence_is_never_polled(h):
    story = _story()
    del story["merge_park_evidence"]
    before = copy.deepcopy(story)
    h.tick(story)
    assert h.polls == 0 and story == before


@pytest.mark.parametrize("verdict", ["REQUEST_CHANGES", None])
def test_story_without_approve_untouched(h, verdict):
    story = _story(review_verdict=verdict)
    before = copy.deepcopy(story)
    h.tick(story)
    assert h.polls == 0 and story == before


def test_story_without_pr_url_untouched(h):
    story = _story(pr_url="")
    h.tick(story)
    assert h.polls == 0


def test_not_parked_untouched(h):
    story = _story(status="pr_open")
    h.tick(story)
    assert h.polls == 0


def test_gather_failure_changes_nothing(monkeypatch):
    h = Harness(monkeypatch, RuntimeError("gh down"))
    story = _story()
    before = copy.deepcopy(story)
    h.tick(story)
    assert story == before and h.notes == []


def test_six_failing_names_cut_to_five(h):
    names = [f"check{i}: failure" for i in range(6)]
    h.result = {"state": "fail", "error": "; ".join(names)}
    story = _story()
    h.tick(story)
    reason = story["parked_reason"]
    assert "check4: failure" in reason and "check5" not in reason


def test_unreadable_snapshot_gives_see_pr_checks(h):
    h.result = {"state": "fail", "error": ""}
    story = _story()
    h.tick(story)
    assert story["parked_reason"] == "CI failed after approval: see PR checks"


def test_triage_hold_window_skips_ordinary_hold_but_not_ci_failed(h):
    story = _story()
    assert triage_mod.triage_candidates({"S1": story}) == []
    h.tick(story)
    assert triage_mod.triage_candidates({"S1": story}) == ["S1"]


def test_classify_park_gives_ci_red_with_failing_ids(h):
    story = _story()
    h.tick(story)
    parked = classify_park(story, {})
    assert parked.name == "ci_red_after_rework"
    assert "tests/unit/test_a.py::test_x" in parked.facts["failing_ids"]


def test_readjudication_poll_is_shared_not_doubled(monkeypatch):
    """A full-autonomy high-risk hold already polled by the re-ruling is not polled twice."""
    h = Harness(monkeypatch, FAIL)
    story = _story()
    monkeypatch.setattr(readj, "effective_autonomy", lambda legacy, ctx: "full")
    assert readj.readjudication_polls(story, "P") is not None
    story["parked_reason"] = "something else"
    assert readj.readjudication_polls(story, "P") is None
    assert h.polls == 0


def test_fail_via_readjudication_poll_flips_without_overlord(monkeypatch):
    h = Harness(monkeypatch, FAIL)
    story = _story()
    monkeypatch.setattr(readj, "effective_autonomy", lambda legacy, ctx: "full")
    assert readj._readjudicate_parked_merge_hold("P", "S1", story) is None
    assert h.polls == 1
    assert story["parked_reason"].startswith("CI failed after approval")


def test_module_is_protected():
    assert "pipeline/ci_red_after_approval.py" in triage_scope_actions.PROTECTED_MODULES
