"""Shadow overlord rulings on high-risk merges under gated autonomy.

Gated autonomy asks the overlord about a high-risk merge for the record only:
the ruling is discarded, the hold is returned whatever was ruled, and the
decision record carries ``mode: shadow``. Full autonomy is unchanged.
"""

import copy
import logging

import pytest

from pipeline import advance as advance_mod
from pipeline import config as _owner_config
from pipeline import merge as merge_mod
from pipeline import overlord as overlord_mod
from pipeline import persistence as persistence_mod
from pipeline import triage_readiness as tr
from tests.unit.test_merge_park_readjudication import (
    BRANCH,  # noqa: F401 - used through the harness
    GREEN_CHECKS,
    HOLD_REASON,
    PENDING_CHECKS,
    PROCEED_REPLY,
    _worktree,
)
from tests.unit.test_merge_park_readjudication import (
    _Harness as _TickHarness,
)
from tests.unit.test_merge_park_readjudication import (
    _story as _parked_story,
)

PARK_REPLY = "RULING: park\nRATIONALE: security review is too thin to merge unattended"
HOLD = {"action": "park", "reason": HOLD_REASON}


@pytest.fixture(autouse=True)
def _shadow_defaults(monkeypatch):
    monkeypatch.delenv("PIPELINE_TRIAGE_MODE", raising=False)
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTO_MERGE", True)
    monkeypatch.setattr(_owner_config, "PIPELINE_MERGE_SHADOW_RULING", True)


def _story(**overrides):
    story = {
        "key": "SHADOW-STORY",
        "status": "pr_open",
        "parked_reason": None,
        "review_verdict": "APPROVE",
        "security_review_verdict": "APPROVE",
        "risk": "high",
        "summary": "Rewrite the auth token cache",
        "pr_checks": {"state": "pass", "error": "", "ci": "pass", "lint": "pass"},
    }
    story.update(overrides)
    return story


class _Gate:
    def __init__(self, monkeypatch, autonomy, reply=None, exc=None):
        self.prompts = []
        self.records = []
        monkeypatch.setattr(_owner_config, "PIPELINE_AUTONOMY", autonomy, raising=False)
        monkeypatch.setattr(_owner_config, "PIPELINE_RISK_THRESHOLD", "low", raising=False)

        def fake_invoke(prompt, plan_role_config=None):
            self.prompts.append(prompt)
            if exc is not None:
                raise exc
            return reply

        monkeypatch.setattr(overlord_mod, "_invoke_overlord", fake_invoke)
        monkeypatch.setattr(persistence_mod, "_plan_role_config", lambda p: {})
        monkeypatch.setattr(
            persistence_mod, "_append_decision", lambda p, rec: self.records.append(rec)
        )

    def decide(self, story=None):
        with merge_mod.merge_adjudication_plan("PLAN-1"):
            return merge_mod._merge_decision(story or _story(), "PLAN-1")


# --- first gate -----------------------------------------------------------


def test_gated_proceed_ruling_is_recorded_but_the_hold_is_returned(monkeypatch):
    gate = _Gate(monkeypatch, "gated", PROCEED_REPLY)

    assert gate.decide() == HOLD
    assert len(gate.prompts) == 1
    assert [r["ruling"] for r in gate.records] == ["proceed"]


def test_gated_record_is_marked_shadow_and_full_record_live(monkeypatch):
    gated = _Gate(monkeypatch, "gated", PROCEED_REPLY)
    gated.decide()
    monkeypatch.setenv("PIPELINE_TRIAGE_MODE", "execute")
    monkeypatch.setattr("pipeline.overlord_class_mode.matrix_tier", lambda c: "auto")
    full = _Gate(monkeypatch, "full", PROCEED_REPLY)
    full.decide()

    assert gated.records[0]["mode"] == "shadow"
    assert full.records[0]["mode"] == "live"


def test_gated_prompt_says_shadow_and_keeps_the_reply_format(monkeypatch):
    gate = _Gate(monkeypatch, "gated", PROCEED_REPLY)
    gate.decide()

    prompt = gate.prompts[0]
    assert "shadow ruling" in prompt
    assert "full autonomy" not in prompt
    assert prompt.rstrip().endswith("RULING: proceed|park\nRATIONALE: <one line>")


def test_full_prompt_still_names_full_autonomy(monkeypatch):
    monkeypatch.setenv("PIPELINE_TRIAGE_MODE", "execute")
    monkeypatch.setattr("pipeline.overlord_class_mode.matrix_tier", lambda c: "auto")
    gate = _Gate(monkeypatch, "full", PROCEED_REPLY)
    gate.decide()

    assert "full autonomy" in gate.prompts[0]
    assert "shadow ruling" not in gate.prompts[0]


@pytest.mark.parametrize(
    "setting",
    ["1", "", "yes", "true", "anything"],
)
def test_setting_default_and_other_values_leave_it_on(monkeypatch, setting):
    monkeypatch.setenv("PIPELINE_MERGE_SHADOW_RULING", setting)
    assert _reload_setting() is True


@pytest.mark.parametrize("setting", ["0", "false", "no", "off", "OFF", "False", " No "])
def test_setting_off_values_turn_it_off(monkeypatch, setting):
    monkeypatch.setenv("PIPELINE_MERGE_SHADOW_RULING", setting)
    assert _reload_setting() is False


def test_setting_unset_is_on(monkeypatch):
    monkeypatch.delenv("PIPELINE_MERGE_SHADOW_RULING", raising=False)
    assert _reload_setting() is True


def _reload_setting():
    import importlib

    import pipeline.config as cfg

    try:
        return importlib.reload(cfg).PIPELINE_MERGE_SHADOW_RULING
    finally:
        importlib.reload(cfg)


def test_gated_with_setting_off_makes_no_call(monkeypatch):
    monkeypatch.setattr(_owner_config, "PIPELINE_MERGE_SHADOW_RULING", False)
    gate = _Gate(monkeypatch, "gated", PROCEED_REPLY)

    assert gate.decide() == HOLD
    assert gate.prompts == [] and gate.records == []


def test_dry_run_makes_no_call(monkeypatch):
    gate = _Gate(monkeypatch, "dry-run", PROCEED_REPLY)

    assert gate.decide() == {"action": "park", "reason": "dry-run"}
    assert gate.prompts == []


def test_auto_merge_off_makes_no_call_and_keeps_its_reason(monkeypatch):
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTO_MERGE", False)
    gate = _Gate(monkeypatch, "gated", PROCEED_REPLY)

    assert gate.decide() == {
        "action": "park",
        "reason": "auto-merge disabled (PIPELINE_AUTO_MERGE=0)",
    }
    assert gate.prompts == []


def test_non_high_risk_story_makes_no_call(monkeypatch):
    gate = _Gate(monkeypatch, "gated", PROCEED_REPLY)

    assert gate.decide(_story(risk="low"))["action"] == "merge"
    assert gate.prompts == []


def test_unapproved_story_makes_no_call(monkeypatch):
    gate = _Gate(monkeypatch, "gated", PROCEED_REPLY)

    assert gate.decide(_story(review_verdict="REQUEST_CHANGES")) == {
        "action": "park",
        "reason": "not approved",
    }
    assert gate.prompts == []


def test_overlord_exception_gives_the_hold_and_no_error(monkeypatch):
    gate = _Gate(monkeypatch, "gated", exc=RuntimeError("secret-token"))

    assert gate.decide() == HOLD


def test_unparseable_reply_gives_the_hold(monkeypatch):
    gate = _Gate(monkeypatch, "gated", "no idea")

    assert gate.decide() == HOLD
    assert gate.records[0]["ruling"] == ""


def test_adjudicator_failure_is_logged_with_the_class_only(monkeypatch, caplog):
    gate = _Gate(monkeypatch, "gated", PROCEED_REPLY)

    def boom(*a, **k):
        raise ValueError("secret-token")

    monkeypatch.setattr(merge_mod, "_adjudicate_high_risk_merge", boom)
    with caplog.at_level(logging.WARNING, logger="pipeline"):
        assert gate.decide() == HOLD

    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("ValueError" in m for m in messages)
    assert not any("secret-token" in m for m in messages)


def test_pending_checks_under_gated_write_no_record(monkeypatch):
    gate = _Gate(monkeypatch, "gated", PROCEED_REPLY)
    story = _story(pr_checks=copy.deepcopy(PENDING_CHECKS))

    assert gate.decide(story) == HOLD
    assert gate.prompts == [] and gate.records == []


def test_full_autonomy_park_and_authority_tier_hold_are_unchanged(monkeypatch):
    monkeypatch.setenv("PIPELINE_TRIAGE_MODE", "execute")
    monkeypatch.setattr("pipeline.overlord_class_mode.matrix_tier", lambda c: "human")
    gate = _Gate(monkeypatch, "full", PROCEED_REPLY)
    assert gate.decide() == {
        "action": "park",
        "reason": "overlord ruled proceed (authority tier human: held for a human)",
    }

    monkeypatch.setattr("pipeline.overlord_class_mode.matrix_tier", lambda c: "auto")
    parked = _Gate(monkeypatch, "full", PARK_REPLY)
    assert parked.decide() == HOLD


# --- readiness counts a gated record -----------------------------------------


def test_readiness_counts_a_gated_record_as_a_shadow_ruling(monkeypatch):
    gate = _Gate(monkeypatch, "gated", PROCEED_REPLY)
    gate.decide()

    tallies, _choices = tr._classify(gate.records)

    assert tallies[tr.HIGH_RISK_MERGE_CLASS]["shadow_count"] == 1


# --- re-ruling through the real tick ---------------------------------------


def _tick(monkeypatch, plan_dir, **kwargs):
    kwargs.setdefault("autonomy", "gated")
    kwargs.setdefault("ruling", PROCEED_REPLY)
    return _TickHarness(monkeypatch, plan_dir, decision=None, **kwargs)


def _first_gate_tick(h, tmp_path, checks):
    story = _parked_story(
        status="pr_open",
        parked_reason=None,
        pr_checks=copy.deepcopy(checks),
        worktree=_worktree(tmp_path),
    )
    story.pop("merge_park_evidence")
    return h.run(story)


def test_gated_proceed_never_makes_the_story_pr_open_or_merged(
    monkeypatch, plan_dir, tmp_path
):
    h = _tick(monkeypatch, plan_dir, ci_result=GREEN_CHECKS)

    _first_gate_tick(h, tmp_path, GREEN_CHECKS)

    assert len(h.overlord_calls) == 1
    assert h.story()["status"] == "parked"
    assert h.story()["parked_reason"] == HOLD_REASON
    assert h.merge_calls == []


def test_pending_then_pass_makes_exactly_one_call_and_stays_parked(
    monkeypatch, plan_dir, tmp_path
):
    h = _tick(monkeypatch, plan_dir, ci_result=PENDING_CHECKS)
    _first_gate_tick(h, tmp_path, PENDING_CHECKS)
    assert h.overlord_calls == []
    h.ci_result = copy.deepcopy(GREEN_CHECKS)

    summary = h.run()

    assert len(h.overlord_calls) == 1
    story = h.story()
    assert story["status"] == "parked"
    assert story["parked_reason"] == HOLD_REASON
    assert story["merge_park_evidence"] == {"pr_checks": GREEN_CHECKS}
    assert h.merge_calls == [] and h.rebase_calls == []
    assert summary["parked"] == [] and summary["notify"] == []


def test_three_ticks_at_an_unchanged_state_make_no_further_call(
    monkeypatch, plan_dir, tmp_path
):
    h = _tick(monkeypatch, plan_dir, ci_result=PENDING_CHECKS)
    _first_gate_tick(h, tmp_path, PENDING_CHECKS)
    h.ci_result = copy.deepcopy(GREEN_CHECKS)
    h.run()

    for _ in range(3):
        h.run()

    assert len(h.overlord_calls) == 1


def test_re_ruling_sends_no_second_hold_notification(monkeypatch, plan_dir, tmp_path):
    notified = []
    h = _tick(monkeypatch, plan_dir, ci_result=PENDING_CHECKS)
    monkeypatch.setattr(
        persistence_mod, "_notify_user", lambda *a, **k: notified.append(a), raising=False
    )
    monkeypatch.setattr(
        advance_mod, "_notify_user", lambda *a, **k: notified.append(a), raising=False
    )
    _first_gate_tick(h, tmp_path, PENDING_CHECKS)
    after_first_gate = len(notified)
    assert after_first_gate == 1, "the first gate sends the one hold notification"
    h.ci_result = copy.deepcopy(GREEN_CHECKS)

    h.run()

    assert len(notified) == after_first_gate


def test_re_ruling_with_setting_off_makes_no_call(monkeypatch, plan_dir, tmp_path):
    monkeypatch.setattr(_owner_config, "PIPELINE_MERGE_SHADOW_RULING", False)
    h = _tick(monkeypatch, plan_dir, ci_result=GREEN_CHECKS)
    story = _parked_story(worktree=_worktree(tmp_path))

    h.run(story)

    assert h.overlord_calls == []
    assert len(h.ci_calls) == 1


def test_re_ruling_overlord_failure_keeps_the_story_parked(
    monkeypatch, plan_dir, tmp_path
):
    h = _tick(monkeypatch, plan_dir, ci_result=GREEN_CHECKS, ruling="garbage")
    story = _parked_story(worktree=_worktree(tmp_path))

    h.run(story)

    assert h.story()["status"] == "parked"
    assert h.merge_calls == []


def test_full_autonomy_re_ruling_is_unchanged(monkeypatch, plan_dir, tmp_path):
    monkeypatch.setenv("PIPELINE_TRIAGE_MODE", "execute")
    monkeypatch.setattr("pipeline.overlord_class_mode.matrix_tier", lambda c: "auto")
    h = _tick(monkeypatch, plan_dir, autonomy="full", ci_result=GREEN_CHECKS)
    story = _parked_story(worktree=_worktree(tmp_path))

    h.run(story)

    assert len(h.overlord_calls) == 1
    assert h.story()["status"] != "parked"
