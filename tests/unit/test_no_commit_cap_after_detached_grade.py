"""tll-01: a story whose detached grade was collected in the same
``check_story_status`` call must still be saved on a fresh copy when the
post-grade logic parks it or hands it back.

``_detached_grade_lifecycle`` persists the grade (a new store revision) before
the post-grade logic runs, so the caller's pre-read manifest is stale. Saving
that manifest raises ``StaleManifestError`` and the tick livelocks. Each test
drives the real ``check_story_status`` through a dead pid with a finished
grade recorded on the story, and asserts the STORED story, not the return
value alone.
"""
from datetime import UTC, datetime

from pipeline import bound_records, no_progress
from pipeline import persistence as ppers
from pipeline import server as p
from tests.unit._pipeline_mcp_server_test_helpers import (  # noqa: F401
    _clear_caches,
    _hermetic_ollama_seams,
    _isolate_usage_state,
    _plane_configured,
    _read_manifest,
    _write_manifest,
)

PLAN = "plan"
KEY = "S1"
HEAD_SHA = "abc123"
DEAD_PID = 4242
DEAD_GRADE_PID = 424242
DONE_CONFLICT = "SCOPE-CONFLICT: pipeline/a.py :: needs a change here"
CAPACITY_LOG = "[boot] model=x\nClaude usage limit reached. Reset at 3pm.\n"
TRANSPORT_LOG = (
    "[boot] model=x\n"
    "[step 0] LLM call failed: Client error '429 Too Many Requests' for url 'http://h/x'\n"
    "retrying later\n"
)
BASELINE_VALUE = {"cmd": "pytest -q", "returncode": 0}


class _Result:
    def __init__(self, stdout="", returncode=0):
        self.stdout = stdout
        self.stderr = ""
        self.returncode = returncode


def _setup(tmp_path, monkeypatch, *, rework_attempts=1, auto_escalate=False,
           agent_log="[step 1] bash: pytest -q\n", baseline_writer=None):
    """A dispatched story on tests_passed-bound HEAD with a finished grade.

    ``check_story_status`` collects the grade (fake collector: rc 0), so the
    post-grade logic runs with HEAD == ``last_reviewed_sha``. Returns the
    plan directory, the worktree and the list of detached-grade starts.
    """
    plan_dir = tmp_path / "plans"
    plan_dir.mkdir()
    monkeypatch.setattr(p, "PLAN_DIR", plan_dir)
    monkeypatch.setattr(ppers, "PLAN_DIR", plan_dir)
    worktree = plan_dir / "wt"
    worktree.mkdir()
    (worktree / "agent.log").write_text(agent_log)
    story = {
        "summary": "thing",
        "status": "in_progress",
        "pid": DEAD_PID,
        "worktree": str(worktree),
        "rework_attempts": rework_attempts,
        "last_reviewed_sha": HEAD_SHA,
        "agent_instructions": "GOAL: build the thing.",
        "grading_pid": DEAD_GRADE_PID,
        "grading_started_at": datetime.now(UTC).isoformat(),
        "grading_result_path": str(worktree / "grade.json"),
    }
    _write_manifest(plan_dir, PLAN, {KEY: story})

    monkeypatch.setattr(
        p.os, "kill",
        lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError()))
    monkeypatch.setattr(p, "detect_test_command", lambda wt: (wt, ["true"]))
    monkeypatch.setattr(p, "_default_branch", lambda: "main")
    monkeypatch.setattr(p, "_run_lint_gate", lambda wt, env: None)
    monkeypatch.setattr(p, "_find_dead_new_functions", lambda wt, branch: [])
    monkeypatch.setattr(ppers, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr(p, "_auto_escalation_enabled", lambda: auto_escalate)
    monkeypatch.setattr(no_progress.usage_cooldown, "trip", lambda *a, **k: None)
    monkeypatch.setattr(no_progress.usage_transitions, "announce", lambda *a, **k: None)

    if baseline_writer is None:
        monkeypatch.setattr(p, "_worktree_has_new_commits", lambda *a, **k: True)
    else:
        monkeypatch.setattr(p, "_worktree_has_new_commits", baseline_writer)

    def run_mock(*args, **kwargs):
        if "rev-parse" in args[0]:
            return _Result(stdout=HEAD_SHA + "\n")
        return _Result()

    monkeypatch.setattr(p.subprocess, "run", run_mock)

    def collect(pid, result_path):
        assert pid == DEAD_GRADE_PID
        return {"returncode": 0, "stdout": "1 passed\n", "stderr": ""}

    monkeypatch.setattr(p, "collect_detached_grade", collect, raising=False)

    starts = []

    def start(*args, **kwargs):
        starts.append((args, kwargs))
        return DEAD_GRADE_PID + 1

    monkeypatch.setattr(p, "start_detached_grade", start, raising=False)
    monkeypatch.setattr(p, "diagnose_failure", lambda *a, **k: "diagnosis")
    return plan_dir, worktree, starts


def _stored_story(plan_dir):
    return _read_manifest(plan_dir, PLAN)["stories"][KEY]


# ---------- the reproducing case: budget exhausted after a collected grade ----------

def test_exhausted_budget_after_collected_grade_parks_the_stored_story(
    tmp_path, monkeypatch,
):
    """The cap branch must save on a fresh copy: the parked status, the
    incremented attempt count and the reason all reach the store."""
    plan_dir, _worktree, _starts = _setup(tmp_path, monkeypatch, rework_attempts=1)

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
    plan_dir, _worktree, _starts = _setup(
        tmp_path, monkeypatch, rework_attempts=1, auto_escalate=True)

    result = p.check_story_status(PLAN, KEY)

    assert result == {
        "status": "changes_requested",
        "reason": "no_new_commit_escalated_to_claude",
    }
    stored = _stored_story(plan_dir)
    assert stored["status"] == "changes_requested"
    assert stored["escalated"] is True
    assert stored["backend"] == "claude"


def test_second_check_on_a_parked_story_starts_no_new_grade(
    tmp_path, monkeypatch,
):
    """Once parked, the story has no grading bookkeeping left: a later tick
    must not spawn another detached grade for it."""
    plan_dir, _worktree, starts = _setup(tmp_path, monkeypatch, rework_attempts=1)
    p.check_story_status(PLAN, KEY)

    second = p.check_story_status(PLAN, KEY)

    assert second["status"] == "parked"
    assert starts == []
    assert _stored_story(plan_dir)["status"] == "parked"


def test_field_another_writer_added_before_the_park_survives_the_save(
    tmp_path, monkeypatch,
):
    """A baseline recorded by another writer after the caller's load must not
    be erased by the parking save."""

    def other_writer_then_commits(*args, **kwargs):
        fresh = p._store.get_manifest(PLAN)
        fresh["stories"][KEY]["baseline_test_check"] = BASELINE_VALUE
        bound_records.put_manifest(p._store, PLAN, fresh)
        return True

    plan_dir, _worktree, _starts = _setup(
        tmp_path, monkeypatch, rework_attempts=1,
        baseline_writer=other_writer_then_commits)

    result = p.check_story_status(PLAN, KEY)

    assert result["status"] == "parked"
    stored = _stored_story(plan_dir)
    assert stored["status"] == "parked"
    assert stored["baseline_test_check"] == BASELINE_VALUE


def test_below_the_cap_no_new_commit_stays_changes_requested(
    tmp_path, monkeypatch,
):
    """Below the cap the story goes back for a rework, as before."""
    plan_dir, _worktree, _starts = _setup(tmp_path, monkeypatch, rework_attempts=0)

    result = p.check_story_status(PLAN, KEY)

    assert result == {
        "status": "changes_requested",
        "reason": "no_new_commit_since_last_review",
    }
    stored = _stored_story(plan_dir)
    assert stored["status"] == "changes_requested"
    assert stored["rework_attempts"] == 1


# ---------- the other no-progress saves, after a collected grade ----------

def test_capacity_wait_after_collected_grade_is_stored(tmp_path, monkeypatch):
    """_wait_for_capacity saves on a fresh copy: the wait is stored."""
    plan_dir, _worktree, _starts = _setup(
        tmp_path, monkeypatch, rework_attempts=0, agent_log=CAPACITY_LOG)

    result = p.check_story_status(PLAN, KEY)

    assert result == {"status": "changes_requested", "reason": "usage_capacity"}
    stored = _stored_story(plan_dir)
    assert stored["status"] == "changes_requested"
    assert stored["capacity_waits"] == 1


def test_transport_retry_after_collected_grade_is_stored(tmp_path, monkeypatch):
    """_retry_transport saves on a fresh copy: the retry is stored."""
    plan_dir, _worktree, _starts = _setup(
        tmp_path, monkeypatch, rework_attempts=0, agent_log=TRANSPORT_LOG)

    result = p.check_story_status(PLAN, KEY)

    assert result == {"status": "changes_requested", "reason": "transport_failure"}
    stored = _stored_story(plan_dir)
    assert stored["status"] == "changes_requested"
    assert stored["transport_retries"] == 1


def test_scope_conflict_park_after_collected_grade_is_stored(tmp_path, monkeypatch):
    """park_for_scope_conflict saves on a fresh copy: the park is stored."""
    plan_dir, _worktree, _starts = _setup(
        tmp_path, monkeypatch, rework_attempts=0,
        agent_log=f"[step 1] bash: pytest -q\n[step 4] DONE: {DONE_CONFLICT}\n")

    result = p.check_story_status(PLAN, KEY)

    assert result == {"status": "parked", "reason": "scope_conflict"}
    stored = _stored_story(plan_dir)
    assert stored["status"] == "parked"
    assert stored["scope_conflict"]["paths"] == ["pipeline/a.py"]
