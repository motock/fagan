"""Unit tests for the shared scheduler lease as the daemon uses it."""

from __future__ import annotations

import datetime as dt
import json
import logging
import signal as signal_module
from typing import ClassVar

import pytest

from pipeline import leases, scheduler_lease, scheduler_tick
from pipeline import scheduler_daemon as mod
from pipeline.host_state import FileHostState
from pipeline.scheduler_daemon import SchedulerDaemon
from pipeline.scheduler_lease import LEASE_NAME, TTL_ENV, SchedulerLease

TTL_S = 30
OTHER_OWNER = "other-host:1:ffffffffffff"
HEALTH_KEYS = {
    "alive",
    "last_reconcile_ts",
    "last_scan_ts",
    "last_error",
    "reconcile_count",
    "scan_count",
    "reconcile_timed_out",
}


class SharedStore(leases.InMemoryLeaseStore):
    shared = True


class FakeClock:
    """A clock the test moves by hand; used for the store's wall time and monotonic time."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeSchedulerDaemon:
    """Stand-in for SchedulerDaemon that records construction and never loops."""

    instances: ClassVar[list[FakeSchedulerDaemon]] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.run_forever_calls: list = []
        FakeSchedulerDaemon.instances.append(self)

    def run_forever(self, stop_event) -> None:
        self.run_forever_calls.append(stop_event)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Patch the collaborators run_daemon() wires up; the lease store is set per test."""
    FakeSchedulerDaemon.instances = []
    monkeypatch.setattr(mod, "SchedulerDaemon", FakeSchedulerDaemon)
    monkeypatch.delenv("PIPELINE_SCHEDULER_INTERVAL_S", raising=False)
    monkeypatch.delenv("PIPELINE_SCHEDULER_HEALTH_PATH", raising=False)
    monkeypatch.delenv(TTL_ENV, raising=False)
    calls = {"build_bus": 0, "start_consumers": [], "stop_consumers": 0, "scan": []}

    def fake_build_bus():
        calls["build_bus"] += 1
        return object()

    def fake_stop_consumers():
        calls["stop_consumers"] += 1

    monkeypatch.setattr(mod, "build_bus", fake_build_bus)
    monkeypatch.setattr(
        mod, "start_consumers", lambda bus: calls["start_consumers"].append(bus)
    )
    monkeypatch.setattr(mod, "stop_consumers", fake_stop_consumers)
    monkeypatch.setattr(mod, "scan_all_plans", lambda bus: calls["scan"].append(bus))
    handlers: dict[int, object] = {}
    monkeypatch.setattr(
        mod, "signal", lambda signum, handler: handlers.__setitem__(signum, handler)
    )
    return {
        "tmp_path": tmp_path,
        "calls": calls,
        "handlers": handlers,
        "monkeypatch": monkeypatch,
    }


def _use_store(env, store) -> None:
    env["monkeypatch"].setattr(leases, "lease_store", lambda: store)


def _drive_standby(env, on_sleep) -> list[float]:
    """Run stand_by with a fake sleep that calls ``on_sleep(interval)``; return the intervals."""
    intervals: list[float] = []
    real_stand_by = scheduler_lease.stand_by

    def _sleep(seconds: float) -> None:
        intervals.append(seconds)
        on_sleep(seconds)

    env["monkeypatch"].setattr(
        scheduler_lease,
        "stand_by",
        lambda lease, host_state, stop_event, _unused_sleep: real_stand_by(
            lease, host_state, stop_event, _sleep
        ),
    )
    return intervals


def _run(env) -> int:
    """Run the production daemon entrypoint against this test's plan dir and a no-op advance."""
    host_state = FileHostState(env["tmp_path"])
    host_state.ensure_root()
    return mod.run_daemon(host_state=host_state, advance_fn=lambda: None)


def _health_file(env) -> dict:
    path = FileHostState(env["tmp_path"]).scheduler_health_path()
    return json.loads(path.read_text(encoding="utf-8"))


def test_should_run_host_local_without_a_lease_and_start_consumers_once(env):
    acquire_calls: list[str] = []

    class _Local(leases.InMemoryLeaseStore):
        def acquire(self, name, owner, ttl_seconds):
            acquire_calls.append(name)
            return super().acquire(name, owner, ttl_seconds)

    _use_store(env, _Local())

    assert _run(env) == 0

    assert acquire_calls == []
    assert env["calls"]["build_bus"] == 1
    assert len(env["calls"]["start_consumers"]) == 1
    assert FakeSchedulerDaemon.instances[0].kwargs["lease"] is None


def test_should_stand_by_with_no_bus_consumers_or_scan_and_return_0_on_sigterm(env):
    store = SharedStore(clock=FakeClock())
    assert store.acquire(LEASE_NAME, OTHER_OWNER, TTL_S) is not None
    _use_store(env, store)

    def _sigterm(_seconds):
        env["handlers"][signal_module.SIGTERM](signal_module.SIGTERM, None)

    intervals = _drive_standby(env, _sigterm)

    assert _run(env) ==0

    assert intervals == [TTL_S / 3]
    assert env["calls"]["build_bus"] == 0
    assert env["calls"]["start_consumers"] == []
    assert env["calls"]["scan"] == []
    assert FakeSchedulerDaemon.instances == []


def test_should_write_standby_health_with_fresh_heartbeat_while_waiting(env):
    store = SharedStore(clock=FakeClock())
    assert store.acquire(LEASE_NAME, OTHER_OWNER, TTL_S) is not None
    _use_store(env, store)

    def _sigterm(_seconds):
        env["handlers"][signal_module.SIGTERM](signal_module.SIGTERM, None)

    _drive_standby(env, _sigterm)

    assert _run(env) ==0

    health = _health_file(env)
    assert health["role"] == "standby"
    heartbeat = dt.datetime.fromisoformat(health["heartbeat_ts"])
    assert abs((dt.datetime.now(dt.UTC) - heartbeat).total_seconds()) < 60


def test_should_become_active_once_other_owner_lease_expires_and_start_consumers_once(
    env,
):
    wall = FakeClock()
    store = SharedStore(clock=wall)
    assert store.acquire(LEASE_NAME, OTHER_OWNER, TTL_S) is not None
    _use_store(env, store)
    intervals = _drive_standby(env, wall.advance)

    assert _run(env) ==0

    # Held by the other owner at t=0, 10 and 20; free at t=30 when its TTL ends.
    assert intervals == [TTL_S / 3, TTL_S / 3, TTL_S / 3]
    assert env["calls"]["build_bus"] == 1
    assert len(env["calls"]["start_consumers"]) == 1
    assert FakeSchedulerDaemon.instances[0].kwargs["lease"] is not None
    assert env["calls"]["stop_consumers"] == 1
    # The clean stop released the lease, so another owner can take it at once.
    assert store.read(LEASE_NAME) is None
    assert store.acquire(LEASE_NAME, OTHER_OWNER, TTL_S) is not None


def test_should_refuse_invalid_ttl_before_any_lease_call_and_return_1(
    env, monkeypatch, capsys
):
    monkeypatch.setenv(TTL_ENV, "9")
    acquire_calls: list = []

    class _Recording(SharedStore):
        def acquire(self, name, owner, ttl_seconds):
            acquire_calls.append(name)
            return super().acquire(name, owner, ttl_seconds)

    _use_store(env, _Recording(clock=FakeClock()))

    assert _run(env) ==1

    assert acquire_calls == []
    assert env["calls"]["build_bus"] == 0
    err = capsys.readouterr().err
    assert TTL_ENV in err
    assert "9" not in err.replace(TTL_ENV, "")


def test_should_return_1_with_one_line_when_lease_store_cannot_be_built(env, capsys):
    def _unusable():
        raise leases.LeaseError("PIPELINE_LEASE_STORE_PLUGIN names no plugin")

    env["monkeypatch"].setattr(leases, "lease_store", _unusable)

    assert _run(env) ==1

    assert env["calls"]["build_bus"] == 0
    err_lines = capsys.readouterr().err.strip().splitlines()
    assert len(err_lines) == 1
    assert "lease store unavailable" in err_lines[0]


# -- SchedulerDaemon with a lease: run_once, health ---------------------------------


def _daemon(tmp_path, lease, clock, scan_fn, reconcile_fn=lambda: None, health=True):
    return SchedulerDaemon(
        reconcile_fn=reconcile_fn,
        scan_fn=scan_fn,
        bus=object(),
        interval_s=0,  # reconcile is due on every tick
        clock=clock,
        health_path=str(tmp_path / "health.json") if health else None,
        lease=lease,
    )


def _held_lease(clock: FakeClock) -> SchedulerLease:
    store = SharedStore(clock=FakeClock())
    lease = SchedulerLease(store, "host-a:1:0123456789ab", TTL_S, monotonic=clock)
    assert lease.try_acquire() is True
    return lease


@pytest.fixture
def phases(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(
        scheduler_tick, "run_drain_phase", lambda d: seen.append("drain")
    )
    monkeypatch.setattr(
        scheduler_tick, "run_intake_phases", lambda: seen.append("intake")
    )
    return seen


def test_should_run_every_phase_while_lease_is_held(tmp_path, phases):
    clock = FakeClock()
    lease = _held_lease(clock)
    scans: list[str] = []
    reconciles: list[str] = []
    daemon = _daemon(
        tmp_path,
        lease,
        clock,
        scan_fn=lambda: scans.append("scan"),
        reconcile_fn=lambda: reconciles.append("reconcile"),
    )

    daemon.run_once()

    assert scans == ["scan"]
    assert reconciles == ["reconcile"]
    assert phases == ["drain", "intake"]


def test_should_raise_system_exit_and_start_no_phase_when_lease_is_not_held(
    tmp_path, phases
):
    clock = FakeClock()
    store = SharedStore(clock=FakeClock())
    lease = SchedulerLease(
        store, "host-a:1:0123456789ab", TTL_S, monotonic=clock
    )  # never acquired
    scans: list[str] = []
    reconciles: list[str] = []
    daemon = _daemon(
        tmp_path,
        lease,
        clock,
        scan_fn=lambda: scans.append("scan"),
        reconcile_fn=lambda: reconciles.append("reconcile"),
    )

    with pytest.raises(SystemExit) as excinfo:
        daemon.run_once()

    assert excinfo.value.code == 1
    assert scans == []
    assert reconciles == []
    assert phases == []


def test_should_run_scan_only_when_lease_is_lost_between_scan_and_reconcile(
    tmp_path, phases, caplog
):
    clock = FakeClock()
    lease = _held_lease(clock)
    scans: list[str] = []
    reconciles: list[str] = []

    def _scan_then_lose_lease():
        scans.append("scan")
        clock.advance(TTL_S)  # the local deadline passes while the scan runs

    daemon = _daemon(
        tmp_path,
        lease,
        clock,
        scan_fn=_scan_then_lose_lease,
        reconcile_fn=lambda: reconciles.append("reconcile"),
    )

    with (
        caplog.at_level(logging.ERROR, logger="pipeline.scheduler_daemon"),
        pytest.raises(SystemExit) as excinfo,
    ):
        daemon.run_once()

    assert excinfo.value.code == 1
    assert scans == ["scan"]
    assert reconciles == []
    assert phases == []
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage() == "scheduler: lease lost, stopping"
        for r in caplog.records
    )
    assert _health_file_at(tmp_path)["role"] == "active"


def _health_file_at(tmp_path) -> dict:
    return json.loads((tmp_path / "health.json").read_text(encoding="utf-8"))


def test_should_keep_health_key_set_exactly_when_lease_is_set(tmp_path):
    clock = FakeClock()
    daemon = _daemon(tmp_path, _held_lease(clock), clock, scan_fn=lambda: None)

    assert set(daemon.health()) == HEALTH_KEYS


def test_should_write_role_active_only_when_lease_is_set(tmp_path):
    clock = FakeClock()
    with_lease = _daemon(tmp_path, _held_lease(clock), clock, scan_fn=lambda: None)
    without_lease = _daemon(tmp_path, None, clock, scan_fn=lambda: None)

    with_lease.write_health(str(tmp_path / "with.json"))
    without_lease.write_health(str(tmp_path / "without.json"))

    assert json.loads((tmp_path / "with.json").read_text())["role"] == "active"
    assert "role" not in json.loads((tmp_path / "without.json").read_text())
