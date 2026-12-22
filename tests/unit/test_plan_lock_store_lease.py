"""Tests for the store lease that ``_plan_lock`` takes alongside the flock.

With a host-local lease store nothing changes: no lease call, no renewer
thread. With a shared store the flock and a store lease are taken together,
so an operator command on a second instance cannot mutate a plan the active
scheduler holds. The flock files live under the per-test plans directory the
autouse ``_isolate_plan_dir`` fixture in ``tests/unit/conftest.py`` provides.
"""

import fcntl
import logging
import os
import threading

import pytest

from pipeline import concurrency, leases, plan_lease, scheduler_lease

PLAN = "gamma-plan"
OTHER_OWNER = "other-host:99:feedface0000"
LOCK_LOGGER = "pipeline.concurrency"
RENEWER_NAME = "plan-lease-renewer"
REACQUIRE_ENV = "PIPELINE_PLAN_LOCK_REACQUIRE_TIMEOUT_SECONDS"


class _SharedStore(leases.InMemoryLeaseStore):
    shared = True


class _CountingStore(_SharedStore):
    def __init__(self) -> None:
        super().__init__()
        self.acquire_calls = 0

    def acquire(self, name, owner, ttl_seconds):
        self.acquire_calls += 1
        return super().acquire(name, owner, ttl_seconds)


class _HostLocalNoCalls(leases.InMemoryLeaseStore):
    """Host-local store: every method fails the test if the plan lock calls it."""

    def acquire(self, name, owner, ttl_seconds):
        raise AssertionError("host-local plan lock must not acquire a lease")

    def renew(self, lease, ttl_seconds):
        raise AssertionError("host-local plan lock must not renew a lease")

    def release(self, lease):
        raise AssertionError("host-local plan lock must not release a lease")

    def read(self, name):
        raise AssertionError("host-local plan lock must not read a lease")


@pytest.fixture(autouse=True)
def _isolated_lock_state(monkeypatch):
    monkeypatch.delenv(plan_lease.TTL_ENV, raising=False)
    monkeypatch.delenv(REACQUIRE_ENV, raising=False)
    concurrency._held_plan_locks().clear()
    concurrency._held_plan_locks().clear()
    concurrency._held_plan_lock_fds().clear()
    concurrency._held_plan_leases().clear()
    plan_lease.reset_for_tests()
    yield
    concurrency._held_plan_locks().clear()
    concurrency._held_plan_lock_fds().clear()
    concurrency._held_plan_leases().clear()
    plan_lease.reset_for_tests()


@pytest.fixture
def store(monkeypatch):
    shared = _CountingStore()
    monkeypatch.setattr(leases, "lease_store", lambda: shared)
    return shared


def _holder_owner(store):
    lease = store.read(plan_lease.lease_name(PLAN))
    return None if lease is None else lease.owner


def _other_takes_lease(store):
    return store.acquire(plan_lease.lease_name(PLAN), OTHER_OWNER, 60)


def _renewer_threads():
    return {t for t in threading.enumerate() if t.name == RENEWER_NAME}


# -- host-local store: unchanged behaviour -------------------------------------


def test_host_local_plan_lock_makes_no_lease_call_and_starts_no_renewer(monkeypatch):
    monkeypatch.setattr(leases, "lease_store", lambda: _HostLocalNoCalls())
    renewers_before = _renewer_threads()
    with concurrency._plan_lock(PLAN) as acquired:
        assert acquired is True
        with concurrency._released_plan_lock(PLAN):
            pass
    assert _renewer_threads() - renewers_before == set()


# -- shared store: flock and lease taken together ------------------------------


def test_shared_plan_lock_holds_the_lease_inside_the_block_and_frees_it_after(store):
    with concurrency._plan_lock(PLAN) as acquired:
        assert acquired is True
        assert _holder_owner(store) == scheduler_lease.owner_id()
    assert _holder_owner(store) is None


def test_plan_lock_yields_false_when_another_owner_holds_the_lease(store, caplog):
    caplog.set_level(logging.INFO, logger=LOCK_LOGGER)
    other = _other_takes_lease(store)
    with concurrency._plan_lock(PLAN) as acquired:
        assert acquired is False
    contended = [r for r in caplog.records if r.getMessage() == "plan lock contended"]
    assert len(contended) == 1
    assert PLAN not in concurrency._held_plan_locks()

    # The flock must not be left held: once the other owner releases, a fresh
    # attempt succeeds. Clearing the refusal memo keeps the test off the clock.
    store.release(other)
    plan_lease.reset_for_tests()
    with concurrency._plan_lock(PLAN) as acquired:
        assert acquired is True


def test_plan_lock_with_wait_succeeds_once_the_other_owner_releases_in_time(store):
    other = _other_takes_lease(store)
    releaser = threading.Timer(0.1, store.release, args=(other,))
    releaser.start()
    try:
        with concurrency._plan_lock(PLAN, wait_seconds=1) as acquired:
            assert acquired is True
    finally:
        releaser.join()


def test_nested_plan_lock_in_the_same_thread_makes_no_second_lease_call(store):
    with concurrency._plan_lock(PLAN) as outer:
        assert outer is True
        with concurrency._plan_lock(PLAN) as inner:
            assert inner is True
    assert store.acquire_calls == 1


def test_plan_lock_yields_false_and_logs_error_when_the_store_is_unavailable(
    monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger=LOCK_LOGGER)

    def unavailable():
        raise leases.LeaseError("store config is broken")

    monkeypatch.setattr(leases, "lease_store", unavailable)
    with concurrency._plan_lock(PLAN) as acquired:
        assert acquired is False
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert errors[0].getMessage() == "plan lease store unavailable"
    assert errors[0].error_type == "LeaseError"
    assert "store config is broken" not in caplog.text
    assert PLAN not in concurrency._held_plan_locks()


def test_exception_inside_the_plan_lock_block_still_releases_the_lease(store):
    with pytest.raises(RuntimeError, match="body failed"), concurrency._plan_lock(PLAN):
        raise RuntimeError("body failed")
    assert _holder_owner(store) is None


# -- _released_plan_lock: the lease is released with the flock -----------------


def test_released_plan_lock_frees_the_lease_during_the_body_and_retakes_it(store):
    with concurrency._plan_lock(PLAN) as acquired:
        assert acquired is True
        with concurrency._released_plan_lock(PLAN):
            assert _holder_owner(store) is None
            other = _other_takes_lease(store)
            assert other is not None
            store.release(other)
        assert _holder_owner(store) == scheduler_lease.owner_id()


def test_released_plan_lock_raises_timeout_when_another_owner_keeps_the_lease(
    store, monkeypatch
):
    monkeypatch.setenv(REACQUIRE_ENV, "0.2")
    with concurrency._plan_lock(PLAN) as acquired:
        assert acquired is True
        with (
            pytest.raises(concurrency.PlanLockReacquireTimeout, match="gamma-plan"),
            concurrency._released_plan_lock(PLAN),
        ):
            assert _other_takes_lease(store) is not None
        assert PLAN not in concurrency._held_plan_locks()

        # The flock is not held: with the other owner gone, a nested attempt
        # on the same plan gets both the flock and the lease.
        store.release(store.read(plan_lease.lease_name(PLAN)))
        plan_lease.reset_for_tests()
        with concurrency._plan_lock(PLAN) as nested:
            assert nested is True


def test_reacquire_timeout_leaves_the_other_threads_lease_and_flock_alone(
    store, monkeypatch
):
    monkeypatch.setenv(REACQUIRE_ENV, "0.2")
    other_holds = threading.Event()
    release_other = threading.Event()
    outcomes = []

    def other_thread():
        with concurrency._plan_lock(PLAN) as acquired:
            outcomes.append(acquired)
            other_holds.set()
            release_other.wait(timeout=5)

    other = threading.Thread(target=other_thread, daemon=True)
    with concurrency._plan_lock(PLAN) as acquired:
        assert acquired is True
        with (
            pytest.raises(concurrency.PlanLockReacquireTimeout, match="gamma-plan"),
            concurrency._released_plan_lock(PLAN),
        ):
            other.start()
            assert other_holds.wait(timeout=5)
        assert PLAN not in concurrency._held_plan_locks()
        assert PLAN not in concurrency._held_plan_leases()

        # The other thread's lease is still the one in the store and in the
        # registry: this thread's timed-out exit must not release it.
        holder = store.read(plan_lease.lease_name(PLAN))
        assert holder is not None
        assert plan_lease._held[PLAN].token == holder.token

    release_other.set()
    other.join(timeout=5)
    assert not other.is_alive()
    assert outcomes == [True]
    assert _holder_owner(store) is None


def test_lease_is_released_before_the_flock_is_dropped(store, monkeypatch):
    lock_path = concurrency._host_state()._root() / f"{PLAN}.lock"
    probes = []
    real_release = store.release

    def release_and_probe(lease):
        # A fresh open file description conflicts with the outer hold's flock
        # only while that flock is still held. "held" means the flock was up.
        fd = os.open(lock_path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            probes.append("free")
        except BlockingIOError:
            probes.append("held")
        finally:
            os.close(fd)
        return real_release(lease)

    monkeypatch.setattr(store, "release", release_and_probe)
    with concurrency._plan_lock(PLAN) as acquired:
        assert acquired is True
        with concurrency._released_plan_lock(PLAN):
            pass
    assert probes == ["held", "held"]


def test_window_exit_stores_the_retaken_lease_in_this_threads_map(store):
    with concurrency._plan_lock(PLAN) as acquired:
        assert acquired is True
        assert PLAN in concurrency._held_plan_leases()
        with concurrency._released_plan_lock(PLAN):
            assert PLAN not in concurrency._held_plan_leases()
        retaken = concurrency._held_plan_leases()[PLAN]
        assert store.read(plan_lease.lease_name(PLAN)).token == retaken.token
    assert PLAN not in concurrency._held_plan_leases()
    assert _holder_owner(store) is None
