"""Starting the instance heartbeat once per long-lived process.

The store is an in-memory lease store marked shared, the instance id is fixed,
and every process start path is driven with its collaborators stubbed, so no
real server, daemon or thread outlives a test. Each test that starts the
heartbeat stops its stop event before it returns.
"""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pipeline import instance as instance_identity
from pipeline import instance_heartbeat as hb
from pipeline import leases
from pipeline.leases import InMemoryLeaseStore

THIS = "abc12345"
ENV = hb.ENV_VAR
REPO_ROOT = Path(__file__).resolve().parents[2]
MCP_SHIM = REPO_ROOT / "app" / "pipeline_mcp_server.py"
HEARTBEAT_THREAD = "instance-heartbeat"


class SharedStore(InMemoryLeaseStore):
    shared = True


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setattr(instance_identity, "instance_id", lambda: THIS)
    leases.reset_for_tests()
    hb.reset_for_tests()
    yield
    leases.reset_for_tests()
    hb.reset_for_tests()


def _heartbeat_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == HEARTBEAT_THREAD and t.is_alive()]


def _use_store(monkeypatch: pytest.MonkeyPatch, store: InMemoryLeaseStore) -> None:
    monkeypatch.setattr(leases, "lease_store", lambda: store)


# -- start_for_process ---------------------------------------------------------


def test_should_start_nothing_and_return_none_when_store_is_not_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryLeaseStore()
    _use_store(monkeypatch, store)
    before = set(_heartbeat_threads())

    assert hb.start_for_process() is None

    assert set(_heartbeat_threads()) <= before
    assert store.read(hb.lease_name(THIS)) is None


def test_should_hold_the_instance_lease_and_return_a_stop_event_on_a_shared_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SharedStore()
    _use_store(monkeypatch, store)

    stop = hb.start_for_process()
    try:
        assert isinstance(stop, threading.Event)
        assert not stop.is_set()
        assert store.read(hb.lease_name(THIS)) is not None
    finally:
        assert stop is not None
        stop.set()


def test_should_return_the_same_event_and_start_no_second_thread_on_a_second_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_store(monkeypatch, SharedStore())
    before = set(_heartbeat_threads())

    first = hb.start_for_process()
    try:
        second = hb.start_for_process()
        assert second is first
        assert len(set(_heartbeat_threads()) - before) == 1
    finally:
        assert first is not None
        first.set()


def test_should_return_none_and_log_one_warning_without_the_message_when_store_factory_raises(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _refuse():
        raise RuntimeError("backend password=hunter2")

    monkeypatch.setattr(leases, "lease_store", _refuse)

    with caplog.at_level(logging.WARNING, logger="pipeline.instance_heartbeat"):
        assert hb.start_for_process() is None
        assert hb.start_for_process() is None

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].__dict__["exception_type"] == "RuntimeError"
    assert "may be judged dead" in warnings[0].getMessage()
    assert "hunter2" not in warnings[0].getMessage()
    assert "hunter2" not in str(warnings[0].__dict__)


@pytest.mark.parametrize("raw", ["9", "ten"])
def test_should_return_none_and_log_one_warning_when_the_ttl_is_refused(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raw: str
) -> None:
    monkeypatch.setenv(ENV, raw)
    _use_store(monkeypatch, SharedStore())

    with caplog.at_level(logging.WARNING, logger="pipeline.instance_heartbeat"):
        assert hb.start_for_process() is None

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].__dict__["exception_type"] == "ValueError"
    assert raw not in warnings[0].getMessage()


def test_should_log_one_info_line_with_the_ttl_when_the_heartbeat_starts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _use_store(monkeypatch, SharedStore())

    with caplog.at_level(logging.INFO, logger="pipeline.instance_heartbeat"):
        stop = hb.start_for_process()
    try:
        started = [r for r in caplog.records if r.getMessage() == "instance heartbeat started"]
        assert len(started) == 1
        assert started[0].levelno == logging.INFO
        assert started[0].__dict__["ttl_s"] == hb.DEFAULT_TTL_S
    finally:
        assert stop is not None
        stop.set()


# -- process start paths -------------------------------------------------------


class _Recorder:
    """Stands in for start_for_process; returns a stop event the test can inspect."""

    def __init__(self) -> None:
        self.calls = 0
        self.stop = threading.Event()

    def __call__(self) -> threading.Event:
        self.calls += 1
        return self.stop


def test_should_start_the_heartbeat_once_before_standby_in_the_scheduler_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pipeline import scheduler_daemon as mod
    from pipeline import scheduler_lease
    from pipeline.host_state import FileHostState

    order: list[str] = []
    recorder = _Recorder()

    def _start() -> threading.Event:
        order.append("heartbeat")
        return recorder()

    def _stand_by(lease, host_state, stop_event, sleep) -> bool:
        order.append("stand_by")
        return False

    monkeypatch.setattr(hb, "start_for_process", _start)
    monkeypatch.setattr(scheduler_lease, "stand_by", _stand_by)
    monkeypatch.setattr(mod, "SchedulerDaemon", lambda **kwargs: None)
    monkeypatch.setattr(mod, "signal", lambda signum, handler: None)
    monkeypatch.setattr(mod, "build_bus", lambda: object())
    monkeypatch.setattr(mod, "start_consumers", lambda bus: None)
    monkeypatch.setattr(mod, "stop_consumers", lambda: None)
    _use_store(monkeypatch, SharedStore())
    monkeypatch.delenv("PIPELINE_SCHEDULER_HEALTH_PATH", raising=False)

    host_state = FileHostState(tmp_path)
    host_state.ensure_root()
    assert mod.run_daemon(host_state=host_state, advance_fn=lambda: None) == 0

    assert recorder.calls == 1
    assert order == ["heartbeat", "stand_by"]
    assert recorder.stop.is_set()


def test_should_start_the_heartbeat_once_in_the_dashboard_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import dashboard as d

    recorder = _Recorder()
    monkeypatch.setattr(hb, "start_for_process", recorder)

    with TestClient(d.app):
        assert recorder.calls == 1
        assert not recorder.stop.is_set()

    assert recorder.calls == 1
    assert recorder.stop.is_set()


def _run_mcp_shim(monkeypatch: pytest.MonkeyPatch, transport: str | None):
    import runpy

    from app import policy
    from pipeline import remote_transport, runtime_check, settings_env_guard
    from pipeline import server as pipeline_server

    calls: dict[str, list] = {"run": [], "serve": []}
    recorder = _Recorder()
    monkeypatch.setattr(hb, "start_for_process", recorder)
    monkeypatch.setattr(runtime_check, "interpreter_problem", lambda: None)
    monkeypatch.setattr(settings_env_guard, "refuse_retired_env", lambda: None)
    monkeypatch.setattr(policy, "activate_authorizer", lambda: None)
    monkeypatch.setattr(pipeline_server.mcp, "run", lambda *a, **k: calls["run"].append(a))
    monkeypatch.setattr(remote_transport, "serve", lambda mcp, *a, **k: calls["serve"].append(mcp))
    if transport is None:
        monkeypatch.delenv("PIPELINE_MCP_TRANSPORT", raising=False)
    else:
        monkeypatch.setenv("PIPELINE_MCP_TRANSPORT", transport)
    runpy.run_path(str(MCP_SHIM), run_name="__main__")
    return calls, recorder


def test_should_start_the_heartbeat_once_in_the_mcp_server_http_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, recorder = _run_mcp_shim(monkeypatch, "streamable-http")

    assert recorder.calls == 1
    assert len(calls["serve"]) == 1
    assert calls["run"] == []
    assert recorder.stop.is_set()


def test_should_not_start_the_heartbeat_in_the_mcp_server_stdio_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, recorder = _run_mcp_shim(monkeypatch, None)

    assert recorder.calls == 0
    assert len(calls["run"]) == 1
    assert calls["serve"] == []


# -- judgement stays off the production path -----------------------------------


def test_should_leave_is_dead_referenced_only_by_heartbeat_and_process_liveness() -> None:
    offenders: list[str] = []
    for directory in ("pipeline", "app"):
        for path in sorted((REPO_ROOT / directory).rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel in ("pipeline/instance_heartbeat.py", "pipeline/process_liveness.py"):
                continue
            if re.search(r"\bis_dead\b", path.read_text(encoding="utf-8")):
                offenders.append(rel)
    assert offenders == []
