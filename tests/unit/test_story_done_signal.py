"""sigsrc-04: publish ``story_done`` after each queue-mode advance.

``pipeline.story_done_signal`` diffs a plan's manifest after an advance and
publishes one ``story_done`` per story that just became ``done``; the bus then
wakes every plan whose ``blocked_by`` names that story. The pool side is
``AdvanceWorkerPool(on_advanced=...)``: the hook runs once per successful
advance, never on a timeout or an unparsable result, and a raising hook does
not end the worker slot.

Manifests, the bus and the blocked_by lookup are faked at their boundaries; the
pool tests run a real tiny worker child over the production wire protocol.
"""

# ruff: noqa: I001  -- pipeline.server must be imported before any other
# pipeline module (pre-existing import cycle; see test_advance_workers).
from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

import pytest

import pipeline.server
import pipeline.actor  # noqa: F401  -- imported for the cycle guard idiom

from pipeline import actor, event_wiring, manifest_source, story_done_signal
from pipeline import advance_queue, advance_workers, advance_runtime, scan_cadence
from pipeline import bound_records

SIGNAL_LOGGER = story_done_signal.__name__


class RecordingBus:
    """Minimal EventBus stand-in: records publishes and subscriptions."""

    def __init__(self) -> None:
        self.published: list[dict] = []
        self.subscriptions: list[tuple[str, object]] = []

    def publish(self, event: dict) -> None:
        self.published.append(event)

    def subscribe(self, event_type: str, handler) -> None:
        self.subscriptions.append((event_type, handler))


class RaisingBus(RecordingBus):
    """A bus whose publish always fails, to exercise the never-raises contract."""

    def publish(self, event: dict) -> None:
        raise RuntimeError("bus unavailable: secret-token-123")


def _manifest(**statuses: str) -> dict:
    """Return a manifest whose stories carry the given ``{key: status}``."""
    return {"stories": {key: {"status": status} for key, status in statuses.items()}}


@pytest.fixture(autouse=True)
def _fresh_status_map(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first-sight map is module state: every test starts empty."""
    monkeypatch.setattr(story_done_signal, "_LAST_STATUS", {})


@pytest.fixture()
def manifests(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], dict]:
    """Manifests keyed by ``(namespace, plan)``, served for the bound namespace only."""
    store: dict[tuple[str, str], dict] = {}

    def fake_read(plan_name, *, fallback_on_error, plans_root=None):
        return store.get((actor.current_namespace(), plan_name))

    monkeypatch.setattr(manifest_source, "read_plan_manifest", fake_read)
    return store


# ---------------------------------------------------------------------------
# on_plan_advanced: what becomes a story_done event
# ---------------------------------------------------------------------------


def test_first_sight_of_a_plan_publishes_nothing(manifests) -> None:
    manifests[("default", "alpha")] = _manifest(S1="done")
    bus = RecordingBus()

    events = story_done_signal.on_plan_advanced(bus, "alpha")

    assert events == []
    assert bus.published == []


def test_in_progress_to_done_publishes_one_story_done(manifests) -> None:
    bus = RecordingBus()
    manifests[("default", "alpha")] = _manifest(S1="in_progress")
    story_done_signal.on_plan_advanced(bus, "alpha")
    manifests[("default", "alpha")] = _manifest(S1="done")

    story_done_signal.on_plan_advanced(bus, "alpha")

    assert [event["type"] for event in bus.published] == ["story_done"]
    event = bus.published[0]
    assert event["plan"] == "alpha"
    assert event["story_key"] == "S1"
    assert event["payload"] == {"source": "advance"}


def test_published_event_id_is_a_64_character_digest(manifests) -> None:
    bus = RecordingBus()
    manifests[("default", "alpha")] = _manifest(S1="in_progress")
    story_done_signal.on_plan_advanced(bus, "alpha")
    manifests[("default", "alpha")] = _manifest(S1="done")

    story_done_signal.on_plan_advanced(bus, "alpha")

    assert len(bus.published[0]["event_id"]) == 64


def test_a_story_already_done_publishes_nothing_on_the_next_advance(manifests) -> None:
    bus = RecordingBus()
    manifests[("default", "alpha")] = _manifest(S1="in_progress")
    story_done_signal.on_plan_advanced(bus, "alpha")
    manifests[("default", "alpha")] = _manifest(S1="done")
    story_done_signal.on_plan_advanced(bus, "alpha")

    events = story_done_signal.on_plan_advanced(bus, "alpha")

    assert events == []
    assert len(bus.published) == 1


def test_two_stories_finishing_in_one_advance_publish_two_events(manifests) -> None:
    bus = RecordingBus()
    manifests[("default", "alpha")] = _manifest(S1="in_progress", S2="in_progress")
    story_done_signal.on_plan_advanced(bus, "alpha")
    manifests[("default", "alpha")] = _manifest(S1="done", S2="done")

    story_done_signal.on_plan_advanced(bus, "alpha")

    assert sorted(event["story_key"] for event in bus.published) == ["S1", "S2"]


def test_an_unreadable_manifest_returns_an_empty_list(monkeypatch) -> None:
    monkeypatch.setattr(
        manifest_source,
        "read_plan_manifest",
        lambda plan_name, *, fallback_on_error, plans_root=None: None,
    )
    bus = RecordingBus()

    assert story_done_signal.on_plan_advanced(bus, "alpha") == []
    assert bus.published == []


def test_a_raising_manifest_read_is_logged_by_class_and_returns_empty(
    monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken_read(plan_name, *, fallback_on_error, plans_root=None):
        raise OSError("/private/path/alpha.manifest.json")

    monkeypatch.setattr(manifest_source, "read_plan_manifest", broken_read)

    with caplog.at_level(logging.WARNING, logger=SIGNAL_LOGGER):
        events = story_done_signal.on_plan_advanced(RecordingBus(), "alpha")

    assert events == []
    (record,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert record.error == "OSError"
    assert record.plan == "alpha"
    assert "/private/path" not in record.getMessage()


def test_a_raising_publish_is_logged_and_returns_empty(
    manifests, caplog: pytest.LogCaptureFixture
) -> None:
    bus = RaisingBus()
    manifests[("default", "alpha")] = _manifest(S1="in_progress")
    story_done_signal.on_plan_advanced(RecordingBus(), "alpha")
    manifests[("default", "alpha")] = _manifest(S1="done")

    with caplog.at_level(logging.WARNING, logger=SIGNAL_LOGGER):
        events = story_done_signal.on_plan_advanced(bus, "alpha")

    assert events == []
    (record,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert record.error == "RuntimeError"
    assert "secret-token-123" not in record.getMessage()


def test_namespaced_plan_stamps_the_namespace_on_the_event(manifests) -> None:
    bus = RecordingBus()
    manifests[("tenant-a", "alpha")] = _manifest(S1="in_progress")
    story_done_signal.on_plan_advanced(bus, "alpha", "tenant-a")
    manifests[("tenant-a", "alpha")] = _manifest(S1="done")

    story_done_signal.on_plan_advanced(bus, "alpha", "tenant-a")

    assert bus.published[0]["namespace"] == "tenant-a"


def test_namespaced_plan_keeps_its_own_status_map_apart_from_default(manifests) -> None:
    """The default namespace's sighting of ``alpha`` must not count as the namespaced one's."""
    bus = RecordingBus()
    manifests[("default", "alpha")] = _manifest(S1="in_progress")
    story_done_signal.on_plan_advanced(bus, "alpha")
    manifests[("tenant-a", "alpha")] = _manifest(S1="done")

    events = story_done_signal.on_plan_advanced(bus, "alpha", "tenant-a")

    assert events == []


# ---------------------------------------------------------------------------
# wake_blocked_by: the story_done subscriber
# ---------------------------------------------------------------------------


@pytest.fixture()
def blocked_by_env(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Stub the manifest read and the bus; return the store dict and the bus."""
    state = {"manifests": {}, "bus": RecordingBus()}

    def fake_get_manifests(store):
        return state["manifests"]

    monkeypatch.setattr(bound_records, "get_manifests", fake_get_manifests)
    monkeypatch.setattr(event_wiring, "get_bus", lambda: state["bus"])
    return state


def _story_done(plan: str, story_key: str, namespace: str | None = None) -> dict:
    event = {"type": "story_done", "plan": plan, "story_key": story_key}
    if namespace is not None:
        event["namespace"] = namespace
    return event


def test_wake_blocked_by_publishes_one_reconcile_per_dependent_plan(blocked_by_env) -> None:
    blocked_by_env["manifests"] = {
        "beta": {
            "stories": {
                "B1": {"status": "in_progress", "blocked_by": ["alpha:S1"]},
                "B2": {"status": "in_progress", "blocked_by": ["alpha:S1"]},
            }
        }
    }

    story_done_signal.wake_blocked_by(_story_done("alpha", "S1"))

    published = blocked_by_env["bus"].published
    assert [(e["type"], e["plan"]) for e in published] == [("reconcile", "beta")]
    assert published[0]["payload"] == {"reason": "blocked_by_done"}


def test_wake_blocked_by_publishes_nothing_when_no_plan_names_the_blocker(blocked_by_env) -> None:
    blocked_by_env["manifests"] = {
        "beta": {"stories": {"B1": {"status": "in_progress", "blocked_by": ["gamma:X"]}}}
    }

    story_done_signal.wake_blocked_by(_story_done("alpha", "S1"))

    assert blocked_by_env["bus"].published == []


def test_wake_blocked_by_ignores_a_non_list_blocked_by(blocked_by_env) -> None:
    blocked_by_env["manifests"] = {
        "beta": {"stories": {"B1": {"status": "in_progress", "blocked_by": "alpha:S1"}}}
    }

    story_done_signal.wake_blocked_by(_story_done("alpha", "S1"))

    assert blocked_by_env["bus"].published == []


def test_wake_blocked_by_publishes_nothing_for_an_event_without_a_story_key(blocked_by_env) -> None:
    blocked_by_env["manifests"] = {
        "beta": {"stories": {"B1": {"status": "in_progress", "blocked_by": ["alpha:S1"]}}}
    }

    story_done_signal.wake_blocked_by({"type": "story_done", "plan": "alpha"})

    assert blocked_by_env["bus"].published == []


def test_wake_blocked_by_stamps_the_event_namespace_on_the_reconcile(blocked_by_env) -> None:
    blocked_by_env["manifests"] = {
        "beta": {"stories": {"B1": {"status": "in_progress", "blocked_by": ["alpha:S1"]}}}
    }

    story_done_signal.wake_blocked_by(_story_done("alpha", "S1", namespace="tenant-a"))

    assert blocked_by_env["bus"].published[0]["namespace"] == "tenant-a"


def test_wake_blocked_by_logs_a_failing_manifest_read_and_does_not_raise(
    monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken_get_manifests(store):
        raise ConnectionError("db at 10.0.0.5 refused")

    monkeypatch.setattr(bound_records, "get_manifests", broken_get_manifests)

    with caplog.at_level(logging.WARNING, logger=SIGNAL_LOGGER):
        story_done_signal.wake_blocked_by(_story_done("alpha", "S1"))

    (record,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert record.error == "ConnectionError"
    assert "10.0.0.5" not in record.getMessage()


# ---------------------------------------------------------------------------
# AdvanceWorkerPool(on_advanced=...): the completion hook
# ---------------------------------------------------------------------------

_FAKE_WORKER = '''\
"""Tiny stand-in for ``pipeline.advance_worker`` (same wire protocol)."""

import json
import os
import sys
import time

in_fd, out_fd = int(sys.argv[1]), int(sys.argv[2])

with os.fdopen(in_fd, "r", encoding="utf-8") as reader:
    for raw_line in reader:
        plan = json.loads(raw_line)["plan"]
        if plan == "slow":
            time.sleep(5)
        if plan == "garbage":
            os.write(out_fd, b"not a json object\\n")
            continue
        os.write(out_fd, (json.dumps({"ok": True, "plan": plan}) + "\\n").encode())
'''


@pytest.fixture()
def worker_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the pool's argv builder at the fake worker script."""
    script = tmp_path / "fake_advance_worker.py"
    script.write_text(_FAKE_WORKER, encoding="utf-8")
    monkeypatch.setattr(
        advance_workers,
        "_worker_argv",
        lambda in_fd, out_fd: [sys.executable, str(script), str(in_fd), str(out_fd)],
    )
    return script


def _wait_for(predicate, timeout_s: float = 10.0) -> bool:
    """Return whether *predicate* became true within *timeout_s*."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _recording_queue() -> tuple[advance_queue.AdvanceQueue, list[str]]:
    """Return a queue and the list its ``finish`` calls append to."""
    queue = advance_queue.AdvanceQueue()
    finished: list[str] = []
    real_finish = queue.finish

    def _finish(plan_name: str, **kwargs) -> None:
        finished.append(plan_name)
        real_finish(plan_name, **kwargs)

    queue.finish = _finish  # type: ignore[method-assign]
    return queue, finished


def test_pool_calls_the_hook_once_per_successful_advance(worker_script: Path) -> None:
    queue, finished = _recording_queue()
    calls: list[tuple[str, str | None]] = []
    pool = advance_workers.AdvanceWorkerPool(
        size=1,
        queue=queue,
        plan_timeout_s=lambda: 10.0,
        on_advanced=lambda plan, namespace: calls.append((plan, namespace)),
    )
    queue.request("alpha")
    queue.request("beta")
    pool.start()
    try:
        assert _wait_for(lambda: len(finished) == 2)
    finally:
        pool.stop(timeout_s=5.0)

    assert calls == [("alpha", None), ("beta", None)]


def test_pool_does_not_call_the_hook_on_a_timeout(worker_script: Path) -> None:
    queue, finished = _recording_queue()
    calls: list[str] = []
    pool = advance_workers.AdvanceWorkerPool(
        size=1,
        queue=queue,
        plan_timeout_s=lambda: 0.5,
        on_advanced=lambda plan, namespace: calls.append(plan),
    )
    queue.request("slow")
    pool.start()
    try:
        assert _wait_for(lambda: finished == ["slow"])
    finally:
        pool.stop(timeout_s=5.0)

    assert pool.stats()["timeouts"] == 1
    assert calls == []


def test_pool_does_not_call_the_hook_on_an_unparsable_result(worker_script: Path) -> None:
    queue, finished = _recording_queue()
    calls: list[str] = []
    pool = advance_workers.AdvanceWorkerPool(
        size=1,
        queue=queue,
        plan_timeout_s=lambda: 10.0,
        on_advanced=lambda plan, namespace: calls.append(plan),
    )
    queue.request("garbage")
    pool.start()
    try:
        assert _wait_for(lambda: finished == ["garbage"])
    finally:
        pool.stop(timeout_s=5.0)

    assert calls == []
    assert pool.stats()["advances"] == 0


def test_a_raising_hook_does_not_end_the_worker_slot(worker_script: Path) -> None:
    queue, finished = _recording_queue()

    def broken_hook(plan: str, namespace: str | None) -> None:
        raise RuntimeError("hook exploded")

    pool = advance_workers.AdvanceWorkerPool(
        size=1,
        queue=queue,
        plan_timeout_s=lambda: 10.0,
        on_advanced=broken_hook,
    )
    queue.request("alpha")
    queue.request("beta")
    pool.start()
    try:
        assert _wait_for(lambda: len(finished) == 2)
    finally:
        pool.stop(timeout_s=5.0)

    assert pool.stats()["advances"] == 2
    assert pool.stats()["respawns"] == 0


# ---------------------------------------------------------------------------
# build_runtime: the hook and the story_done subscription, queue mode only
# ---------------------------------------------------------------------------


class FakeQueue:
    def request(self, plan_name, reason="", *, namespace=None):
        return True

    def last_advanced(self, plan_name):
        return None


class FakePool:
    def __init__(self, size, queue, plan_timeout_s, **kwargs):
        self.kwargs = kwargs

    def start(self):
        pass

    def stop(self, timeout_s=15.0):
        pass


@pytest.fixture()
def runtime_env(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Queue mode on, with the queue, pool and worker count faked; records the pool."""
    from pipeline import advance_pool

    monkeypatch.setenv("PIPELINE_ADVANCE_MODE", "queue")
    created: dict = {"pools": []}

    def fake_pool(size, queue, plan_timeout_s, **kwargs):
        pool = FakePool(size, queue, plan_timeout_s, **kwargs)
        created["pools"].append(pool)
        return pool

    monkeypatch.setattr(advance_queue, "AdvanceQueue", FakeQueue)
    monkeypatch.setattr(advance_workers, "AdvanceWorkerPool", fake_pool)
    monkeypatch.setattr(advance_pool, "_advance_workers", lambda: 1)
    monkeypatch.setattr(advance_pool, "_plan_timeout_seconds", lambda: 10.0)
    event_wiring.set_wake_hook(None)
    yield created
    event_wiring.set_wake_hook(None)


def test_build_runtime_with_signals_at_source_subscribes_story_done(
    runtime_env, monkeypatch
) -> None:
    monkeypatch.setattr(scan_cadence, "signals_at_source_enabled", lambda *a, **k: True)
    bus = RecordingBus()

    advance_runtime.build_runtime(bus, lambda: {"ok": True})

    assert "story_done" in [event_type for event_type, _ in bus.subscriptions]


def test_build_runtime_with_signals_at_source_passes_a_completion_hook(
    runtime_env, monkeypatch
) -> None:
    monkeypatch.setattr(scan_cadence, "signals_at_source_enabled", lambda *a, **k: True)

    advance_runtime.build_runtime(RecordingBus(), lambda: {"ok": True})

    (pool,) = runtime_env["pools"]
    assert callable(pool.kwargs.get("on_advanced"))


def test_build_runtime_with_signals_at_source_off_subscribes_no_story_done(
    runtime_env, monkeypatch
) -> None:
    monkeypatch.setattr(scan_cadence, "signals_at_source_enabled", lambda *a, **k: False)
    bus = RecordingBus()

    advance_runtime.build_runtime(bus, lambda: {"ok": True})

    assert "story_done" not in [event_type for event_type, _ in bus.subscriptions]


def test_build_runtime_with_signals_at_source_off_passes_no_completion_hook(
    runtime_env, monkeypatch
) -> None:
    monkeypatch.setattr(scan_cadence, "signals_at_source_enabled", lambda *a, **k: False)

    advance_runtime.build_runtime(RecordingBus(), lambda: {"ok": True})

    (pool,) = runtime_env["pools"]
    assert "on_advanced" not in pool.kwargs
