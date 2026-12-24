"""A watchdog stop that is saved is written to the audit stream with its actor.

The dispatch watchdog stops a hung agent from the scheduler's tick and from a
caller of the ``check_story_status`` tool. Each saved stop writes one
``story.watchdog_stop`` record naming the plan, the story and the principal
that was acting. A check that stops nothing, or a stop that was not saved,
writes none. A failure to write the record is logged and the stop stands.

The registered tool is called through the MCP registry so the wiring is graded,
not only the wrapper. The agent is a disposable child process: the real
terminate signals it, never the test's own pid.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta

import pytest

from app.identity import LOCAL_OPERATOR, Principal
from pipeline import bound_records, checkpoint, host_state, story_status_liveness
from pipeline import server as p
from pipeline.actor import bind_principal
from pipeline.manifest_revision import StaleManifestError

PLAN = "watchdog-audit-plan"
STORY = "S1"
THREAD_BOUND_SECONDS = 10
# Older than any configured stale-activity threshold, so the watchdog fires
# without the test stubbing the threshold on the server module.
STALE_LOG_AGE_SECONDS = 30 * 24 * 3600
STOP_ACTION = "story.watchdog_stop"

OWNER = Principal(subject="alice", auth_method="oidc")
NON_OWNER = Principal(subject="bob", auth_method="oidc")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.setenv("PIPELINE_COMMAND_LOCK_WAIT_SECONDS", "0")
    monkeypatch.delenv("PIPELINE_POLICY_ENFORCE", raising=False)


@pytest.fixture
def host_root(tmp_path, monkeypatch):
    root = tmp_path / "host"
    monkeypatch.setattr(host_state, "_ROOT", root)
    return root


@pytest.fixture
def child():
    """A disposable agent process; killed in teardown whatever the test did."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    yield proc
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=THREAD_BOUND_SECONDS)


class _SixtyDaysLater(datetime):
    """The liveness clock, sixty days on: a quiet agent is past any threshold."""

    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + timedelta(days=60)


@pytest.fixture
def stale_clock(monkeypatch):
    monkeypatch.setattr(story_status_liveness, "datetime", _SixtyDaysLater)


def _registered_tool():
    return p.mcp._tool_manager._tools["check_story_status"].fn


def _write_manifest(plan_dir, stories, owner="alice"):
    path = plan_dir / f"{PLAN}.manifest.json"
    path.write_text(
        json.dumps({"name": PLAN, "owner": owner, "stories": stories, "role_config": {}})
    )
    return path


def _git_worktree(path):
    """A worktree the real WIP commit can run in."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "commit", "-q", "--allow-empty", "-m", "base"],
        cwd=path, check=True,
    )
    return path


def _running_story(pid, worktree):
    return {
        "status": "in_progress",
        "pid": pid,
        "dispatched_at": datetime.now(UTC).isoformat(),
        "worktree": str(worktree),
    }


def _hung_story(child, tmp_path):
    """A story whose agent is quiet past the watchdog threshold (see stale_clock)."""
    worktree = _git_worktree(tmp_path / "wt")
    agent_log = worktree / "agent.log"
    agent_log.write_text("step 1 ok\n", encoding="utf-8")
    mtime = time.time() - STALE_LOG_AGE_SECONDS
    os.utime(agent_log, (mtime, mtime))
    return _running_story(child.pid, worktree)


def _read_story(plan_dir):
    return json.loads((plan_dir / f"{PLAN}.manifest.json").read_bytes())["stories"][STORY]


def _stop_records(plan_dir):
    """The watchdog-stop records only: the audit stream is cumulative across stories."""
    path = plan_dir / f"{PLAN}.audit.jsonl"
    if not path.exists():
        return []
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    return [record for record in records if record.get("action") == STOP_ACTION]


def _single_stop_record(plan_dir):
    records = _stop_records(plan_dir)
    assert len(records) == 1, records
    return records[0]


def _other_writer(change):
    """Stand in for another writer that commits while the stop's WIP commit runs."""

    def _commit(*args, **kwargs):
        fresh = bound_records.get_manifest(p._store, PLAN)
        change(fresh)
        bound_records.put_manifest(p._store, PLAN, fresh)
        return "abc123"

    return _commit


# ---------------------------------------------------------------------------
# one saved stop, one record, naming the acting principal
# ---------------------------------------------------------------------------


def test_the_plan_owner_stop_writes_one_record_naming_the_owner(
    plan_dir, host_root, child, tmp_path, stale_clock
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})

    with bind_principal(OWNER):
        _registered_tool()(PLAN, STORY)

    records = _stop_records(plan_dir)
    assert len(records) == 1
    assert records[0]["actor"] == "alice"


def test_the_stop_record_names_the_plan_and_the_story_with_outcome_stopped(
    plan_dir, host_root, child, tmp_path, stale_clock
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})

    with bind_principal(OWNER):
        _registered_tool()(PLAN, STORY)

    record = _single_stop_record(plan_dir)
    assert record["outcome"] == "stopped"
    assert record["target"] == {"plan": PLAN, "story": STORY}


def test_an_unbound_call_names_the_local_operator_as_actor(
    plan_dir, host_root, child, tmp_path, stale_clock
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})

    _registered_tool()(PLAN, STORY)

    record = _single_stop_record(plan_dir)
    assert record["actor"] == LOCAL_OPERATOR.subject


def test_a_check_of_a_running_agent_that_is_not_hung_writes_no_stop_record(
    plan_dir, host_root, child, tmp_path
):
    _write_manifest(plan_dir, {STORY: _running_story(child.pid, _git_worktree(tmp_path / "wt"))})

    with bind_principal(OWNER):
        _registered_tool()(PLAN, STORY)

    assert child.poll() is None
    assert _stop_records(plan_dir) == []


def test_a_stop_saved_onto_a_plan_changed_meanwhile_writes_exactly_one_record(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})
    monkeypatch.setattr(
        checkpoint,
        "_commit_wip",
        _other_writer(lambda m: m["stories"][STORY].update(agent_instructions="new")),
    )

    with bind_principal(OWNER), pytest.raises(StaleManifestError):
        _registered_tool()(PLAN, STORY)

    assert child.wait(THREAD_BOUND_SECONDS) == -signal.SIGTERM
    assert len(_stop_records(plan_dir)) == 1


def test_a_stop_that_was_not_saved_writes_no_record(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})
    monkeypatch.setattr(
        checkpoint,
        "_commit_wip",
        _other_writer(lambda m: m["stories"][STORY].update(status="done")),
    )

    with bind_principal(OWNER), pytest.raises(StaleManifestError):
        _registered_tool()(PLAN, STORY)

    assert _stop_records(plan_dir) == []


def test_a_caller_who_may_not_act_writes_no_stop_record_and_the_agent_runs(
    plan_dir, host_root, child, tmp_path, stale_clock
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})

    with bind_principal(NON_OWNER):
        _registered_tool()(PLAN, STORY)

    assert child.poll() is None
    assert _stop_records(plan_dir) == []


# ---------------------------------------------------------------------------
# a failure to write the record is logged and the stop stands
# ---------------------------------------------------------------------------


def test_a_failing_audit_write_still_reports_the_stop_and_saves_it(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})

    def _refuse(*args, **kwargs):
        raise RuntimeError("secret detail")

    monkeypatch.setattr("pipeline.story_status_authz.record_audit", _refuse)

    with bind_principal(OWNER):
        result = _registered_tool()(PLAN, STORY)

    assert result["watchdog_killed"] is True
    assert child.wait(THREAD_BOUND_SECONDS) == -signal.SIGTERM
    assert _read_story(plan_dir)["status"] == "interrupted"


def test_a_failing_audit_write_is_logged_once_by_exception_type_only(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch, caplog
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})

    def _refuse(*args, **kwargs):
        raise RuntimeError("secret detail")

    monkeypatch.setattr("pipeline.story_status_authz.record_audit", _refuse)

    with bind_principal(OWNER), caplog.at_level(logging.WARNING, logger="pipeline"):
        _registered_tool()(PLAN, STORY)

    warnings = [
        record for record in caplog.records
        if record.name == "pipeline" and record.levelno == logging.WARNING
        and "watchdog" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "RuntimeError" in warnings[0].getMessage()
    assert "secret detail" not in caplog.text
