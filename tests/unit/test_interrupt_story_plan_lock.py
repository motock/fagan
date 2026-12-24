"""``interrupt_story`` holds the per-plan lock on every store.

The scheduler tick, the completion callback, the status check and the merge
approval all hold ``concurrency._plan_lock`` while they read, act and save. A
store's own transaction is that same lock only on the file store, so an
interrupt that took only the transaction could commit in the middle of one of
those writers. The command therefore takes the plan lock first, and the store
transaction gets only what is left of the one wait budget.

The public path is ``pipeline.server._service.interrupt_story``. The stop itself
signals a process, an external boundary, so most tests replace
``_terminate_and_checkpoint``; the file-store test runs the real one against a
disposable child process, never the test's own pid.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

from pipeline import concurrency, host_state, service, service_story_ops
from pipeline import server as p  # imported first: pre-existing import cycle
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_plugin import PluginStore

PLAN = "lock-plan"
OTHER_PLAN = "other-plan"
STORY = "S1"
PID = 424242
THREAD_BOUND_SECONDS = 10
WAIT_BUDGET_SECONDS = 0.3
RETURN_BOUND_SECONDS = 2


@pytest.fixture(autouse=True)
def _no_lock_wait(monkeypatch):
    monkeypatch.setenv("PIPELINE_COMMAND_LOCK_WAIT_SECONDS", "0")


@pytest.fixture
def host_root(tmp_path, monkeypatch):
    root = tmp_path / "host"
    monkeypatch.setattr(host_state, "_ROOT", root)
    return root


class _Stop:
    """Stands in for ``_terminate_and_checkpoint``; records each call."""

    def __init__(self, sha="sha", raises=None, on_call=None):
        self.sha = sha
        self.raises = raises
        self.on_call = on_call
        self.calls = []

    def __call__(self, manifest, plan_name, story_key, story, **kwargs):
        self.calls.append({"plan": plan_name, "story": story_key, **kwargs})
        if self.on_call is not None:
            self.on_call()
        if self.raises is not None:
            raise self.raises
        return self.sha


def _story(**overrides):
    story = {"status": "in_progress", "pid": PID, "worktree": "/nonexistent/wt"}
    story.update(overrides)
    return story


def _plugin_store(story=None):
    store = PluginStore(InMemoryRecordStore())
    store.save_manifest(
        PLAN,
        {"name": PLAN, "role_config": {}, "stories": {STORY: story or _story()}},
    )
    return store


def _use(monkeypatch, store, stop):
    """Point both modules that may read the names at the fake store and stop."""
    for module in (service, service_story_ops):
        monkeypatch.setattr(module, "_store", store, raising=False)
        monkeypatch.setattr(module, "_terminate_and_checkpoint", stop, raising=False)


def _hold_plan_lock(plan_name):
    """Hold ``_plan_lock(plan_name)`` in a second thread until released.

    Returns (release, thread). The thread signals ``held`` once it owns the lock.
    """
    held = threading.Event()
    release = threading.Event()

    def holder():
        with concurrency._plan_lock(plan_name) as acquired:
            assert acquired
            held.set()
            release.wait(THREAD_BOUND_SECONDS)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(THREAD_BOUND_SECONDS), "holder never took the plan lock"
    return release, thread


def _try_plan_lock_from_thread(plan_name):
    """Result of ``_plan_lock(plan_name)`` taken on another thread, no wait."""
    result = {}

    def attempt():
        with concurrency._plan_lock(plan_name) as acquired:
            result["acquired"] = acquired

    thread = threading.Thread(target=attempt, daemon=True)
    thread.start()
    thread.join(THREAD_BOUND_SECONDS)
    assert not thread.is_alive(), "lock attempt never returned"
    return result["acquired"]


LOCKED_KEYS = {"ok", "skipped", "retry_after_seconds", "reason"}


def test_should_return_locked_reply_without_stopping_when_plan_lock_held(
    host_root, monkeypatch
):
    stop = _Stop()
    _use(monkeypatch, _plugin_store(), stop)
    release, thread = _hold_plan_lock(PLAN)
    try:
        reply = p._service.interrupt_story(PLAN, STORY)
    finally:
        release.set()
        thread.join(THREAD_BOUND_SECONDS)

    assert reply["skipped"] == "locked"
    assert "retry_after_seconds" in reply
    assert stop.calls == []


def test_should_stop_and_checkpoint_when_plan_lock_free(host_root, monkeypatch):
    stop = _Stop(sha="sha")
    _use(monkeypatch, _plugin_store(), stop)

    reply = p._service.interrupt_story(PLAN, STORY)

    assert reply == {"ok": True, "status": "interrupted", "commit": "sha"}
    assert [call["pid"] for call in stop.calls] == [PID]


def test_should_hold_plan_lock_while_stop_runs(host_root, monkeypatch):
    seen = {}

    def during_stop():
        seen["same_plan"] = _try_plan_lock_from_thread(PLAN)
        seen["other_plan"] = _try_plan_lock_from_thread(OTHER_PLAN)

    stop = _Stop(on_call=during_stop)
    _use(monkeypatch, _plugin_store(), stop)

    p._service.interrupt_story(PLAN, STORY)

    assert seen == {"same_plan": False, "other_plan": True}


def test_should_release_plan_lock_when_stop_raises(host_root, monkeypatch):
    stop = _Stop(raises=RuntimeError("boom"))
    _use(monkeypatch, _plugin_store(), stop)

    with pytest.raises(RuntimeError):
        p._service.interrupt_story(PLAN, STORY)

    assert _try_plan_lock_from_thread(PLAN) is True


def test_should_return_locked_reply_when_store_transaction_refused(
    host_root, monkeypatch
):
    store = _plugin_store()
    stop = _Stop()

    @contextmanager
    def refused(plan_name, wait_seconds=0.0):
        yield False

    monkeypatch.setattr(store, "transaction", refused)
    _use(monkeypatch, store, stop)

    reply = p._service.interrupt_story(PLAN, STORY)

    assert reply["skipped"] == "locked"
    assert stop.calls == []


def test_should_reply_no_such_story_without_stopping(host_root, monkeypatch):
    stop = _Stop()
    _use(monkeypatch, _plugin_store(), stop)

    reply = p._service.interrupt_story(PLAN, "missing")

    assert reply == {"ok": False, "error": "No such story missing"}
    assert stop.calls == []


def test_should_reply_not_dispatched_when_story_has_no_pid(host_root, monkeypatch):
    story = _story()
    del story["pid"]
    stop = _Stop()
    _use(monkeypatch, _plugin_store(story), stop)

    reply = p._service.interrupt_story(PLAN, STORY)

    assert reply == {"ok": False, "error": "Story not dispatched"}
    assert stop.calls == []


def test_should_reject_invalid_plan_name_before_creating_lock_file(
    host_root, monkeypatch
):
    stop = _Stop()
    _use(monkeypatch, _plugin_store(), stop)

    with pytest.raises(ValueError):
        p._service.interrupt_story("../escape", STORY)

    assert not host_root.exists() or not any(host_root.rglob("*"))
    assert stop.calls == []


def test_should_return_locked_reply_on_file_store_when_plan_lock_held(
    plan_dir, host_root, monkeypatch
):
    stop = _Stop()
    for module in (service, service_story_ops):
        monkeypatch.setattr(module, "_terminate_and_checkpoint", stop, raising=False)
    release, thread = _hold_plan_lock(PLAN)
    try:
        reply = p._service.interrupt_story(PLAN, STORY)
    finally:
        release.set()
        thread.join(THREAD_BOUND_SECONDS)

    assert reply["skipped"] == "locked"
    assert stop.calls == []


def test_should_stop_when_calling_thread_already_holds_plan_lock(
    host_root, monkeypatch
):
    stop = _Stop()
    _use(monkeypatch, _plugin_store(), stop)

    with concurrency._plan_lock(PLAN) as acquired:
        assert acquired
        reply = p._service.interrupt_story(PLAN, STORY)

    assert reply["ok"] is True
    assert len(stop.calls) == 1


def test_should_bound_lock_and_transaction_by_one_wait_budget(
    host_root, monkeypatch
):
    monkeypatch.setenv("PIPELINE_COMMAND_LOCK_WAIT_SECONDS", str(WAIT_BUDGET_SECONDS))
    stop = _Stop()
    _use(monkeypatch, _plugin_store(), stop)
    release, thread = _hold_plan_lock(PLAN)
    started = time.monotonic()
    try:
        reply = p._service.interrupt_story(PLAN, STORY)
    finally:
        release.set()
        thread.join(THREAD_BOUND_SECONDS)
    elapsed = time.monotonic() - started

    assert set(reply) == LOCKED_KEYS
    assert reply["skipped"] == "locked"
    assert reply["retry_after_seconds"] == WAIT_BUDGET_SECONDS
    assert elapsed < RETURN_BOUND_SECONDS
    assert stop.calls == []


def test_should_stop_real_agent_and_save_interrupted_on_file_store(
    plan_dir, host_root, tmp_path
):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    subprocess.run(["git", "init", "-q", str(worktree)], check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "commit", "-q", "--allow-empty", "-m", "base"],
        cwd=worktree, check=True,
    )
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        manifest = {
            "name": PLAN,
            "role_config": {},
            "stories": {
                STORY: {
                    "status": "in_progress",
                    "pid": child.pid,
                    "dispatched_at": datetime.now(UTC).isoformat(),
                    "worktree": str(worktree),
                }
            },
        }
        (plan_dir / f"{PLAN}.manifest.json").write_text(json.dumps(manifest))

        reply = p._service.interrupt_story(PLAN, STORY)

        assert reply["ok"] is True
        stored = json.loads((plan_dir / f"{PLAN}.manifest.json").read_text())
        assert stored["stories"][STORY]["status"] == "interrupted"
        assert child.wait(THREAD_BOUND_SECONDS) is not None
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(THREAD_BOUND_SECONDS)
