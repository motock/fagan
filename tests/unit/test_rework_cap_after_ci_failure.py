"""``route_by_rework_cap`` gives a story the full rework budget once CI failed.

The acceptance (oracle) cap is for review opinions only; ``story["ci_rework"]``
records that CI or a rebase conflict showed a real failure.
"""

import pytest

from pipeline import review_approve_path as rap
from pipeline import review_orchestrator as home
from pipeline.triage_park_classes import classify_park

ORACLE, FULL, ESCALATED = 1, 4, 6


@pytest.fixture
def notes(monkeypatch):
    sent = []
    monkeypatch.setattr(home, "REWORK_MAX_ATTEMPTS_ORACLE", ORACLE)
    monkeypatch.setattr(home, "REWORK_MAX_ATTEMPTS", FULL)
    monkeypatch.setattr(home, "REWORK_MAX_ATTEMPTS_ESCALATED", ESCALATED)
    monkeypatch.setattr(home, "_auto_escalation_enabled", lambda: False)
    monkeypatch.setattr(
        home, "_notify_user", lambda plan, msg, **kw: sent.append(msg)
    )
    return sent


def _route(story, attempts):
    rap.route_by_rework_cap(
        "findings", attempts, plan_name="plan", story_key="s1", story=story,
        manifest={}, worktree=None, rework_kwargs={},
    )
    return story


def _acceptance(**extra):
    return {"acceptance": [{"path": "t.py", "source": "x"}], **extra}


def test_acceptance_without_ci_rework_parks_at_oracle_limit(notes):
    assert _route(_acceptance(), ORACLE)["status"] == "parked"


def test_acceptance_with_ci_rework_continues_below_full_limit(notes):
    story = _route(_acceptance(ci_rework=True), FULL - 1)
    assert story["status"] == "changes_requested"


def test_acceptance_with_ci_rework_parks_at_full_limit(notes):
    assert _route(_acceptance(ci_rework=True), FULL)["status"] == "parked"


def test_escalated_limit_wins_over_ci_rework(notes):
    story = _route(_acceptance(ci_rework=True, escalated=True), FULL)
    assert story["status"] == "changes_requested"
    assert _route(_acceptance(ci_rework=True, escalated=True), ESCALATED)[
        "status"
    ] == "parked"


def test_park_notification_names_count_and_limit(notes):
    _route(_acceptance(ci_rework=True), FULL)
    assert "after 4 of 4 cycles" in notes[0]


def test_parked_reason_still_classifies_as_budget_exhausted(notes):
    story = _route(_acceptance(ci_rework=True), FULL)
    assert story["parked_reason"] == (
        f"rework budget exhausted after {FULL} review cycles"
    )
    reason_only = {"parked_reason": story["parked_reason"]}
    assert classify_park(reason_only, {}).name == "rework_budget_exhausted"
