"""A CI-failed park restored to its high-risk hold is re-ruled exactly once."""

import copy

import pytest

from pipeline import advance as advance_mod
from pipeline import config as _owner_config
from pipeline import persistence as persistence_mod
from tests.unit.test_merge_park_readjudication import (
    GREEN_CHECKS,
    HOLD_REASON,
    PARK_REPLY,
    PROCEED_REPLY,
    _worktree,
)
from tests.unit.test_merge_park_readjudication import _Harness as _TickHarness
from tests.unit.test_merge_park_readjudication import _story as _parked_story

FAIL_CHECKS = {"ci": "fail", "lint": "pass", "state": "fail", "error": "FAILED tests/x.py::t"}
RISK_HOLD = "risk above threshold held for human review"


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.delenv("PIPELINE_TRIAGE_MODE", raising=False)
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTO_MERGE", True)
    monkeypatch.setattr(_owner_config, "PIPELINE_MERGE_SHADOW_RULING", True)


def _harness(monkeypatch, plan_dir, tmp_path, *, autonomy="gated", ruling=PROCEED_REPLY, reason=HOLD_REASON):
    h = _TickHarness(
        monkeypatch, plan_dir, decision=None, autonomy=autonomy, ruling=ruling,
        ci_result=FAIL_CHECKS,
    )
    h.notes = []
    note = lambda plan, message, **k: h.notes.append(k.get("event"))
    monkeypatch.setattr(persistence_mod, "_notify_user", note, raising=False)
    monkeypatch.setattr(advance_mod, "_notify_user", note, raising=False)
    story = _parked_story(parked_reason=reason, worktree=_worktree(tmp_path))
    h.run(story)  # CI is red: flips to the CI-failed park
    assert h.story()["parked_reason"].startswith("CI failed after approval")
    return h


def _restore(h):
    h.ci_result = copy.deepcopy(GREEN_CHECKS)
    h.run()


def test_full_autonomy_proceed_after_restore_merges(monkeypatch, plan_dir, tmp_path):
    monkeypatch.setenv("PIPELINE_TRIAGE_MODE", "execute")
    monkeypatch.setattr("pipeline.overlord_class_mode.matrix_tier", lambda c: "auto")
    h = _harness(monkeypatch, plan_dir, tmp_path, autonomy="full")
    assert h.overlord_calls == []

    _restore(h)
    h.run()

    assert len(h.overlord_calls) == 1
    assert h.story()["status"] != "parked"
    assert len(h.merge_calls) == 1


def test_full_autonomy_park_after_restore_stays_parked(monkeypatch, plan_dir, tmp_path):
    h = _harness(monkeypatch, plan_dir, tmp_path, autonomy="full", ruling=PARK_REPLY)

    _restore(h)
    h.run()

    assert len(h.overlord_calls) == 1
    assert h.story()["status"] == "parked"
    assert h.story()["parked_reason"] == HOLD_REASON
    assert h.merge_calls == []


def test_gated_shadow_rules_once_with_one_green_and_no_hold_notification(
    monkeypatch, plan_dir, tmp_path
):
    h = _harness(monkeypatch, plan_dir, tmp_path)

    _restore(h)
    h.run()

    assert len(h.overlord_calls) == 1
    assert h.story()["status"] == "parked"
    assert h.story()["parked_reason"] == HOLD_REASON
    assert h.notes == ["story_ci_failed_after_approval", "story_ci_green_after_approval"]


def test_gated_with_setting_off_makes_no_call(monkeypatch, plan_dir, tmp_path):
    monkeypatch.setattr(_owner_config, "PIPELINE_MERGE_SHADOW_RULING", False)
    h = _harness(monkeypatch, plan_dir, tmp_path)

    _restore(h)
    h.run()

    assert h.overlord_calls == []


def test_further_ticks_at_unchanged_green_make_no_further_call(monkeypatch, plan_dir, tmp_path):
    h = _harness(monkeypatch, plan_dir, tmp_path)
    _restore(h)
    h.run()

    for _ in range(3):
        h.run()

    assert len(h.overlord_calls) == 1


def test_risk_threshold_hold_restored_makes_no_call(monkeypatch, plan_dir, tmp_path):
    h = _harness(monkeypatch, plan_dir, tmp_path, autonomy="full", reason=RISK_HOLD)

    _restore(h)
    h.run()

    assert h.story()["parked_reason"] == RISK_HOLD
    assert h.overlord_calls == []


def test_fail_to_fail_makes_no_call_and_no_second_notification(monkeypatch, plan_dir, tmp_path):
    h = _harness(monkeypatch, plan_dir, tmp_path)

    h.run()
    h.run()

    assert h.overlord_calls == []
    assert h.notes == ["story_ci_failed_after_approval"]


def test_gather_failure_on_restoring_tick_changes_nothing(monkeypatch, plan_dir, tmp_path):
    h = _harness(monkeypatch, plan_dir, tmp_path)
    before = copy.deepcopy(h.story())
    h.ci_exc = RuntimeError("gh down")

    h.run()

    assert h.story() == before
    assert h.overlord_calls == []
