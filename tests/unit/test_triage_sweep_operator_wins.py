"""An operator's write made during a triage ruling wins over the sweep's older copy.

``run_triage_sweep`` snapshots the plan, spends minutes in an LLM ruling and
then saves its own changes onto a fresh read. A field the sweep changed is
written only while the stored field still holds the sweep's starting value;
a story whose status another writer moved is kept whole. Only the overlord
LLM boundary (``rule_on_story``) is stubbed, plus the notification seam.

The merge-phase test at the bottom drives the real ``_adjudicate_merges`` and
the real ``unblock_story``: a save based on a copy read before the operator's
unblock must be refused, so the operator's note survives.
"""

# F811: the imported `plan_dir` fixture is used as a test parameter name.
# ruff: noqa: F811
from __future__ import annotations

import json
import logging

import pytest

from app.identity import Principal
from pipeline import advance as adv
from pipeline import plan_approval, server
from pipeline import server_tools_lifecycle as lifecycle
from pipeline import triage as triage_mod
from pipeline import unpark as unpark_mod
from pipeline.actor import bind_principal
from pipeline.authorization import ENFORCE_ENV
from pipeline.manifest_revision import StaleManifestError
from pipeline.triage_sweep_helpers import _merge_sweep_changes
from tests.unit._pipeline_mcp_server_test_helpers import (  # noqa: F401
    plan_dir,
)

PLAN_NAME = "operator-wins"
ALICE = Principal(subject="https://idp#alice", auth_method="oidc")
SHORT_BRIEF = "Build it."
LONG_BRIEF = "Build it. Keep the fixture, drop the stub, and cover the empty input."
NOTE = "Rework: keep the fixture, drop the stub."


@pytest.fixture
def manifest_path(plan_dir):
    return plan_dir / f"{PLAN_NAME}.manifest.json"


def _failed(**extra):
    story = {
        "status": "failed",
        "worktree": "",
        "agent_instructions": SHORT_BRIEF,
        "triage_attempts": 0,
        "triage_actions": [],
    }
    story.update(extra)
    return story


def _parked(**extra):
    story = {
        "status": "parked",
        "parked_reason": "stuck",
        "worktree": "",
        "agent_instructions": SHORT_BRIEF,
        "triage_attempts": 0,
        "triage_actions": [],
    }
    story.update(extra)
    return story


_ABSENT = object()


def _write(path, manifest):
    path.write_text(json.dumps(manifest, indent=2))


def _read(path):
    return json.loads(path.read_text())


@pytest.fixture(autouse=True)
def _wire(monkeypatch):
    monkeypatch.setenv("PIPELINE_AUTO_TRIAGE", "1")
    monkeypatch.setattr(triage_mod, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr(triage_mod, "classify_repo_health", lambda *a, **k: [])
    monkeypatch.setattr(triage_mod, "collect_triage_evidence", lambda *a, **k: "")


def _stub_ruling(monkeypatch, during_rule=None):
    def _rule(plan_name, story_key, story, evidence):
        if during_rule:
            during_rule(story_key)
        return {"action": "park_for_human", "rationale": "synthetic"}

    monkeypatch.setattr(triage_mod, "rule_on_story", _rule)


def _operator_edit(manifest_path, key, **fields):
    """Write ``fields`` onto story ``key`` the way an operator's command lands on disk."""

    def _edit(_key):
        on_disk = _read(manifest_path)
        for field, value in fields.items():
            if value is _ABSENT:
                on_disk["stories"][key].pop(field, None)
            else:
                on_disk["stories"][key][field] = value
        _write(manifest_path, on_disk)

    return _edit



def test_should_keep_operator_status_brief_and_absent_park_reason_when_ruling_parks_story(
    monkeypatch, manifest_path
):
    _write(manifest_path, {"stories": {"A": _failed()}})
    operator_write = _operator_edit(
        manifest_path,
        "A",
        status="changes_requested",
        agent_instructions=LONG_BRIEF,
        parked_reason=_ABSENT,
    )
    _stub_ruling(monkeypatch, operator_write)

    result = triage_mod.run_triage_sweep(PLAN_NAME)

    assert result["ok"] is True
    persisted = _read(manifest_path)["stories"]["A"]
    assert persisted["status"] == "changes_requested"
    assert persisted["agent_instructions"] == LONG_BRIEF
    assert "parked_reason" not in persisted


def test_should_not_undo_operator_removal_of_triage_attempts(monkeypatch, manifest_path):
    _write(manifest_path, {"stories": {"A": _parked()}})
    _stub_ruling(monkeypatch, _operator_edit(manifest_path, "A", triage_attempts=_ABSENT))

    triage_mod.run_triage_sweep(PLAN_NAME)

    assert "triage_attempts" not in _read(manifest_path)["stories"]["A"]


def test_should_save_sweep_park_when_nothing_else_wrote_the_story(monkeypatch, manifest_path):
    _write(manifest_path, {"stories": {"A": _failed()}})
    _stub_ruling(monkeypatch)

    triage_mod.run_triage_sweep(PLAN_NAME)

    persisted = _read(manifest_path)["stories"]["A"]
    assert persisted["status"] == "parked"
    assert persisted["parked_reason"] == "parked for human: synthetic"


def test_should_keep_both_changes_when_operator_wrote_an_unrelated_field(
    monkeypatch, manifest_path
):
    _write(manifest_path, {"stories": {"A": _parked()}})
    _stub_ruling(monkeypatch, _operator_edit(manifest_path, "A", operator_note="checked"))

    triage_mod.run_triage_sweep(PLAN_NAME)

    persisted = _read(manifest_path)["stories"]["A"]
    assert persisted["operator_note"] == "checked"
    assert persisted["triage_attempts"] == 1


def test_should_keep_none_written_by_operator_over_sweep_change_from_absent():
    on_disk = {"stories": {"A": {"status": "parked", "parked_reason": None}}}
    initial = {"stories": {"A": {"status": "parked"}}}
    current = {"stories": {"A": {"status": "parked", "parked_reason": "sweep"}}}

    merged = _merge_sweep_changes(on_disk, initial, current, PLAN_NAME)

    assert merged["stories"]["A"]["parked_reason"] is None


def test_should_keep_absence_left_by_operator_over_sweep_change_from_none():
    on_disk = {"stories": {"A": {"status": "parked"}}}
    initial = {"stories": {"A": {"status": "parked", "parked_reason": None}}}
    current = {"stories": {"A": {"status": "parked", "parked_reason": "sweep"}}}

    merged = _merge_sweep_changes(on_disk, initial, current, PLAN_NAME)

    assert "parked_reason" not in merged["stories"]["A"]


def test_should_write_sweep_change_when_stored_none_still_equals_sweep_start():
    on_disk = {"stories": {"A": {"status": "parked", "parked_reason": None}}}
    initial = {"stories": {"A": {"status": "parked", "parked_reason": None}}}
    current = {"stories": {"A": {"status": "parked", "parked_reason": "sweep"}}}

    merged = _merge_sweep_changes(on_disk, initial, current, PLAN_NAME)

    assert merged["stories"]["A"]["parked_reason"] == "sweep"


def test_should_keep_stored_story_whole_and_log_one_warning_when_another_writer_moved_status(
    caplog,
):
    on_disk = {"stories": {"A": {"status": "changes_requested", "agent_instructions": LONG_BRIEF}}}
    initial = {"stories": {"A": {"status": "failed", "agent_instructions": SHORT_BRIEF}}}
    current = {"stories": {"A": {"status": "parked", "agent_instructions": SHORT_BRIEF}}}

    with caplog.at_level(logging.WARNING, logger="pipeline.triage_sweep_helpers"):
        merged = _merge_sweep_changes(on_disk, initial, current, PLAN_NAME)

    assert merged["stories"]["A"] == {"status": "changes_requested", "agent_instructions": LONG_BRIEF}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].plan == PLAN_NAME
    assert warnings[0].story == "A"
    assert warnings[0].stored_status == "changes_requested"
    assert warnings[0].sweep_status == "parked"


# ---------------------------------------------------------------------------
# Merge phase: a save based on a copy read before an operator's unblock_story.
# ---------------------------------------------------------------------------


def _merge_manifest(**story_over):
    story = {
        "summary": "pr open story",
        "status": "pr_open",
        "worktree": "/nonexistent-operator-wins-worktree",
        "dependencies": [],
        "agent_instructions": SHORT_BRIEF,
    }
    story.update(story_over)
    return {"owner": "https://idp#alice", "stories": {"K": story}}


def test_should_refuse_merge_phase_save_based_on_copy_read_before_unblock(
    plan_dir, monkeypatch
):
    from pipeline import bound_records

    monkeypatch.delenv(ENFORCE_ENV, raising=False)
    monkeypatch.setenv(plan_approval.APPROVAL_ENV, "1")
    monkeypatch.setattr(unpark_mod, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr(unpark_mod, "_record_resolution", lambda *a, **k: None)
    monkeypatch.setattr(adv, "_notify_user", lambda *a, **k: None)
    store = server._store
    store.save_manifest(PLAN_NAME, _merge_manifest())

    def _operator_unblocks_then_merge_declines(story):
        with bind_principal(ALICE):
            unblocked = lifecycle.unblock_story(
                plan_name=PLAN_NAME, story_key="K", clear_fields=[], note=NOTE
            )
        assert unblocked["ok"] is True, unblocked
        return {"action": "park", "reason": "needs human review"}

    monkeypatch.setattr(adv, "_merge_decision", _operator_unblocks_then_merge_declines)

    summary = {"parked": [], "notify": [], "failed": [], "merged": [], "ci_pending": []}
    with pytest.raises(StaleManifestError):
        adv._adjudicate_merges(PLAN_NAME, summary)

    stored = bound_records.get_manifest(store, PLAN_NAME)["stories"]["K"]
    assert NOTE in stored["agent_instructions"]
