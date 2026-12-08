"""tll-01: a story whose detached grade was collected in the same
``check_story_status`` call must still be saved on a fresh copy when the
post-grade logic parks it or hands it back.

``_detached_grade_lifecycle`` persists the grade (a new store revision) before
the post-grade logic runs, so the caller's pre-read manifest is stale. Saving
that manifest raises ``StaleManifestError`` and the tick livelocks. Each test
drives the real ``check_story_status`` through a dead pid with a finished
grade recorded on the story, and asserts the STORED story, not the return
value alone.

The setup is the one ``test_no_commit_rework_fresh_context`` already uses, so
this file adds no test seams of its own: the grade is collected from a real
result file, not a stubbed collector.
"""
import json
from datetime import UTC, datetime

import pytest

from pipeline import (
    bound_records,
    detached_grade,
    no_progress,
    usage_cooldown,
    usage_transitions,
)
from pipeline import server as p
from tests.unit._pipeline_mcp_server_test_helpers import (  # noqa: F401
    _clear_caches,
    _hermetic_ollama_seams,
    _isolate_usage_state,
    _plane_configured,
    _read_manifest,
    _write_manifest,
)
from tests.unit.test_dead_pid_detached_grading import _install_collect_spy
from tests.unit.test_no_commit_rework_fresh_context import _no_new_commit_setup

PLAN = "plan"
KEY = "S1"
DEAD_GRADE_PID = 424242
CAPACITY_LOG = "[boot] model=x\nClaude usage limit reached. Reset at 3pm.\n"
BASELINE_VALUE = {"cmd": "pytest -q", "returncode": 0}
# Captured at import, before any fixture patches the latch, so a test can run the real trip.
_REAL_COOLDOWN_TRIP = usage_cooldown.trip
_REAL_COOLDOWN_PATH = usage_cooldown._cooldown_path()


@pytest.fixture
def cooldown_trips(tmp_path, monkeypatch):
    """Keep the usage cooldown latch and its announcement off the live home.

    `_isolate_usage_state` repoints only pipeline.usage.USAGE_STATE_PATH;
    usage_cooldown holds its own copy, so an unpatched trip would write the
    live ~/.claude/usage_cooldown.json. Repoint that copy too, and record the
    trip and the announcement instead of performing them.
    """
    monkeypatch.setattr(usage_cooldown, "USAGE_STATE_PATH", tmp_path / "usage.json")
    trips = []
    monkeypatch.setattr(usage_cooldown, "trip", lambda *a, **k: trips.append((a, k)))
    monkeypatch.setattr(usage_transitions, "announce", lambda *a, **k: None)
    return trips


@pytest.fixture(autouse=True)
def _isolate_cooldown_latch(cooldown_trips):
    return cooldown_trips


def _collected_grade_setup(tmp_path, monkeypatch, *, rework_attempts=1, auto_escalate=False):
    """The shared no-new-commit setup, plus a finished detached grade.

    The grade's pid is dead and its result file holds a passing run. The real
    collector is reached through the spy helper, which is how the grade is
    collected under pytest, where the server hides the collector export. The
    post-grade logic then runs with HEAD == ``last_reviewed_sha``. Returns
    ``(plan_dir, worktree)``.
    """
    plan_dir, worktree, _calls = _no_new_commit_setup(
        tmp_path, monkeypatch, rework_attempts=rework_attempts,
        auto_escalate=auto_escalate)
    _install_collect_spy(monkeypatch)
    result_path = worktree / "grade.json"
    result_path.write_text(json.dumps(
        {"returncode": 0, "stdout": "1 passed\n", "stderr": ""}))
    manifest = _read_manifest(plan_dir, PLAN)
    manifest["stories"][KEY].update({
        "grading_pid": DEAD_GRADE_PID,
        "grading_started_at": datetime.now(UTC).isoformat(),
        "grading_result_path": str(result_path),
    })
    _write_manifest(plan_dir, PLAN, manifest["stories"])
    return plan_dir, worktree


def _stored_story(plan_dir):
    return _read_manifest(plan_dir, PLAN)["stories"][KEY]


# ---------- the reproducing case: budget exhausted after a collected grade ----------

def test_exhausted_budget_after_collected_grade_parks_the_stored_story(
    tmp_path, monkeypatch,
):
    """The cap branch must save on a fresh copy: the parked status, the
    incremented attempt count and the reason all reach the store."""
    plan_dir, _worktree = _collected_grade_setup(tmp_path, monkeypatch)

    result = p.check_story_status(PLAN, KEY)

    assert result == {"status": "parked", "reason": "no_new_commit_rework_budget_exhausted"}
    stored = _stored_story(plan_dir)
    assert stored["status"] == "parked"
    assert stored["rework_attempts"] == 2
    assert stored["parked_reason"].startswith("no new commit after 2 rework redispatches")
    assert "grading_pid" not in stored
    assert "grading_started_at" not in stored
    assert "grading_result_path" not in stored


def test_exhausted_budget_after_collected_grade_escalates_the_stored_story(
    tmp_path, monkeypatch,
):
    """With auto-escalation on, the same cap hands the stored story to Claude."""
    plan_dir, _worktree = _collected_grade_setup(
        tmp_path, monkeypatch, rework_attempts=1, auto_escalate=True)

    result = p.check_story_status(PLAN, KEY)

    assert result == {
        "status": "changes_requested",
        "reason": "no_new_commit_escalated_to_claude",
    }
    stored = _stored_story(plan_dir)
    assert stored["status"] == "changes_requested"
    assert stored["rework_attempts"] == 2
    assert "grading_pid" not in stored
    assert "grading_result_path" not in stored


def test_second_check_on_a_parked_story_starts_no_new_grade(
    tmp_path, monkeypatch,
):
    """Once parked, the story has no grading bookkeeping left: a later tick
    must not record another detached grade for it."""
    plan_dir, _worktree = _collected_grade_setup(tmp_path, monkeypatch)
    p.check_story_status(PLAN, KEY)

    second = p.check_story_status(PLAN, KEY)

    assert second["status"] == "parked"
    stored = _stored_story(plan_dir)
    assert stored["status"] == "parked"
    assert "grading_pid" not in stored


def test_field_another_writer_added_before_the_park_survives_the_save(
    tmp_path, monkeypatch,
):
    """A baseline another writer records after the caller's load must not be
    erased by the parking save. The writer runs inside the grade collection,
    which sits between the load and the post-grade save."""
    plan_dir, _worktree = _collected_grade_setup(tmp_path, monkeypatch)
    real_apply_watchdog = detached_grade._grade_apply_watchdog

    def other_writer_then_apply_watchdog(story, collected, fail_closed):
        fresh = bound_records.get_manifest(p._store, PLAN)
        fresh["stories"][KEY]["baseline_test_check"] = BASELINE_VALUE
        bound_records.put_manifest(p._store, PLAN, fresh)
        return real_apply_watchdog(story, collected, fail_closed)

    monkeypatch.setattr(
        detached_grade, "_grade_apply_watchdog", other_writer_then_apply_watchdog)

    result = p.check_story_status(PLAN, KEY)

    assert result == {"status": "parked", "reason": "no_new_commit_rework_budget_exhausted"}
    stored = _stored_story(plan_dir)
    assert stored["status"] == "parked"
    assert stored["baseline_test_check"] == BASELINE_VALUE


def test_below_the_cap_no_new_commit_stays_changes_requested(
    tmp_path, monkeypatch,
):
    """Below the cap the story goes back for a rework, as before."""
    plan_dir, _worktree = _collected_grade_setup(tmp_path, monkeypatch, rework_attempts=0)

    result = p.check_story_status(PLAN, KEY)

    assert result == {
        "status": "changes_requested",
        "reason": "no_new_commit_since_last_review",
    }
    stored = _stored_story(plan_dir)
    assert stored["status"] == "changes_requested"
    assert stored["rework_attempts"] == 1


# ---------- the capacity wait: the usage latch stays off the live home ----------

def test_capacity_wait_with_the_real_trip_writes_only_the_isolated_latch(
    tmp_path, monkeypatch,
):
    """Even an unpatched trip cannot reach the live latch file: it writes the
    isolated copy under tmp_path, and the live path is left as it was."""
    plan_dir, worktree, _calls = _no_new_commit_setup(
        tmp_path, monkeypatch, rework_attempts=0)
    (worktree / "agent.log").write_text(CAPACITY_LOG)
    monkeypatch.setattr(usage_cooldown, "trip", _REAL_COOLDOWN_TRIP)
    live_before = _REAL_COOLDOWN_PATH.read_bytes() if _REAL_COOLDOWN_PATH.exists() else None
    manifest = _read_manifest(plan_dir, PLAN)

    no_progress.classify_no_progress(
        PLAN, KEY, manifest["stories"][KEY], str(worktree), manifest)

    isolated = tmp_path / "usage_cooldown.json"
    assert usage_cooldown._cooldown_path() == isolated
    assert isolated.exists()
    live_after = _REAL_COOLDOWN_PATH.read_bytes() if _REAL_COOLDOWN_PATH.exists() else None
    assert live_after == live_before
