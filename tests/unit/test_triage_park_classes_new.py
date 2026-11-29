"""Five park reasons that used to classify as ``unknown`` now have their own class."""

import pytest

from pipeline.triage_park_classes import (
    ALLOWED_ACTIONS,
    ParkClass,
    check_ruling_allowed,
    classify_park,
)

NO_COMMIT = "tests passed but agent branch has no new commits vs master; agent likely parked without writing code."
CAP = "triage attempts (2) at or above cap (2)"
REFUSED = "amend_scope refused by guardrail (unnamed_path); parked for a human"
BUDGET = "rework budget exhausted after 3 review cycles"
PR_OPEN = "approved but the pull request could not be opened after 3 attempts (RuntimeError)"

GUARD_OUTPUT = "FAILED tests/unit/test_x.py::test_y - guard: pipeline/new.py must be listed in files\n"


def _no_commit(**extra):
    return {"status": "failed", "failure_reason": NO_COMMIT, **extra}


def test_no_commit_first_attempt_without_log_tail_is_not_agent_reported():
    park = classify_park(_no_commit(), {})
    assert park == ParkClass("no_commit_first_attempt", {"agent_reported": False})


def test_no_commit_first_attempt_with_done_line_is_agent_reported():
    park = classify_park(_no_commit(), {"log_tail": "[step 4] DONE: wrote the module\n"})
    assert park.facts == {"agent_reported": True}


def test_no_commit_first_attempt_log_tail_without_done_line_is_not_reported():
    park = classify_park(_no_commit(), {"log_tail": "[step 3] working\n"})
    assert park.facts == {"agent_reported": False}


def test_no_commit_first_attempt_non_string_log_tail_is_not_reported():
    assert classify_park(_no_commit(), {"log_tail": 7}).facts == {"agent_reported": False}


def test_no_commit_after_rework_keeps_precedence():
    story = _no_commit(parked_reason="no new commit after 2 rework redispatches")
    assert classify_park(story, {}) == ParkClass("no_commit_after_rework", {"n": 2})


def test_no_commit_first_attempt_not_when_park_reason_is_a_rework_reason():
    story = _no_commit(parked_reason="rework budget exhausted after 3 review cycles")
    assert classify_park(story, {}).name == "rework_budget_exhausted"


def test_triage_cap_reached_carries_no_action_but_park():
    park = classify_park({"parked_reason": CAP}, {})
    assert park.name == "triage_cap_reached"
    assert ALLOWED_ACTIONS["triage_cap_reached"] == frozenset({"park_for_human"})


def test_guardrail_refused_facts():
    park = classify_park({"parked_reason": REFUSED}, {})
    assert park == ParkClass("guardrail_refused", {"action": "amend_scope", "guardrail": "unnamed_path"})
    assert ALLOWED_ACTIONS["guardrail_refused"] == frozenset({"park_for_human"})


def test_rework_budget_exhausted_facts_and_actions():
    park = classify_park({"parked_reason": BUDGET}, {})
    assert park == ParkClass("rework_budget_exhausted", {"n": 3})
    assert ALLOWED_ACTIONS["rework_budget_exhausted"] == frozenset({"escalate_model", "park_for_human"})


def test_pr_open_failed_facts_and_actions():
    park = classify_park({"parked_reason": PR_OPEN}, {})
    assert park == ParkClass("pr_open_failed", {"n": 3})
    assert ALLOWED_ACTIONS["pr_open_failed"] == frozenset({"retry_transient", "park_for_human"})


def test_no_commit_first_attempt_actions():
    assert ALLOWED_ACTIONS["no_commit_first_attempt"] == frozenset({"rebrief", "amend_scope", "park_for_human"})


@pytest.mark.parametrize(
    ("reason", "name", "disallowed"),
    [
        (CAP, "triage_cap_reached", "escalate_model"),
        (REFUSED, "guardrail_refused", "amend_scope"),
        (BUDGET, "rework_budget_exhausted", "rebrief"),
        (PR_OPEN, "pr_open_failed", "escalate_model"),
    ],
)
def test_ruling_outside_allowed_set_is_refused(reason, name, disallowed):
    park = classify_park({"parked_reason": reason}, {})
    assert park.name == name
    assert not check_ruling_allowed(park, disallowed)
    assert check_ruling_allowed(park, "park_for_human")


def test_no_commit_first_attempt_refuses_escalate_model():
    park = classify_park(_no_commit(), {})
    assert not check_ruling_allowed(park, "escalate_model")
    assert check_ruling_allowed(park, "rebrief")


@pytest.mark.parametrize("reason", [CAP, REFUSED])
def test_cap_and_guardrail_win_over_other_classes(reason):
    guard_view = {"parked_reason": reason, "test_output": GUARD_OUTPUT, "files": []}
    assert classify_park(guard_view, {}).name in ("triage_cap_reached", "guardrail_refused")
    scope_view = {"parked_reason": reason, "review_feedback": "- Blocking: pipeline/a.py: outside this story's `files` scope"}
    assert classify_park(scope_view, {}).name in ("triage_cap_reached", "guardrail_refused")
    own_test = {
        "parked_reason": reason,
        "last_test_check": {"returncode": 1},
        "test_output": "FAILED tests/unit/test_a.py::test_b\n",
    }
    assert classify_park(own_test, {}).name in ("triage_cap_reached", "guardrail_refused")


@pytest.mark.parametrize(
    "story",
    [
        {"parked_reason": "triage attempts (2) below cap"},
        {"parked_reason": "amend_scope refused by policy (x)"},
        {"parked_reason": "rework budget exhausted"},
        {"parked_reason": "approved but the pull request was opened after 3 attempts"},
        {"failure_reason": "tests passed but agent branch has commits vs master"},
    ],
)
def test_near_miss_wording_stays_unknown(story):
    assert classify_park(story, {}).name == "unknown"
