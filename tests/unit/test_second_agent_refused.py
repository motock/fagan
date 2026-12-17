"""A second agent is refused while a story's recorded agent still runs in its worktree.

Positive evidence only: the recorded ``pid`` is a live, non-zombie process
whose working directory is inside the story's ``worktree``. Every refusal
path must leave the manifest byte-identical.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import pipeline.server  # noqa: F401  - imported first, per the pipeline test convention
from app.identity import Principal
from pipeline import advance_ready_dispatch as arw
from pipeline import authorization, concurrency, plan_approval, process_tree
from pipeline import dispatch_fence as fence
from pipeline import server_tools_lifecycle as lifecycle
from pipeline import unpark as unpark_mod
from pipeline.actor import bind_principal

PLAN = "forge"
KEY = "S1"
ALICE = Principal(subject="https://idp#alice", auth_method="oidc")

needs_proc = pytest.mark.skipif(
    not os.path.isdir("/proc/self"), reason="cwd probe needs /proc"
)


class _FakeStore:
    """In-memory stand-in for the plan store; records every save."""

    def __init__(self, manifest):
        self.manifest = manifest
        self.saves = 0

    def get_manifest(self, plan_name):
        return self.manifest

    def get_manifest_or_none(self, plan_name):
        return self.manifest

    def save_manifest(self, plan_name, manifest):
        self.saves += 1
        self.manifest = manifest

    @contextmanager
    def transaction(self, plan_name, wait_seconds=None):
        yield True

    def records(self):
        return _Records(self)


class _Records:
    """The namespaced read ``bound_records`` goes through."""

    def __init__(self, store):
        self._store = store

    def get_manifest(self, namespace, plan_name):
        return self._store.manifest


def _manifest(story: dict) -> dict:
    return {"plan": PLAN, "owner": ALICE.subject, "stories": {KEY: story}}


@pytest.fixture
def fake_store(monkeypatch):
    """Install a fresh fake store behind the lifecycle and CLI entry points."""

    def install(story: dict) -> _FakeStore:
        store = _FakeStore(_manifest(story))
        monkeypatch.setattr(lifecycle, "_store", store)
        monkeypatch.setattr(unpark_mod, "build_store", lambda: store)
        monkeypatch.setattr(authorization, "_load_manifest", lambda plan_name: store.manifest)
        return store

    return install


@pytest.fixture
def notices(monkeypatch):
    seen: list[dict] = []
    monkeypatch.setattr(
        unpark_mod,
        "_notify_user",
        lambda plan, message, **kw: seen.append({"plan": plan, "message": message, **kw}),
    )
    monkeypatch.setattr(unpark_mod, "_record_resolution", lambda *a, **k: None)
    monkeypatch.setattr(plan_approval, "approval_enabled", lambda: False)
    return seen


@pytest.fixture
def worktree(tmp_path):
    path = tmp_path / "wt"
    path.mkdir()
    return path


@pytest.fixture
def spawned():
    """Track child processes so every test reaps what it started."""
    procs: list[subprocess.Popen] = []
    yield procs
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def _spawn_sleeper(cwd, spawned) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], cwd=str(cwd)
    )
    spawned.append(proc)
    return proc


def _running_story(worktree, pid: int) -> dict:
    return {
        "summary": "s",
        "status": "parked",
        "worktree": str(worktree),
        "pid": pid,
        "agent_instructions": "Do the thing.",
        "files": ["a.py"],
        "rework_attempts": 3,
        "parked_reason": "x",
    }


# --- recorded_agent_is_running: plain-dict negatives (no process needed) ---


@pytest.mark.parametrize(
    "story",
    [
        {"worktree": "/tmp"},
        {"worktree": "/tmp", "pid": None},
        {"worktree": "/tmp", "pid": "123"},
        {"worktree": "/tmp", "pid": 0},
        {"worktree": "/tmp", "pid": -5},
        {"worktree": "/tmp", "pid": True},
        {"worktree": "/tmp", "pid": False},
        {"worktree": "/tmp", "pid": 12.5},
        {"pid": os.getpid()},
        {"worktree": "", "pid": os.getpid()},
        {"worktree": 42, "pid": os.getpid()},
    ],
)
def test_malformed_or_missing_evidence_reads_false(story):
    assert fence.recorded_agent_is_running(story) is False


@pytest.mark.parametrize("story", [None, "S1", ["pid"], 7])
def test_non_dict_story_reads_false_and_never_raises(story):
    assert fence.recorded_agent_is_running(story) is False


def test_own_pid_reads_false_even_inside_worktree():
    story = {"worktree": os.getcwd(), "pid": os.getpid()}
    assert fence.recorded_agent_is_running(story) is False


def test_missing_proc_reads_false(monkeypatch, tmp_path):
    monkeypatch.setattr(fence, "_has_proc", lambda: False)
    child = {"worktree": str(tmp_path), "pid": os.getppid()}
    assert fence.recorded_agent_is_running(child) is False


# --- recorded_agent_is_running: real child processes ---


@needs_proc
def test_live_agent_inside_worktree_reads_true(worktree, spawned):
    proc = _spawn_sleeper(worktree, spawned)
    assert fence.recorded_agent_is_running({"worktree": str(worktree), "pid": proc.pid}) is True


@needs_proc
def test_live_agent_outside_worktree_reads_false(tmp_path, worktree, spawned):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    proc = _spawn_sleeper(elsewhere, spawned)
    assert fence.recorded_agent_is_running({"worktree": str(worktree), "pid": proc.pid}) is False


@needs_proc
def test_sibling_with_shared_name_prefix_reads_false(tmp_path, worktree, spawned):
    sibling = tmp_path / "wt-sibling"
    sibling.mkdir()
    proc = _spawn_sleeper(sibling, spawned)
    assert fence.recorded_agent_is_running({"worktree": str(worktree), "pid": proc.pid}) is False


@needs_proc
def test_dead_pid_reads_false(worktree):
    proc = subprocess.Popen([sys.executable, "-c", "pass"], cwd=str(worktree))
    proc.wait()
    assert fence.recorded_agent_is_running({"worktree": str(worktree), "pid": proc.pid}) is False


@needs_proc
def test_zombie_inside_worktree_reads_false(worktree, spawned):
    proc = subprocess.Popen([sys.executable, "-c", "pass"], cwd=str(worktree))
    spawned.append(proc)
    deadline = time.monotonic() + 10
    while not process_tree._proc_entry(proc.pid).zombie:
        assert time.monotonic() < deadline, "child never became a zombie"
        time.sleep(0.01)
    assert fence.recorded_agent_is_running({"worktree": str(worktree), "pid": proc.pid}) is False


# --- _claim_for_dispatch: refuses before any lease is claimed ---


@pytest.fixture
def claim_env(monkeypatch):
    """Fake the advance module's manifest read and notifier; spy on the lease claim."""
    calls: dict[str, list] = {"notify": [], "claim": []}
    holder: dict[str, dict] = {}

    def fresh_manifest(plan_name):
        return {"plan": plan_name, "stories": {KEY: holder["story"]}}

    fake_advance = SimpleNamespace(
        _fresh_manifest=fresh_manifest,
        _notify_user=lambda plan, msg, **kw: calls["notify"].append({"message": msg, **kw}),
    )
    monkeypatch.setattr(arw, "_advance", lambda: fake_advance)
    monkeypatch.setattr(arw.access_hooks, "admit_dispatch", lambda story: True)

    def claim(story):
        calls["claim"].append(story)
        return True

    monkeypatch.setattr(arw, "claim_dispatch_lease", claim)
    return SimpleNamespace(calls=calls, holder=holder)


@needs_proc
def test_claim_refuses_when_recorded_agent_runs_inside(claim_env, worktree, spawned):
    proc = _spawn_sleeper(worktree, spawned)
    claim_env.holder["story"] = {
        "status": "todo",
        "worktree": str(worktree),
        "pid": proc.pid,
    }
    assert arw._claim_for_dispatch(PLAN, KEY) is None
    assert claim_env.calls["claim"] == []
    assert [n["event"] for n in claim_env.calls["notify"]] == ["dispatch_in_progress"]
    assert claim_env.calls["notify"][0]["dedup_key"] == f"dispatch_in_progress:{PLAN}:{KEY}"
    assert claim_env.calls["notify"][0]["story_key"] == KEY


@needs_proc
def test_claim_proceeds_when_recorded_agent_is_outside(tmp_path, claim_env, worktree, spawned):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    proc = _spawn_sleeper(elsewhere, spawned)
    claim_env.holder["story"] = {
        "status": "todo",
        "worktree": str(worktree),
        "pid": proc.pid,
    }
    assert arw._claim_for_dispatch(PLAN, KEY) is not None
    assert len(claim_env.calls["claim"]) == 1
    assert claim_env.calls["notify"] == []


# --- executor_fence: backstop for direct dispatch_story calls ---


@pytest.fixture
def no_plan_lock(monkeypatch):
    @contextmanager
    def acquired(plan_name):
        yield True

    monkeypatch.setattr(concurrency, "_plan_lock", acquired)


@needs_proc
def test_fence_refuses_when_recorded_agent_runs_inside(no_plan_lock, fake_store, worktree, spawned):
    proc = _spawn_sleeper(worktree, spawned)
    store = fake_store(_running_story(worktree, proc.pid))
    before = copy.deepcopy(store.manifest)
    result = fence.executor_fence(PLAN, KEY, store)
    assert result == {"ok": False, "error": "agent already running"}
    assert store.manifest == before
    assert store.saves == 0


@needs_proc
def test_fence_proceeds_when_recorded_agent_is_outside(tmp_path, no_plan_lock, fake_store, worktree, spawned):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    proc = _spawn_sleeper(elsewhere, spawned)
    store = fake_store(_running_story(worktree, proc.pid))
    assert fence.executor_fence(PLAN, KEY, store) is None


# --- unblock_story / retry_parked_story: refuse with the manifest untouched ---

RESTART_STATUSES = ["todo", "interrupted", "changes_requested", "tests_passed"]


@needs_proc
@pytest.mark.parametrize("status", RESTART_STATUSES)
def test_unblock_refuses_restart_status_while_agent_runs(
    status, notices, fake_store, worktree, spawned
):
    proc = _spawn_sleeper(worktree, spawned)
    store = fake_store(_running_story(worktree, proc.pid))
    before = json.dumps(store.manifest, sort_keys=True)
    with bind_principal(ALICE):
        result = lifecycle.unblock_story(PLAN, KEY, ["rework_attempts"], status=status)
    assert result == {"ok": False, "error": "agent_running"}
    assert json.dumps(store.manifest, sort_keys=True) == before
    assert store.saves == 0
    assert notices == []


@needs_proc
def test_retry_parked_story_refuses_while_agent_runs(notices, fake_store, worktree, spawned):
    proc = _spawn_sleeper(worktree, spawned)
    store = fake_store(_running_story(worktree, proc.pid))
    before = json.dumps(store.manifest, sort_keys=True)
    with bind_principal(ALICE):
        result = lifecycle.retry_parked_story(PLAN, KEY)
    assert result == {"ok": False, "error": "agent_running"}
    assert json.dumps(store.manifest, sort_keys=True) == before
    assert store.saves == 0


@needs_proc
def test_note_only_unblock_of_running_story_is_accepted(notices, fake_store, worktree, spawned):
    proc = _spawn_sleeper(worktree, spawned)
    store = fake_store(_running_story(worktree, proc.pid))
    with bind_principal(ALICE):
        result = lifecycle.unblock_story(PLAN, KEY, [], note="a fix note")
    assert result["ok"] is True
    assert "a fix note" in store.manifest["stories"][KEY]["agent_instructions"]
    assert store.saves == 1


@needs_proc
def test_unblock_with_status_proceeds_when_agent_is_outside(
    tmp_path, notices, fake_store, worktree, spawned
):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    proc = _spawn_sleeper(elsewhere, spawned)
    store = fake_store(_running_story(worktree, proc.pid))
    with bind_principal(ALICE):
        result = lifecycle.unblock_story(PLAN, KEY, ["rework_attempts"], status="interrupted")
    assert result["ok"] is True
    assert store.manifest["stories"][KEY]["status"] == "interrupted"
    assert "rework_attempts" not in store.manifest["stories"][KEY]


# --- unpark (CLI and automated clear_story_fields) ---


@needs_proc
def test_cli_refuses_while_agent_runs_with_one_line_and_exit_1(
    notices, fake_store, worktree, spawned, capsys
):
    proc = _spawn_sleeper(worktree, spawned)
    store = fake_store(_running_story(worktree, proc.pid))
    before = json.dumps(store.manifest, sort_keys=True)
    code = unpark_mod.main([PLAN, KEY, "--clear", "rework_attempts"])
    captured = capsys.readouterr()
    assert code == 1
    assert len(captured.err.strip().splitlines()) == 1
    assert "agent" in captured.err
    assert json.dumps(store.manifest, sort_keys=True) == before
    assert store.saves == 0
    assert notices == []


@needs_proc
def test_cli_proceeds_when_agent_is_outside(tmp_path, notices, fake_store, worktree, spawned):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    proc = _spawn_sleeper(elsewhere, spawned)
    store = fake_store(_running_story(worktree, proc.pid))
    assert unpark_mod.main([PLAN, KEY, "--clear", "rework_attempts"]) == 0
    assert store.saves == 1


@needs_proc
def test_clear_story_fields_with_status_raises_agent_running(
    notices, fake_store, worktree, spawned
):
    proc = _spawn_sleeper(worktree, spawned)
    store = fake_store(_running_story(worktree, proc.pid))
    with pytest.raises(unpark_mod.AgentRunningError):
        unpark_mod.clear_story_fields(PLAN, KEY, ["parked_reason"], status="tests_passed")
    assert store.saves == 0


@needs_proc
def test_clear_story_fields_without_status_still_clears_while_agent_runs(
    notices, fake_store, worktree, spawned
):
    proc = _spawn_sleeper(worktree, spawned)
    store = fake_store(_running_story(worktree, proc.pid))
    result = unpark_mod.clear_story_fields(PLAN, KEY, ["rework_attempts"])
    assert result["cleared"] == ["rework_attempts"]
    assert store.saves == 1
