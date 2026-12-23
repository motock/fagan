"""A story's agent pid is judged by the instance that recorded it.

Every probe of ``story["pid"]`` goes through ``process_liveness.owner_state``
with the ``pid_instance`` recorded beside the pid. These tests pin each
replaced site against the same three inputs:

- a record from this instance: live, dead and zombie pids;
- a record with no instance (written before the change): probed locally, as today;
- a record from another instance, on a host-local lease store (judged gone)
  and on a shared one (judged running, never reaped, never signalled).

The kernel is faked at the process boundary: ``os.kill`` and the process
table entry. ``pid_is_running`` itself is left real, so zombie handling is the
production rule. The lease store is faked for the shared/local answer.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

# Must precede every other ``pipeline`` import: a pre-existing import cycle
# requires ``pipeline.server`` to be imported first.
import pipeline.server
from pipeline import checkpoint as pcheckpoint
from pipeline import concurrency as pcon
from pipeline import (
    dispatch_fence,
    leases,
    process_liveness,
    process_tree,
    story_status_liveness,
    wedge_io,
)
from pipeline import instance as instance_identity
from pipeline.dispatch_hold import running_agents

THIS = "ilc03-this-instance"
OTHER = "ilc03-other-instance"
LIVE, ZOMBIE, DEAD = "live", "zombie", "dead"


@pytest.fixture
def this_instance(monkeypatch):
    monkeypatch.setenv(instance_identity.ENV_VAR, THIS)
    instance_identity.reset_for_tests()
    yield THIS
    instance_identity.reset_for_tests()


class _Kernel:
    """Fake process table: a pid is live, a zombie, or dead (no entry)."""

    def __init__(self, monkeypatch, states):
        self.states = dict(states)
        self.signals: list[tuple[int, int]] = []
        monkeypatch.setattr(process_liveness.os, "kill", self._kill)
        monkeypatch.setattr(process_liveness, "_table_entry", self._entry)

    def _kill(self, pid, sig):
        if self.states.get(pid, DEAD) == DEAD:
            raise ProcessLookupError(3, "No such process")
        self.signals.append((pid, sig))

    def _entry(self, pid):
        state = self.states.get(pid, DEAD)
        if state == DEAD:
            return None
        return process_tree._Entry(pid, 1, 0, "0", state == ZOMBIE)


@pytest.fixture
def kernel(monkeypatch):
    def _make(states):
        return _Kernel(monkeypatch, states)

    return _make


class _SharedAnswer:
    """The real lease store, with only its ``shared`` answer replaced."""

    def __init__(self, store, shared: bool):
        self._store = store
        self.shared = shared

    def __getattr__(self, name):
        return getattr(self._store, name)


def _lease_store(monkeypatch, *, shared: bool) -> None:
    proxy = _SharedAnswer(leases.lease_store(), shared)
    monkeypatch.setattr(leases, "lease_store", lambda: proxy)


# --- story_status_liveness.check_process_liveness -----------------------------


def _story(pid, instance=None, **extra):
    story = {"status": "in_progress", "pid": pid}
    if instance is not None:
        story["pid_instance"] = instance
    story.update(extra)
    return story


def _check(story, pid):
    return story_status_liveness.check_process_liveness("plan", "STORY", story, {}, pid)


def test_status_check_reports_a_live_pid_of_this_instance_as_running(this_instance, kernel):
    kernel({4001: LIVE})
    assert _check(_story(4001, THIS), 4001) == {"status": "running", "pid": 4001}


def test_status_check_returns_none_for_a_dead_pid_of_this_instance(this_instance, kernel):
    kernel({})
    assert _check(_story(4002, THIS), 4002) is None


def test_status_check_returns_none_for_a_zombie_of_this_instance(this_instance, kernel):
    kernel({4003: ZOMBIE})
    assert _check(_story(4003, THIS), 4003) is None


def test_status_check_probes_a_record_with_no_instance_locally(kernel):
    kernel({4004: LIVE})
    assert _check(_story(4004), 4004) == {"status": "running", "pid": 4004}


def test_status_check_judges_another_instances_pid_gone_on_a_local_store(
    this_instance, kernel, monkeypatch
):
    kernel({os.getpid(): LIVE})
    _lease_store(monkeypatch, shared=False)
    assert _check(_story(os.getpid(), OTHER), os.getpid()) is None


def test_status_check_counts_another_instances_pid_as_running_on_a_shared_store(
    this_instance, kernel, monkeypatch
):
    kernel({4005: DEAD})
    _lease_store(monkeypatch, shared=True)
    assert _check(_story(4005, OTHER), 4005) == {"status": "running", "pid": 4005}


# --- concurrency._count_in_progress_agents / _reap_zombie_in_progress_stories ---


@pytest.fixture
def store(plan_dir):
    # The server's default store is the file store, which reads the shared
    # plan_dir binding; concurrency reaches the same store through _store.
    return pipeline.server._store


def _write(store, stories):
    store.records().put_manifest("default", "plan", {"stories": stories})


def _counted(store, stories):
    _write(store, stories)
    return pcon._count_in_progress_agents()


def test_slot_count_counts_a_live_pid_of_this_instance(this_instance, kernel, store):
    kernel({5001: LIVE})
    assert _counted(store, {"a": _story(5001, THIS)}) == 1


def test_slot_count_skips_a_dead_pid_of_this_instance(this_instance, kernel, store):
    kernel({})
    assert _counted(store, {"a": _story(5002, THIS)}) == 0


def test_slot_count_skips_a_zombie_of_this_instance(this_instance, kernel, store):
    kernel({5003: ZOMBIE})
    assert _counted(store, {"a": _story(5003, THIS)}) == 0


def test_slot_count_probes_a_record_with_no_instance_locally(kernel, store):
    kernel({5004: LIVE})
    assert _counted(store, {"a": _story(5004)}) == 1


def test_slot_count_skips_another_instances_pid_on_a_local_store(
    this_instance, kernel, store, monkeypatch
):
    kernel({os.getpid(): LIVE})
    _lease_store(monkeypatch, shared=False)
    assert _counted(store, {"a": _story(os.getpid(), OTHER)}) == 0


def test_slot_count_counts_another_instances_pid_on_a_shared_store(
    this_instance, kernel, store, monkeypatch
):
    kernel({})
    _lease_store(monkeypatch, shared=True)
    assert _counted(store, {"a": _story(5005, OTHER)}) == 1


def _reap(store, stories):
    _write(store, stories)
    pcon._reap_zombie_in_progress_stories()
    return store.records().get_manifests("default")["plan"]["stories"]["a"]


def test_reaper_resets_a_dead_pid_of_this_instance(this_instance, kernel, store):
    kernel({})
    story = _reap(store, {"a": _story(5101, THIS)})
    assert story["status"] == "todo" and "pid" not in story


def test_reaper_resets_a_zombie_of_this_instance(this_instance, kernel, store):
    kernel({5102: ZOMBIE})
    story = _reap(store, {"a": _story(5102, THIS)})
    assert story["status"] == "todo"


def test_reaper_keeps_a_live_pid_of_this_instance(this_instance, kernel, store):
    kernel({5103: LIVE})
    story = _reap(store, {"a": _story(5103, THIS)})
    assert story["status"] == "in_progress" and story["pid"] == 5103


def test_reaper_keeps_another_instances_pid_on_a_shared_store(
    this_instance, kernel, store, monkeypatch
):
    kernel({})
    _lease_store(monkeypatch, shared=True)
    story = _reap(store, {"a": _story(5104, OTHER)})
    assert story["status"] == "in_progress" and story["pid"] == 5104


def test_reaper_resets_another_instances_pid_on_a_local_store(
    this_instance, kernel, store, monkeypatch
):
    kernel({os.getpid(): LIVE})
    _lease_store(monkeypatch, shared=False)
    story = _reap(store, {"a": _story(os.getpid(), OTHER)})
    assert story["status"] == "todo" and "pid" not in story


# --- dispatch_hold.running_agents ---------------------------------------------


class _Records:
    def __init__(self, manifests):
        self._manifests = manifests

    def get_manifests(self, namespace):
        return self._manifests.get(namespace, {})

    def list_namespaces(self):
        return sorted(self._manifests)


class _Store:
    def __init__(self, records):
        self._records = records

    def records(self):
        return self._records


def _running(stories):
    records = _Records({"default": {"plan": {"stories": stories}}})
    return [s["story"] for s in running_agents(_Store(records))["stories"]]


def test_running_agents_lists_a_live_pid_of_this_instance(this_instance, kernel):
    kernel({6001: LIVE})
    assert _running({"a": _story(6001, THIS)}) == ["a"]


def test_running_agents_omits_a_dead_pid_of_this_instance(this_instance, kernel):
    kernel({})
    assert _running({"a": _story(6002, THIS)}) == []


def test_running_agents_omits_a_zombie_of_this_instance(this_instance, kernel):
    kernel({6003: ZOMBIE})
    assert _running({"a": _story(6003, THIS)}) == []


def test_running_agents_probes_a_record_with_no_instance_locally(kernel):
    kernel({6004: LIVE})
    assert _running({"a": _story(6004)}) == ["a"]


def test_running_agents_omits_another_instances_pid_on_a_local_store(
    this_instance, kernel, monkeypatch
):
    kernel({os.getpid(): LIVE})
    _lease_store(monkeypatch, shared=False)
    assert _running({"a": _story(os.getpid(), OTHER)}) == []


def test_running_agents_lists_another_instances_pid_on_a_shared_store(
    this_instance, kernel, monkeypatch
):
    kernel({})
    _lease_store(monkeypatch, shared=True)
    assert _running({"a": _story(6005, OTHER)}) == ["a"]


# --- wedge_io story probe (instance decided in the caller) ---------------------


def test_wedge_probe_reports_a_live_pid_of_this_instance_alive(this_instance, kernel):
    kernel({7001: LIVE})
    assert wedge_io._story_pid_alive(7001, THIS) is True


def test_wedge_probe_reports_a_dead_pid_of_this_instance_dead(this_instance, kernel):
    kernel({})
    assert wedge_io._story_pid_alive(7002, THIS) is False


def test_wedge_probe_reports_a_zombie_of_this_instance_dead(this_instance, kernel):
    kernel({7003: ZOMBIE})
    assert wedge_io._story_pid_alive(7003, THIS) is False


def test_wedge_probe_probes_a_record_with_no_instance_locally(kernel):
    kernel({7004: LIVE})
    assert wedge_io._story_pid_alive(7004, None) is True


def test_wedge_probe_local_helper_takes_only_the_pid(kernel):
    kernel({7006: LIVE})
    assert wedge_io._pid_is_alive(7006) is True


def test_wedge_probe_reports_another_instances_pid_on_a_local_store_dead(
    this_instance, kernel, monkeypatch
):
    kernel({os.getpid(): LIVE})
    _lease_store(monkeypatch, shared=False)
    assert wedge_io._story_pid_alive(os.getpid(), OTHER) is False


def test_wedge_probe_reports_another_instances_pid_on_a_shared_store_alive(
    this_instance, kernel, monkeypatch
):
    kernel({})
    _lease_store(monkeypatch, shared=True)
    # ELSEWHERE is not False, so the dead_pid wedge reason never fires for it.
    assert wedge_io._story_pid_alive(7005, OTHER) is True


# --- dispatch_fence.recorded_agent_is_running ---------------------------------


def test_fence_treats_another_instances_pid_as_running_on_a_shared_store(
    this_instance, monkeypatch
):
    _lease_store(monkeypatch, shared=True)
    monkeypatch.setattr(dispatch_fence, "_has_proc", lambda: False)
    story = {"pid": 8001, "pid_instance": OTHER, "worktree": "/nonexistent"}
    assert dispatch_fence.recorded_agent_is_running(story) is True


def test_fence_treats_another_instances_pid_as_not_running_on_a_local_store(
    this_instance, kernel, monkeypatch
):
    kernel({8002: LIVE})
    _lease_store(monkeypatch, shared=False)
    story = {"pid": 8002, "pid_instance": OTHER, "worktree": "/nonexistent"}
    assert dispatch_fence.recorded_agent_is_running(story) is False


def test_fence_does_not_count_our_own_pid_number_recorded_by_another_instance(
    this_instance, monkeypatch
):
    _lease_store(monkeypatch, shared=True)
    story = {"pid": os.getpid(), "pid_instance": OTHER, "worktree": "/nonexistent"}
    assert dispatch_fence.recorded_agent_is_running(story) is True


def test_fence_keeps_our_own_pid_number_recorded_by_this_instance_not_running(this_instance):
    story = {"pid": os.getpid(), "pid_instance": THIS, "worktree": "/nonexistent"}
    assert dispatch_fence.recorded_agent_is_running(story) is False


def test_fence_keeps_our_own_pid_number_with_no_instance_not_running():
    story = {"pid": os.getpid(), "worktree": "/nonexistent"}
    assert dispatch_fence.recorded_agent_is_running(story) is False


@contextmanager
def _lock_acquired(plan_name, wait_seconds=0.0):
    yield True


def test_fence_lease_owner_pid_of_ours_recorded_by_another_instance_is_owned_elsewhere(
    this_instance, monkeypatch
):
    monkeypatch.setattr(pcon, "_plan_lock", _lock_acquired)
    _lease_store(monkeypatch, shared=True)
    story = {
        "status": "todo",
        "dispatch_lease_owner_pid": os.getpid(),
        "dispatch_lease_owner_instance": OTHER,
    }
    monkeypatch.setattr(dispatch_fence, "_read_story", lambda *_: story)
    monkeypatch.setattr(dispatch_fence, "recorded_agent_is_running", lambda _s: False)
    monkeypatch.setattr(dispatch_fence, "lease_is_live", lambda _s: True)
    assert dispatch_fence.executor_fence("plan", "STORY", None) == {
        "ok": False,
        "error": "dispatch lease lost",
    }


def test_fence_lease_owner_pid_of_ours_recorded_by_this_instance_proceeds(
    this_instance, monkeypatch
):
    monkeypatch.setattr(pcon, "_plan_lock", _lock_acquired)
    story = {
        "status": "todo",
        "dispatch_lease_owner_pid": os.getpid(),
        "dispatch_lease_owner_instance": THIS,
    }
    monkeypatch.setattr(dispatch_fence, "_read_story", lambda *_: story)
    monkeypatch.setattr(dispatch_fence, "recorded_agent_is_running", lambda _s: False)
    monkeypatch.setattr(dispatch_fence, "lease_is_live", lambda _s: True)
    assert dispatch_fence.executor_fence("plan", "STORY", None) is None


# --- checkpoint._terminate_and_checkpoint -------------------------------------


@pytest.fixture
def terminator(monkeypatch):
    """Stub every side effect of termination; record the signals and snapshots."""
    calls = SimpleNamespace(snapshots=[], commits=[], manifests=[])
    monkeypatch.setattr(
        process_tree, "snapshot", lambda *a, **k: calls.snapshots.append(a) or []
    )
    monkeypatch.setattr(process_tree, "stop", lambda processes, **_k: (0, 0))
    monkeypatch.setattr(pcheckpoint, "_commit_wip", lambda *a, **k: calls.commits.append(a) or "sha1")
    monkeypatch.setattr(pcheckpoint, "_append_journal", lambda *a, **k: None)
    monkeypatch.setattr(pcheckpoint.checkpoint_drop, "ingest", lambda *a, **k: None)
    monkeypatch.setattr(pcheckpoint.usage_drop, "ingest", lambda *a, **k: None)
    monkeypatch.setattr(pcheckpoint.bound_records, "put_manifest", lambda *a, **k: calls.manifests.append(a))
    return calls


def _terminate(story, pid):
    return pcheckpoint._terminate_and_checkpoint(
        {"stories": {"STORY": story}}, "plan", "STORY", story,
        pid=pid, step="interrupted", summary="stop",
    )


def test_terminate_signals_a_live_pid_of_this_instance(this_instance, kernel, terminator):
    fake = kernel({9001: LIVE})
    story = _story(9001, THIS, worktree="/wt", dispatched_at=None)
    _terminate(story, 9001)
    assert (9001, pcheckpoint.signal.SIGTERM) in fake.signals


def test_terminate_refuses_another_instances_pid_on_a_shared_store(
    this_instance, kernel, terminator, monkeypatch
):
    fake = kernel({9002: LIVE})
    _lease_store(monkeypatch, shared=True)
    story = _story(9002, OTHER, worktree="/wt", status="in_progress")
    result = _terminate(story, 9002)
    assert result == pcheckpoint.OWNED_BY_ANOTHER_INSTANCE
    assert fake.signals == []
    assert terminator.snapshots == [] and terminator.commits == []
    assert terminator.manifests == []
    assert story["status"] == "in_progress"


def test_terminate_proceeds_for_another_instances_pid_gone_on_a_local_store(
    this_instance, kernel, terminator, monkeypatch
):
    fake = kernel({})
    _lease_store(monkeypatch, shared=False)
    story = _story(9003, OTHER, worktree="/wt", status="in_progress")
    assert _terminate(story, 9003) == "sha1"
    assert fake.signals == [] and terminator.snapshots == []
    assert story["status"] == "interrupted"


def _manifest_and_journal_bytes(plan_dir):
    # The transaction's lock token is rewritten on every acquire; the record
    # a refused interrupt must leave alone is the manifest and the journal.
    paths = [*plan_dir.rglob("*.manifest.json"), *plan_dir.rglob("*.journal.json")]
    return {path: path.read_bytes() for path in sorted(paths)}


def test_interrupt_refused_for_another_instances_pid_leaves_manifest_and_journal_unchanged(
    this_instance, kernel, plan_dir, monkeypatch
):
    fake = kernel({9005: LIVE})
    _lease_store(monkeypatch, shared=True)
    pipeline.server._store.save_manifest(
        "plan", {"stories": {"STORY": _story(9005, OTHER, worktree="/wt", dispatched_at=None)}}
    )
    before = _manifest_and_journal_bytes(plan_dir)
    assert before, "the seeded manifest must exist on disk for the comparison to mean anything"

    result = pipeline.server.interrupt_story("plan", "STORY")

    assert result["ok"] is False
    assert result["reason"] == pcheckpoint.OWNED_BY_ANOTHER_INSTANCE
    assert fake.signals == []
    assert _manifest_and_journal_bytes(plan_dir) == before


# --- story_status_liveness._watchdog_kill -------------------------------------


def test_watchdog_does_not_kill_an_agent_running_on_another_instance(
    this_instance, kernel, terminator, monkeypatch
):
    kernel({})
    _lease_store(monkeypatch, shared=True)
    story = _story(9101, OTHER, worktree="/wt", watchdog_streak=0)
    manifest = {"stories": {"STORY": story}}
    result = story_status_liveness._watchdog_kill(
        "plan", "STORY", story, manifest, 9101, "summary", None
    )
    assert result == {"status": "running", "pid": 9101}
    assert story["watchdog_streak"] == 0
    assert terminator.snapshots == []
