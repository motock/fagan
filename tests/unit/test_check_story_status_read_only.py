"""The ``check_story_status`` tool acts only for a caller who may dispatch and interrupt.

The tool can stop a hung agent, and grades and saves the story. A caller who
may see the plan but may not both ``plan:dispatch`` and ``story:interrupt`` on
it is given the stored status and nothing else happens. The scheduler's own
call, and the plan owner, the local operator and the reserved scheduler, keep
the normal check.

The registered tool is called through the MCP registry so the wiring is graded,
not only the wrapper. The agent is a disposable child process: the real
terminate signals it, never the test's own pid.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from app.identity import ROLE_APPROVER, SYSTEM_SCHEDULER, SYSTEM_WORKER, Principal
from pipeline import (
    authorization,
    bound_records,
    concurrency,
    host_state,
    story_status_liveness,
)
from pipeline import server as p
from pipeline.actor import bind_namespace_roles, bind_principal

PLAN = "read-only-plan"
STORY = "S1"
THREAD_BOUND_SECONDS = 10
# Older than any configured stale-activity threshold, so the watchdog fires
# without the test stubbing the threshold on the server module.
STALE_LOG_AGE_SECONDS = 30 * 24 * 3600
LOCKED_REPLY_KEYS = {"ok", "skipped", "retry_after_seconds", "reason"}
READ_ONLY_KEYS = {"status", "acted", "reason"}

OWNER = Principal(subject="alice", auth_method="oidc")
NON_OWNER = Principal(subject="bob", auth_method="oidc")
TEAM_APPROVER = Principal(subject="carol", auth_method="oidc")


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


def _manifest_bytes(plan_dir):
    return (plan_dir / f"{PLAN}.manifest.json").read_bytes()


def _read_story(plan_dir):
    return json.loads(_manifest_bytes(plan_dir))["stories"][STORY]


def _hold_plan_lock_in_another_thread(plan_name):
    """Hold the plan lock from a second thread until the returned event is set."""
    held = threading.Event()
    release = threading.Event()

    def _holder():
        with concurrency._plan_lock(plan_name) as acquired:
            assert acquired
            held.set()
            release.wait(THREAD_BOUND_SECONDS)

    thread = threading.Thread(target=_holder)
    thread.start()
    assert held.wait(THREAD_BOUND_SECONDS), "the holder thread never took the plan lock"
    return thread, release


def _snapshot(root):
    return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}


# ---------------------------------------------------------------------------
# a caller who may not dispatch and interrupt gets the stored status only
# ---------------------------------------------------------------------------


def test_a_non_owner_gets_exactly_the_read_only_keys(plan_dir, host_root, child, tmp_path):
    _write_manifest(plan_dir, {STORY: _running_story(child.pid, tmp_path / "wt")})

    with bind_principal(NON_OWNER):
        result = _registered_tool()(PLAN, STORY)

    assert set(result) == READ_ONLY_KEYS
    assert result["status"] == "in_progress"
    assert result["acted"] is False


def test_a_non_owner_does_not_stop_a_hung_agent(
    plan_dir, host_root, child, tmp_path, stale_clock
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})
    before = _manifest_bytes(plan_dir)

    with bind_principal(NON_OWNER):
        _registered_tool()(PLAN, STORY)

    assert child.poll() is None
    assert _manifest_bytes(plan_dir) == before


def test_a_non_owner_does_not_grade_a_finished_agent(plan_dir, host_root, tmp_path):
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait(THREAD_BOUND_SECONDS)
    story = _running_story(finished.pid, _git_worktree(tmp_path / "wt"))
    _write_manifest(plan_dir, {STORY: story})
    before = _manifest_bytes(plan_dir)

    with bind_principal(NON_OWNER):
        _registered_tool()(PLAN, STORY)

    assert _manifest_bytes(plan_dir) == before
    assert "grading_pid" not in _read_story(plan_dir)


def test_a_team_approver_does_not_stop_a_hung_agent(
    plan_dir, host_root, child, tmp_path, stale_clock
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})

    with bind_namespace_roles(frozenset({ROLE_APPROVER})), bind_principal(TEAM_APPROVER):
        result = _registered_tool()(PLAN, STORY)

    assert set(result) == READ_ONLY_KEYS
    assert result["acted"] is False
    assert child.poll() is None


def test_a_reserved_worker_principal_gets_the_read_only_reply(
    plan_dir, host_root, child, tmp_path, stale_clock
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})

    with bind_principal(SYSTEM_WORKER):
        result = _registered_tool()(PLAN, STORY)

    assert result["acted"] is False
    assert child.poll() is None


def test_an_agent_outside_the_plans_team_gets_the_read_only_reply(
    plan_dir, host_root, child, tmp_path, stale_clock
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})
    outsider = Principal(
        subject="agent-7", auth_method="oidc", principal_type="agent", team_scope="org/other"
    )

    with bind_principal(outsider):
        result = _registered_tool()(PLAN, STORY)

    assert result["acted"] is False
    assert child.poll() is None


# ---------------------------------------------------------------------------
# a caller who may act gets the normal check
# ---------------------------------------------------------------------------


def test_the_plan_owner_stops_a_hung_agent_and_gets_the_normal_check(
    plan_dir, host_root, child, tmp_path, stale_clock
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})

    with bind_principal(OWNER):
        result = _registered_tool()(PLAN, STORY)

    assert "acted" not in result
    assert child.wait(THREAD_BOUND_SECONDS) == -signal.SIGTERM
    assert _read_story(plan_dir)["status"] == "interrupted"


def test_the_unbound_local_operator_gets_the_normal_check(
    plan_dir, host_root, child, tmp_path, stale_clock
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})

    result = _registered_tool()(PLAN, STORY)

    assert "acted" not in result
    assert child.wait(THREAD_BOUND_SECONDS) == -signal.SIGTERM
    assert _read_story(plan_dir)["status"] == "interrupted"


def test_the_scheduler_name_acts_for_a_non_owner_bound_principal(
    plan_dir, host_root, child, tmp_path, stale_clock
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})

    with bind_principal(NON_OWNER):
        result = p.check_story_status(PLAN, STORY)

    assert "acted" not in result
    assert child.wait(THREAD_BOUND_SECONDS) == -signal.SIGTERM


def test_the_reserved_scheduler_gets_the_normal_check(
    plan_dir, host_root, child, tmp_path, stale_clock
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})

    with bind_principal(SYSTEM_SCHEDULER):
        result = _registered_tool()(PLAN, STORY)

    assert "acted" not in result
    assert child.wait(THREAD_BOUND_SECONDS) == -signal.SIGTERM


# ---------------------------------------------------------------------------
# each action is needed: the check acts only when both are allowed
# ---------------------------------------------------------------------------


def _allow_only(allowed):
    def fake(action, *, plan_name, manifest):
        return action == allowed

    return fake


@pytest.mark.parametrize("allowed", ["plan:dispatch", "story:interrupt"])
def test_one_action_alone_is_read_only(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch, allowed
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})
    monkeypatch.setattr(
        "pipeline.story_status_authz.would_authorize", _allow_only(allowed)
    )

    with bind_principal(NON_OWNER):
        result = _registered_tool()(PLAN, STORY)

    assert result["acted"] is False
    assert child.poll() is None


def test_both_actions_allowed_acts(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})
    monkeypatch.setattr(
        "pipeline.story_status_authz.would_authorize",
        lambda action, *, plan_name, manifest: action in ("plan:dispatch", "story:interrupt"),
    )

    with bind_principal(NON_OWNER):
        result = _registered_tool()(PLAN, STORY)

    assert "acted" not in result
    assert child.wait(THREAD_BOUND_SECONDS) == -signal.SIGTERM


# ---------------------------------------------------------------------------
# failures and kill switches
# ---------------------------------------------------------------------------


class _RaisingPolicy:
    def allow(self, principal, action, resource=None):
        raise RuntimeError("policy backend unavailable")


def test_an_authorizer_that_raises_is_read_only(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})
    monkeypatch.setattr(authorization, "default_authorizer", lambda: _RaisingPolicy())

    with bind_principal(NON_OWNER):
        result = _registered_tool()(PLAN, STORY)

    assert result["acted"] is False
    assert child.poll() is None


def test_enforcement_off_gives_a_non_owner_the_normal_check(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})
    monkeypatch.setenv("PIPELINE_POLICY_ENFORCE", "off")

    with bind_principal(NON_OWNER):
        result = _registered_tool()(PLAN, STORY)

    assert "acted" not in result
    assert child.wait(THREAD_BOUND_SECONDS) == -signal.SIGTERM


# ---------------------------------------------------------------------------
# missing plan, unknown story, undispatched story: the check's own replies
# ---------------------------------------------------------------------------


def test_a_non_owner_asking_about_a_missing_plan_gets_plan_not_found(plan_dir, host_root):
    with bind_principal(NON_OWNER):
        result = _registered_tool()(PLAN, STORY)

    assert result == {"ok": False, "error": "Plan not found"}


def test_a_non_owner_asking_about_an_unknown_story_gets_not_dispatched(plan_dir, host_root):
    _write_manifest(plan_dir, {})

    with bind_principal(NON_OWNER):
        result = _registered_tool()(PLAN, STORY)

    assert result == {"ok": False, "error": "Story not dispatched"}


def test_a_non_owner_asking_about_a_story_with_no_pid_gets_not_dispatched(plan_dir, host_root):
    _write_manifest(plan_dir, {STORY: {"status": "in_progress"}})

    with bind_principal(NON_OWNER):
        result = _registered_tool()(PLAN, STORY)

    assert result == {"ok": False, "error": "Story not dispatched"}


# ---------------------------------------------------------------------------
# the lock still comes first, and the read-only reply leaves no trace
# ---------------------------------------------------------------------------


def test_while_the_lock_is_held_a_non_owner_gets_the_locked_reply_and_no_read(
    plan_dir, host_root, child, tmp_path, monkeypatch
):
    _write_manifest(plan_dir, {STORY: _running_story(child.pid, tmp_path / "wt")})
    reads = []
    real_get_manifest = bound_records.get_manifest

    def _spy(store, plan_name):
        reads.append(plan_name)
        return real_get_manifest(store, plan_name)

    monkeypatch.setattr(bound_records, "get_manifest", _spy)
    thread, release = _hold_plan_lock_in_another_thread(PLAN)
    try:
        with bind_principal(NON_OWNER):
            result = _registered_tool()(PLAN, STORY)
    finally:
        release.set()
        thread.join(THREAD_BOUND_SECONDS)

    assert set(result) == LOCKED_REPLY_KEYS
    assert result["skipped"] == "locked"
    assert reads == []


def test_the_read_only_reply_writes_no_denial_record(
    plan_dir, host_root, child, tmp_path
):
    _write_manifest(plan_dir, {STORY: _running_story(child.pid, tmp_path / "wt")})
    before = _snapshot(tmp_path)

    with bind_principal(NON_OWNER):
        result = _registered_tool()(PLAN, STORY)

    after = _snapshot(tmp_path)
    assert result["acted"] is False
    changed = [path for path in before if before[path] != after.get(path)]
    assert changed == []
    new_files = set(after) - set(before)
    # The call creates the plan's lock file under the host root and nothing else.
    assert all("lock" in path.name for path in new_files), sorted(new_files)
