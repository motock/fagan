"""Unit tests for the shared scheduler lease (pipeline/scheduler_lease.py)."""

from __future__ import annotations

import logging
import re
import threading

import pytest

from pipeline import leases, scheduler_lease
from pipeline.scheduler_lease import LEASE_NAME, TTL_ENV, SchedulerLease, ttl_from_env

TTL_S = 30
MARGIN_S = TTL_S / 5
OWNER = "host-a:4242:0123456789ab"


class FakeMonotonic:
    """A monotonic clock the test moves by hand."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class SharedStore(leases.InMemoryLeaseStore):
    """An in-memory store that reports itself as shared across hosts."""

    shared = True


def _lease(store, clock: FakeMonotonic, ttl_s: float = TTL_S) -> SchedulerLease:
    return SchedulerLease(store, OWNER, ttl_s, monotonic=clock)


def test_should_hold_lease_after_acquire():
    clock = FakeMonotonic()
    lease = _lease(SharedStore(clock=lambda: 0.0), clock)

    assert lease.try_acquire() is True
    assert lease.held() is True


def test_should_not_hold_lease_before_any_acquire():
    clock = FakeMonotonic()
    lease = _lease(SharedStore(clock=lambda: 0.0), clock)

    assert lease.held() is False


def test_should_stop_holding_exactly_at_deadline_minus_margin():
    clock = FakeMonotonic(100.0)
    lease = _lease(SharedStore(clock=lambda: 0.0), clock)
    assert lease.try_acquire() is True
    deadline = 100.0 + TTL_S - MARGIN_S

    clock.now = deadline - 1e-6
    assert lease.held() is True

    clock.now = deadline
    assert lease.held() is False


def test_should_not_extend_deadline_when_renew_is_refused():
    clock = FakeMonotonic()
    store = SharedStore(clock=lambda: 0.0)
    lease = _lease(store, clock)
    assert lease.try_acquire() is True
    store.renew = lambda _lease, _ttl: None  # taken over: the store refuses the renew

    clock.now = 10.0
    assert lease.renew() is False

    clock.now = TTL_S - MARGIN_S - 1e-6
    assert lease.held() is True
    clock.now = TTL_S - MARGIN_S
    assert lease.held() is False


def test_should_extend_deadline_when_renew_succeeds():
    clock = FakeMonotonic()
    lease = _lease(SharedStore(clock=lambda: 0.0), clock)
    assert lease.try_acquire() is True

    clock.now = 10.0
    assert lease.renew() is True

    clock.now = 10.0 + TTL_S - MARGIN_S - 1e-6
    assert lease.held() is True
    clock.now = 10.0 + TTL_S - MARGIN_S
    assert lease.held() is False


def test_should_not_renew_a_lease_never_acquired():
    clock = FakeMonotonic()
    lease = _lease(SharedStore(clock=lambda: 0.0), clock)

    assert lease.renew() is False
    assert lease.held() is False


def test_should_count_raising_renew_as_failure_and_log_error_type_only(caplog):
    clock = FakeMonotonic()
    store = SharedStore(clock=lambda: 0.0)
    lease = _lease(store, clock)
    assert lease.try_acquire() is True

    def _raise(_lease, _ttl):
        raise RuntimeError(f"secret detail for {OWNER}")

    store.renew = _raise
    clock.now = 10.0
    with caplog.at_level(logging.WARNING, logger=scheduler_lease.__name__):
        assert lease.renew() is False

    records = [r for r in caplog.records if r.name == scheduler_lease.__name__]
    assert [r.levelno for r in records] == [logging.WARNING]
    message = records[0].getMessage()
    assert "RuntimeError" in message
    assert OWNER not in message
    assert "secret detail" not in message
    # A raising renew never extends the deadline set by the acquire.
    clock.now = TTL_S - MARGIN_S
    assert lease.held() is False


def test_should_count_raising_acquire_as_failure(caplog):
    clock = FakeMonotonic()
    store = SharedStore(clock=lambda: 0.0)

    def _raise(_name, _owner, _ttl):
        raise OSError("disk gone")

    store.acquire = _raise
    lease = _lease(store, clock)

    with caplog.at_level(logging.WARNING, logger=scheduler_lease.__name__):
        assert lease.try_acquire() is False
    assert lease.held() is False
    assert "OSError" in caplog.records[-1].getMessage()


def test_should_take_deadline_from_before_the_acquire_call_began():
    clock = FakeMonotonic()
    store = SharedStore(clock=lambda: 0.0)
    real_acquire = store.acquire

    def _slow_acquire(name, owner, ttl):
        clock.advance(TTL_S)  # the store call takes as long as the whole TTL
        return real_acquire(name, owner, ttl)

    store.acquire = _slow_acquire
    lease = _lease(store, clock)

    assert lease.try_acquire() is True
    assert lease.held() is False


def test_should_release_so_another_owner_can_acquire_at_once():
    clock = FakeMonotonic()
    store = SharedStore(clock=lambda: 0.0)
    lease = _lease(store, clock)
    assert lease.try_acquire() is True

    lease.release()

    assert lease.held() is False
    assert store.acquire(LEASE_NAME, "other-host:1:ffffffffffff", TTL_S) is not None


def test_should_swallow_store_error_on_release_and_stop_holding(caplog):
    clock = FakeMonotonic()
    store = SharedStore(clock=lambda: 0.0)
    lease = _lease(store, clock)
    assert lease.try_acquire() is True

    def _raise(_lease):
        raise RuntimeError("store down")

    store.release = _raise
    with caplog.at_level(logging.WARNING, logger=scheduler_lease.__name__):
        lease.release()

    assert lease.held() is False
    assert "RuntimeError" in caplog.records[-1].getMessage()


def test_should_report_held_false_when_store_refuses_another_holder():
    clock = FakeMonotonic()
    store = SharedStore(clock=lambda: 0.0)
    assert store.acquire(LEASE_NAME, "other-host:1:ffffffffffff", TTL_S) is not None
    lease = _lease(store, clock)

    assert lease.try_acquire() is False
    assert lease.held() is False


@pytest.mark.parametrize("value", ["10", "300", "30"])
def test_should_accept_ttl_within_bounds(monkeypatch, value):
    monkeypatch.setenv(TTL_ENV, value)

    assert ttl_from_env() == int(value)


def test_should_default_ttl_to_thirty_when_unset(monkeypatch):
    monkeypatch.delenv(TTL_ENV, raising=False)

    assert ttl_from_env() == 30


@pytest.mark.parametrize("value", ["9", "301", "0", "-1", "abc", "", "10.5", " 10"])
def test_should_refuse_ttl_outside_bounds_or_malformed(monkeypatch, value):
    monkeypatch.setenv(TTL_ENV, value)

    with pytest.raises(ValueError, match=re.escape(TTL_ENV)):
        ttl_from_env()


def test_should_name_the_setting_and_not_the_value_when_refusing_ttl(monkeypatch):
    monkeypatch.setenv(TTL_ENV, "9999-secret")

    with pytest.raises(ValueError) as excinfo:
        ttl_from_env()

    assert "9999-secret" not in str(excinfo.value)


def test_should_return_same_owner_id_within_a_process():
    first = scheduler_lease.owner_id()

    assert scheduler_lease.owner_id() == first
    assert re.fullmatch(r"[^:]+:\d+:[0-9a-f]{12}", first)


def test_should_exit_renewer_without_renewing_when_stop_is_already_set():
    clock = FakeMonotonic()
    store = SharedStore(clock=lambda: 0.0)
    lease = _lease(store, clock)
    renew_calls: list[object] = []

    def _recording_renew(ls, _ttl):
        renew_calls.append(ls)

    store.renew = _recording_renew
    assert lease.try_acquire() is True
    stop = threading.Event()
    stop.set()

    thread = lease.start_renewing(stop)
    thread.join(5)

    assert not thread.is_alive()
    assert renew_calls == []


def test_should_stand_by_until_the_lease_is_free_and_write_standby_health():
    clock = FakeMonotonic()
    wall = FakeMonotonic()
    store = SharedStore(clock=wall)
    assert store.acquire(LEASE_NAME, "other-host:1:ffffffffffff", TTL_S) is not None
    lease = _lease(store, clock)
    stop = threading.Event()
    written: list[dict] = []
    sleeps: list[float] = []

    class _HostState:
        def write_scheduler_health(self, payload):
            written.append(dict(payload))

    def _sleep(seconds: float) -> None:
        sleeps.append(seconds)
        wall.advance(seconds)  # the other owner's lease expires after one TTL

    assert scheduler_lease.stand_by(lease, _HostState(), stop, _sleep) is True
    assert sleeps == [TTL_S / 3, TTL_S / 3, TTL_S / 3]
    assert written[0]["role"] == "standby"
    assert "heartbeat_ts" in written[0]
    assert "owner" not in str(written[0]).lower()
    assert lease.held() is True


def test_should_return_false_from_stand_by_when_stopped_before_acquire():
    clock = FakeMonotonic()
    store = SharedStore(clock=lambda: 0.0)
    assert store.acquire(LEASE_NAME, "other-host:1:ffffffffffff", TTL_S) is not None
    lease = _lease(store, clock)
    stop = threading.Event()

    def _sleep(_seconds: float) -> None:
        stop.set()  # what SIGTERM does while standing by

    class _HostState:
        def write_scheduler_health(self, _payload):
            return None

    assert scheduler_lease.stand_by(lease, _HostState(), stop, _sleep) is False
    assert lease.held() is False
