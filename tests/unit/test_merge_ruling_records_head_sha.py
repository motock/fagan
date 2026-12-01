"""The high-risk merge ruling and the human merge resolution record the head they were made on."""

from __future__ import annotations

import json

import pytest

from pipeline import config as _owner_config
from pipeline import merge as merge_mod
from pipeline import overlord as overlord_mod
from pipeline import persistence as persistence_mod
from pipeline import triage_outcomes

PLAN = "HEADSHA-PLAN"
REPLY = "RULING: park\nRATIONALE: not yet"


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(persistence_mod, "_plan_role_config", lambda plan_name: {"role": "overlord"})
    monkeypatch.setattr(overlord_mod, "_invoke_overlord", lambda prompt, plan_role_config=None: REPLY)
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTONOMY", "full", raising=False)


def _story(**overrides) -> dict:
    story = {
        "status": "pr_open",
        "review_verdict": "APPROVE",
        "risk": "high",
        "summary": "s",
        "pr_checks": {"state": "pass", "error": "", "ci": "pass"},
        "worktree": "",
    }
    story.update(overrides)
    return story


def _records(plan_dir) -> list[dict]:
    return json.loads((plan_dir / f"{PLAN}.decisions.json").read_text())


@pytest.mark.parametrize("mode", ["live", "shadow"])
def test_the_ruling_records_the_story_head(plan_dir, mode):
    merge_mod._adjudicate_high_risk_merge(_story(review_verdict_sha="abc123"), PLAN, mode=mode)

    assert _records(plan_dir)[0]["head_sha"] == "abc123"


def test_an_unknown_head_is_an_empty_string(plan_dir):
    merge_mod._adjudicate_high_risk_merge(_story(), PLAN)

    assert _records(plan_dir)[0]["head_sha"] == ""


def test_a_non_string_head_is_an_empty_string(plan_dir):
    merge_mod._adjudicate_high_risk_merge(_story(review_verdict_sha=None, last_reviewed_sha=42), PLAN)

    assert _records(plan_dir)[0]["head_sha"] == ""


def test_the_fail_closed_record_carries_the_head_too(plan_dir, monkeypatch):
    monkeypatch.setattr(overlord_mod, "_invoke_overlord", lambda prompt, plan_role_config=None: "dunno")
    merge_mod._adjudicate_high_risk_merge(_story(review_verdict_sha="abc123"), PLAN)

    assert _records(plan_dir)[0]["head_sha"] == "abc123"


def test_the_human_resolution_records_the_merged_head(plan_dir):
    merge_mod._adjudicate_high_risk_merge(_story(review_verdict_sha="abc123"), PLAN)
    key = "S-1"
    record = triage_outcomes.record_human_resolution(
        PLAN, key, human_action="merge_held", new_status="done", principal="me",
        ruling=_records(plan_dir)[0], head_sha="abc123",
    )

    assert record["head_sha"] == "abc123"


def test_the_human_resolution_omits_an_unknown_head(plan_dir):
    record = triage_outcomes.record_human_resolution(
        PLAN, "S-1", human_action="merge_held", new_status="done", principal="me"
    )

    assert "head_sha" not in record


def test_finish_merge_passes_the_pre_rebase_head_to_the_resolution(monkeypatch):
    """The landing answers the human resolution with the head that was reviewed.

    The rebase and push moved the approval's head to the pushed commit; the
    reviewed (pre-rebase) head is kept as ``review_sha`` and is the head the
    ruling was made on, so the resolution carries that one.
    """
    from pipeline import audit, merge_approval, ticketing, triage_outcomes

    seen = {}
    monkeypatch.setattr(triage_outcomes, "record_resolution_if_ruled", lambda *a, **k: seen.update(k))
    monkeypatch.setattr(audit, "record_audit", lambda *a, **k: None)
    monkeypatch.setattr(ticketing, "_mark_plane_done", lambda *a, **k: None)
    story = {
        "review_verdict": "APPROVE",
        "review_verdict_sha": "pushed-sha",
        "merge_approval": {
            "by": "me",
            "at": "2026-12-01T09:00:00+00:00",
            "head_sha": "pushed-sha",
            "review_sha": "abc123",
        },
    }
    merge_approval.record_landing(PLAN, "S-1", story)

    assert seen["head_sha"] == "abc123"
