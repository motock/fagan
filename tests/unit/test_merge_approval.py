"""A human merge approval lets the scheduler land a story it would hold.

``story["merge_approval"]`` is written only by ``pipeline.merge_approval``. It
is honoured by ``merge._merge_decision`` after the "not approved" check, ahead
of dry-run, overriding dry-run, the high-risk hold, the risk-threshold hold and
"auto-merge disabled". It is valid only while its ``head_sha`` is the head the
pipeline holds for the story (``review_verdict_sha``). A malformed or stale
approval is treated as absent and logged once at WARNING.
"""

import logging
from datetime import UTC, datetime

import pytest

from pipeline import config as _owner_config
from pipeline import config as config_mod
from pipeline import merge as merge_mod
from pipeline import merge_approval as approval_mod
from pipeline import merge_local_checks

PLAN = "plan-a"
AT = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
HOLD_HIGH_RISK = {"action": "park", "reason": "high risk held for human review"}
HOLD_DISABLED = {
    "action": "park",
    "reason": "auto-merge disabled (PIPELINE_AUTO_MERGE=0)",
}


@pytest.fixture(autouse=True)
def _gated_autonomy(monkeypatch):
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTONOMY", "gated")
    monkeypatch.setattr(_owner_config, "PIPELINE_RISK_THRESHOLD", "low")
    monkeypatch.setattr(config_mod, "PIPELINE_AUTO_MERGE", True)


def _story(**overrides):
    story = {
        "key": "APP-1",
        "status": "pr_open",
        "review_verdict": "APPROVE",
        "review_verdict_sha": "head-1",
        "risk": "high",
        "worktree": "",
    }
    story.update(overrides)
    return story


def _approved(**overrides):
    """A story carrying a well-formed approval for its current head."""
    story = _story()
    approval_mod.stamp(story, by="alice", at=AT, head_sha="head-1")
    story.update(overrides)
    return story


def _valid_approval(**overrides):
    approval = {
        "by": "alice",
        "at": AT.isoformat(),
        "head_sha": "head-1",
        "review_sha": "head-1",
    }
    approval.update(overrides)
    return approval


# --------------------------------------------------------------------------
# stamp: the only writer of the field
# --------------------------------------------------------------------------
def test_stamp_records_approver_time_head_and_reviewed_sha():
    story = _story()

    approval_mod.stamp(story, by="alice", at=AT, head_sha="head-1")

    assert story["merge_approval"] == _valid_approval()


def test_stamp_refuses_a_story_that_is_not_approved():
    story = _story(review_verdict="REJECT")

    with pytest.raises(ValueError, match="not approved"):
        approval_mod.stamp(story, by="alice", at=AT, head_sha="head-1")
    assert "merge_approval" not in story


def test_stamp_refuses_a_head_other_than_the_one_the_pipeline_holds():
    story = _story()

    with pytest.raises(ValueError, match="head"):
        approval_mod.stamp(story, by="alice", at=AT, head_sha="head-0")
    assert "merge_approval" not in story


@pytest.mark.parametrize("by", ["", "   ", None])
def test_stamp_refuses_an_empty_approver(by):
    story = _story()

    with pytest.raises(ValueError, match="by"):
        approval_mod.stamp(story, by=by, at=AT, head_sha="head-1")


def test_stamp_refuses_a_naive_timestamp():
    story = _story()

    with pytest.raises(ValueError, match="timezone"):
        approval_mod.stamp(story, by="alice", at=datetime(2026, 12, 1), head_sha="head-1")


# --------------------------------------------------------------------------
# validate: a malformed field is absent, with a reason code
# --------------------------------------------------------------------------
def test_validate_accepts_a_well_formed_approval():
    approval, reason = approval_mod.validate(_valid_approval())

    assert approval == _valid_approval()
    assert reason == ""


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("alice", "not_a_mapping"),
        (None, "not_a_mapping"),
        (_valid_approval(by=""), "missing_or_empty:by"),
        (_valid_approval(by=7), "missing_or_empty:by"),
        ({k: v for k, v in _valid_approval().items() if k != "head_sha"}, "missing_or_empty:head_sha"),
        (_valid_approval(review_sha=None), "missing_or_empty:review_sha"),
        (_valid_approval(at="yesterday"), "bad_timestamp"),
        (_valid_approval(at="2026-12-01T09:30:00"), "bad_timestamp"),
    ],
)
def test_validate_rejects_a_malformed_approval_with_a_reason(raw, reason):
    approval, got = approval_mod.validate(raw)

    assert approval is None
    assert got == reason


# --------------------------------------------------------------------------
# current: the decision's read. Absent is silent; malformed or stale is
# logged once at WARNING, then removed so later ticks do not repeat it.
# --------------------------------------------------------------------------
def test_current_returns_a_valid_approval_for_the_held_head():
    story = _approved()

    assert approval_mod.current(PLAN, story)["by"] == "alice"


def test_current_without_a_field_is_absent_and_silent(caplog):
    with caplog.at_level(logging.WARNING):
        assert approval_mod.current(PLAN, _story()) is None

    assert caplog.records == []


def test_current_treats_a_stale_head_as_absent_and_logs_once(caplog):
    story = _approved(review_verdict_sha="head-2")

    with caplog.at_level(logging.WARNING):
        assert approval_mod.current(PLAN, story) is None
        assert approval_mod.current(PLAN, story) is None

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].reason == "head_mismatch"
    assert warnings[0].plan_name == PLAN
    assert warnings[0].story_key == "APP-1"
    assert "merge_approval" not in story


def test_current_treats_a_malformed_field_as_absent_and_logs_once(caplog):
    story = _story(merge_approval={"by": "", "at": AT.isoformat(), "head_sha": "head-1", "review_sha": "head-1"})

    with caplog.at_level(logging.WARNING):
        assert approval_mod.current(PLAN, story) is None
        assert approval_mod.current(PLAN, story) is None

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].reason == "missing_or_empty:by"
    assert "merge_approval" not in story


def test_valid_approval_is_a_pure_read_that_never_logs(caplog):
    story = _story(merge_approval=_valid_approval(head_sha="head-2"))

    with caplog.at_level(logging.WARNING):
        assert approval_mod.valid_approval(story) is None

    assert caplog.records == []
    assert story["merge_approval"]["head_sha"] == "head-2"


# --------------------------------------------------------------------------
# carry_forward: only the pipeline's own rebase moves a valid approval.
# --------------------------------------------------------------------------
def test_carry_forward_moves_an_approval_on_the_rebased_head_to_the_pushed_sha():
    story = _approved()

    assert approval_mod.carry_forward(story, "head-1", "head-9") is True

    assert story["merge_approval"]["head_sha"] == "head-9"
    assert story["merge_approval"]["review_sha"] == "head-1"


def test_carry_forward_does_not_move_an_approval_on_an_older_head():
    story = _approved(review_verdict_sha="head-3")

    assert approval_mod.carry_forward(story, "head-3", "head-4") is False

    assert story["merge_approval"]["head_sha"] == "head-1"


# --------------------------------------------------------------------------
# _merge_decision: the approval overrides the holds it names.
# --------------------------------------------------------------------------
def test_approved_high_risk_story_merges_without_overlord_adjudication(monkeypatch):
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTONOMY", "full")
    calls = []
    monkeypatch.setattr(
        merge_mod,
        "_adjudicate_high_risk_merge",
        lambda *a, **k: calls.append(a) or {"action": "park", "reason": "x"},
    )

    result = merge_mod._merge_decision(_approved(), PLAN)

    assert result["action"] == "merge"
    assert calls == []


def test_high_risk_story_without_approval_keeps_todays_hold():
    assert merge_mod._merge_decision(_story(), PLAN) == HOLD_HIGH_RISK


def test_approval_for_another_head_keeps_the_hold():
    story = _approved(review_verdict_sha="head-2")

    assert merge_mod._merge_decision(story, PLAN) == HOLD_HIGH_RISK


def test_approval_does_not_override_not_approved():
    story = _approved(review_verdict="REJECT")

    assert merge_mod._merge_decision(story, PLAN) == {"action": "park", "reason": "not approved"}


def test_approval_overrides_dry_run(monkeypatch):
    # Changed on purpose (operator note 3): dry-run restricts unattended merges,
    # not a named human's approval, so a valid approval lands in dry-run too.
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTONOMY", "dry-run")

    assert merge_mod._merge_decision(_approved(), PLAN)["action"] == "merge"


def test_dry_run_parks_a_story_nobody_approved(monkeypatch):
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTONOMY", "dry-run")

    assert merge_mod._merge_decision(_story(), PLAN) == {"action": "park", "reason": "dry-run"}


def test_dry_run_parks_a_story_whose_approval_was_voided(monkeypatch):
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTONOMY", "dry-run")
    story = _story()
    story[approval_mod.VOID_FIELD] = {
        "at": AT.isoformat(),
        "reason": "ci_failed",
        "approved_by": "alice",
        "approved_sha": "head-1",
    }

    assert merge_mod._merge_decision(story, PLAN) == {"action": "park", "reason": "dry-run"}


def test_approval_overrides_auto_merge_disabled(monkeypatch):
    monkeypatch.setattr(config_mod, "PIPELINE_AUTO_MERGE", False)

    assert merge_mod._merge_decision(_approved(risk="low"), PLAN)["action"] == "merge"


def test_auto_merge_disabled_without_approval_keeps_todays_park(monkeypatch):
    monkeypatch.setattr(config_mod, "PIPELINE_AUTO_MERGE", False)

    assert merge_mod._merge_decision(_story(risk="low"), PLAN) == HOLD_DISABLED


@pytest.mark.parametrize(
    "raw",
    [
        "alice",
        _valid_approval(by=""),
        {"by": "alice", "at": AT.isoformat(), "review_sha": "head-1"},
    ],
    ids=["wrong-type", "empty-by", "missing-head-sha"],
)
def test_malformed_approval_keeps_the_hold(raw):
    story = _story(merge_approval=raw)

    assert merge_mod._merge_decision(story, PLAN) == HOLD_HIGH_RISK


def test_malformed_approval_is_logged_once_and_removed(caplog):
    story = _story(merge_approval=_valid_approval(by=""))

    with caplog.at_level(logging.WARNING):
        merge_mod._merge_decision(story, PLAN)
        merge_mod._merge_decision(story, PLAN)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].reason == "missing_or_empty:by"
    assert "merge_approval" not in story


def test_local_checks_are_not_due_for_an_approved_high_risk_story(monkeypatch):
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTONOMY", "full")

    assert merge_local_checks.adjudication_due(_approved(), PLAN) is False


def test_local_checks_stay_due_for_a_high_risk_story_without_approval(monkeypatch):
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTONOMY", "full")

    assert merge_local_checks.adjudication_due(_story(), PLAN) is True


# --------------------------------------------------------------------------
# The pipeline's own rebase+push is the only push that carries an approval.
# --------------------------------------------------------------------------
def test_pipeline_rebase_and_push_carries_the_approval_to_the_pushed_head():
    from pipeline import review_merge_binding

    story = _approved()

    review_merge_binding.rebind_after_pipeline_push(story, "head-2")

    assert approval_mod.valid_approval(story)["head_sha"] == "head-2"


def test_pipeline_push_does_not_carry_an_approval_on_an_older_head():
    from pipeline import review_merge_binding

    story = _approved(review_verdict_sha="head-3")

    review_merge_binding.rebind_after_pipeline_push(story, "head-4")

    assert approval_mod.valid_approval(story) is None
