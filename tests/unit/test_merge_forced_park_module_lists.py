"""A high-risk merge is held in code when a split module is missing from a protected list."""

from __future__ import annotations

import logging

import pytest

from pipeline import config as _owner_config
from pipeline import merge as merge_mod
from pipeline import overlord as overlord_mod
from pipeline import persistence as persistence_mod
from pipeline import triage_readiness as tr

MISSING = (
    "pipeline/new.py: new module, MISSING from PROTECTED_MODULES "
    "(listed modules that lost code: pipeline/old.py)"
)
PROCEED = "RULING: proceed\nRATIONALE: looks fine"
PARK = "RULING: park\nRATIONALE: too risky"
HOLD = {"action": "park", "reason": "high risk held for human review"}


def _story():
    return {
        "key": "FP-1",
        "status": "pr_open",
        "review_verdict": "APPROVE",
        "security_review_verdict": "APPROVE",
        "risk": "high",
        "summary": "split a module",
        "pr_checks": {"state": "pass", "error": "", "ci": "pass", "lint": "pass"},
    }


class _Gate:
    def __init__(self, monkeypatch, lines, reply=PROCEED, exc=None):
        self.records = []
        self.calls = 0

        def fake_invoke(prompt, plan_role_config=None):
            self.calls += 1
            if exc is not None:
                raise exc
            return reply

        monkeypatch.setattr(overlord_mod, "_invoke_overlord", fake_invoke)
        monkeypatch.setattr(persistence_mod, "_plan_role_config", lambda p: {})
        monkeypatch.setattr(
            persistence_mod, "_append_decision", lambda p, rec: self.records.append(rec)
        )
        monkeypatch.setattr(
            merge_mod, "render_diff_evidence_with_module_lists", lambda s: ("DIFF EVIDENCE:", lines)
        )

    def run(self, mode="live"):
        return merge_mod._adjudicate_high_risk_merge(_story(), "PLAN-1", mode=mode)


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTO_MERGE", True)


def test_missing_entry_with_proceed_ruling_holds_and_records_forced_park(monkeypatch):
    gate = _Gate(monkeypatch, [MISSING], PROCEED)
    assert gate.run() == HOLD
    record = gate.records[0]
    assert record["ruling"] == "proceed"
    assert record["forced_park"] == "module_list_missing"
    assert record["forced_park_count"] == 1


def test_missing_entry_with_park_ruling_holds_and_records_forced_park(monkeypatch):
    gate = _Gate(monkeypatch, [MISSING, MISSING], PARK)
    assert gate.run() == HOLD
    assert gate.records[0]["ruling"] == "park"
    assert gate.records[0]["forced_park_count"] == 2


def test_overlord_is_still_asked_when_an_entry_is_missing(monkeypatch):
    gate = _Gate(monkeypatch, [MISSING])
    gate.run()
    assert gate.calls == 1


def test_complete_lists_with_proceed_ruling_merge(monkeypatch):
    gate = _Gate(monkeypatch, ["module lists: complete"])
    assert gate.run() == {"action": "merge", "reason": "overlord ruled proceed"}
    assert "forced_park" not in gate.records[0]


def test_unavailable_lists_do_not_force_a_park(monkeypatch):
    gate = _Gate(monkeypatch, ["module lists: unavailable"])
    assert gate.run()["action"] == "merge"
    assert "forced_park" not in gate.records[0]


def test_shadow_mode_records_the_forced_park_fields(monkeypatch):
    gate = _Gate(monkeypatch, [MISSING])
    assert gate.run(mode="shadow") == HOLD
    assert gate.records[0]["mode"] == "shadow"
    assert gate.records[0]["forced_park"] == "module_list_missing"


def test_overlord_failure_with_missing_entry_still_holds(monkeypatch):
    gate = _Gate(monkeypatch, [MISSING], exc=RuntimeError("down"))
    assert gate.run() == HOLD
    assert gate.records[0]["forced_park"] == "module_list_missing"


def test_forced_park_logs_one_info_line(monkeypatch, caplog):
    gate = _Gate(monkeypatch, [MISSING])
    with caplog.at_level(logging.INFO, logger="pipeline"):
        gate.run()
    forced = [r for r in caplog.records if getattr(r, "missing_count", None) == 1]
    assert len(forced) == 1
    assert forced[0].story_key == "FP-1"
    assert forced[0].plan_name == "PLAN-1"


def _ruling(ruling, **extra):
    return {
        "question": "high-risk merge adjudication",
        "story_key": "FP-1",
        "ruling": ruling,
        "decided_at": "2026-11-29T10:00:00+00:00",
        "decided_by": "overlord",
        **extra,
    }


def _human(ruling):
    return {
        "question": "human resolution",
        "story_key": "FP-1",
        "ruling_ref": ruling["decided_at"],
        "ruling_action": ruling["ruling"],
        "park_class": "high_risk_merge",
        "human_action": "merge_held",
    }


def test_readiness_counts_a_forced_park_apart_from_agreement():
    ruling = _ruling("proceed", forced_park="module_list_missing")
    cls = tr.readiness([ruling, _human(ruling)])["high_risk_merge"]
    assert cls["forced_park"] == 1
    assert cls["agree"] == 0
    assert cls["false_park"] == 0
    assert cls["paired_count"] == 0


def test_readiness_scores_a_forced_park_with_a_park_ruling_normally():
    ruling = _ruling("park", forced_park="module_list_missing")
    cls = tr.readiness([ruling, _human(ruling)])["high_risk_merge"]
    assert cls["forced_park"] == 0
    assert cls["false_park"] == 1
