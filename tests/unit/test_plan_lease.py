"""Tests for ``pipeline.plan_lease``: the store lease taken with the plan flock.

The lease store is injected by replacing ``leases.lease_store`` with a
``shared = True`` in-memory store on a fake clock, so no test depends on the
real clock or on a configured plugin. Renewal is driven by calling
``renew_round()`` directly; the renewer thread itself is only checked for
being one daemon thread, never waited on.
"""

import hashlib
import logging
import re
import threading
import time

import pytest

from pipeline import leases, plan_lease, scheduler_lease

LOGGER_NAME = "pipeline.plan_lease"
PLAN = "alpha plan"
OTHER_OWNER = "other-host:99:feedface0000"
TTL_ENV = plan_lease.TTL_ENV
RENEWER_NAME = "plan-lease-renewer"


class _Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _SharedStore(leases.InMemoryLeaseStore):
    shared = True


@pytest.fixture(autouse=True)
def _fresh_registry(monkeypatch):
    monkeypatch.delenv(TTL_ENV, raising=False)
    plan_lease.reset_for_tests()
    yield
    plan_lease.reset_for_tests()


@pytest.fixture
def clock():
    return _Clock()


@pytest.fixture
def store(clock, monkeypatch):
    shared = _SharedStore(clock=clock)
    monkeypatch.setattr(leases, "lease_store", lambda: shared)
    return shared


def _records(caplog, level):
    return [r for r in caplog.records if r.name == LOGGER_NAME and r.levelno == level]


def _renewer_threads():
    return [t for t in threading.enumerate() if t.name == RENEWER_NAME]


# -- lease_name ----------------------------------------------------------------


def test_lease_name_is_the_plan_prefix_and_the_sha256_hex_digest():
    expected = "plan/" + hashlib.sha256(PLAN.encode("utf-8")).hexdigest()
    assert plan_lease.lease_name(PLAN) == expected
    assert re.fullmatch(r"plan/[0-9a-f]{64}", plan_lease.lease_name(PLAN))


@pytest.mark.parametrize("plan", ["Plan With Spaces", "UPPER-case", "plän ünïcode ✓"])
def test_lease_name_is_accepted_by_the_lease_name_validator(plan):
    name = plan_lease.lease_name(plan)
    assert leases.validate_name(name) == name


def test_different_plan_names_get_different_lease_names():
    assert plan_lease.lease_name("alpha") != plan_lease.lease_name("beta")
    assert plan_lease.lease_name("alpha") != plan_lease.lease_name("Alpha")


# -- active --------------------------------------------------------------------


def test_active_reports_the_shared_flag_of_the_store(store):
    assert plan_lease.active() is True


def test_active_is_false_for_a_host_local_store(monkeypatch):
    monkeypatch.setattr(leases, "lease_store", lambda: leases.InMemoryLeaseStore())
    assert plan_lease.active() is False


def test_active_propagates_a_lease_error_from_the_store_lookup(monkeypatch):
    def unavailable():
        raise leases.LeaseError("store config is broken")

    monkeypatch.setattr(leases, "lease_store", unavailable)
    with pytest.raises(leases.LeaseError):
        plan_lease.active()


# -- acquire / refusal memo ----------------------------------------------------


def test_acquire_on_a_free_plan_takes_the_store_lease(store):
    assert plan_lease.acquire(PLAN) is True
    holder = store.read(plan_lease.lease_name(PLAN))
    assert holder is not None
    assert holder.owner == scheduler_lease.owner_id()


def test_acquire_on_a_plan_another_owner_holds_returns_false(store):
    store.acquire(plan_lease.lease_name(PLAN), OTHER_OWNER, 60)
    assert plan_lease.acquire(PLAN) is False
    assert store.read(plan_lease.lease_name(PLAN)).owner == OTHER_OWNER


def test_acquire_returns_false_and_logs_only_the_error_type_when_store_raises(
    monkeypatch, store, caplog
):
    caplog.set_level(logging.WARNING, logger=LOGGER_NAME)

    def boom(name, owner, ttl):
        raise RuntimeError("secret detail in store message")

    monkeypatch.setattr(store, "acquire", boom)
    assert plan_lease.acquire(PLAN) is False
    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert warnings[0].getMessage() == "plan lease acquire failed"
    assert warnings[0].error_type == "RuntimeError"
    assert "secret detail" not in caplog.text
    assert scheduler_lease.owner_id() not in caplog.text


def test_refused_acquire_within_the_memo_window_does_not_call_the_store(
    monkeypatch, store
):
    store.acquire(plan_lease.lease_name(PLAN), OTHER_OWNER, 60)
    calls = []
    real_acquire = store.acquire

    def counting(name, owner, ttl):
        calls.append(name)
        return real_acquire(name, owner, ttl)

    monkeypatch.setattr(store, "acquire", counting)
    assert plan_lease.acquire(PLAN) is False
    assert plan_lease.acquire(PLAN) is False
    assert len(calls) == 1


def test_refusal_memo_expires_so_a_later_acquire_calls_the_store(store):
    other = store.acquire(plan_lease.lease_name(PLAN), OTHER_OWNER, 60)
    assert plan_lease.acquire(PLAN) is False
    store.release(other)
    time.sleep(0.3)
    assert plan_lease.acquire(PLAN) is True


# -- release -------------------------------------------------------------------


def test_release_frees_the_store_lease_for_another_owner_at_once(store):
    assert plan_lease.acquire(PLAN) is True
    plan_lease.release(PLAN)
    assert store.acquire(plan_lease.lease_name(PLAN), OTHER_OWNER, 60) is not None


def test_release_of_an_unknown_plan_calls_nothing(monkeypatch):
    class _NoCalls(_SharedStore):
        def acquire(self, name, owner, ttl_seconds):
            raise AssertionError("acquire must not be called")

        def renew(self, lease, ttl_seconds):
            raise AssertionError("renew must not be called")

        def release(self, lease):
            raise AssertionError("release must not be called")

        def read(self, name):
            raise AssertionError("read must not be called")

    monkeypatch.setattr(leases, "lease_store", lambda: _NoCalls())
    plan_lease.release("never-acquired")


def test_release_swallows_a_store_error_and_logs_a_warning(store, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER_NAME)
    assert plan_lease.acquire(PLAN) is True

    def boom(lease):
        raise RuntimeError("release failed")

    monkeypatch.setattr(store, "release", boom)
    plan_lease.release(PLAN)
    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert warnings[0].error_type == "RuntimeError"


# -- renewer -------------------------------------------------------------------


def test_first_successful_acquire_starts_exactly_one_daemon_renewer(store):
    assert plan_lease.acquire(PLAN) is True
    threads = _renewer_threads()
    assert len(threads) == 1
    assert threads[0].daemon is True
    assert plan_lease.acquire("beta plan") is True
    assert len(_renewer_threads()) == 1


def test_renew_round_extends_the_stored_expiry(store, clock):
    assert plan_lease.acquire(PLAN) is True
    clock.now = 1030.0
    plan_lease.renew_round()
    holder = store.read(plan_lease.lease_name(PLAN))
    assert holder.expires_at == 1030.0 + plan_lease.DEFAULT_TTL_SECONDS


def test_renew_that_returns_none_removes_the_entry_and_logs_an_error(
    store, clock, caplog
):
    caplog.set_level(logging.ERROR, logger=LOGGER_NAME)
    assert plan_lease.acquire(PLAN) is True
    clock.now = 1000.0 + plan_lease.DEFAULT_TTL_SECONDS + 1
    store.acquire(plan_lease.lease_name(PLAN), OTHER_OWNER, 60)
    plan_lease.renew_round()
    assert PLAN not in plan_lease._held
    lost = _records(caplog, logging.ERROR)
    assert len(lost) == 1
    assert lost[0].getMessage() == "plan lease lost"
    assert lost[0].plan == PLAN
    assert OTHER_OWNER not in caplog.text


def test_renew_that_raises_keeps_the_entry_for_the_next_round(
    store, monkeypatch, caplog
):
    caplog.set_level(logging.WARNING, logger=LOGGER_NAME)
    assert plan_lease.acquire(PLAN) is True

    def boom(lease, ttl):
        raise RuntimeError("renew failed")

    monkeypatch.setattr(store, "renew", boom)
    plan_lease.renew_round()
    assert PLAN in plan_lease._held
    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert warnings[0].error_type == "RuntimeError"


def test_lease_released_during_a_renew_round_is_not_put_back(
    store, monkeypatch, caplog
):
    caplog.set_level(logging.ERROR, logger=LOGGER_NAME)
    assert plan_lease.acquire(PLAN) is True
    real_renew = store.renew

    def renew_after_release(lease, ttl):
        plan_lease.release(PLAN)
        return real_renew(lease, ttl)

    monkeypatch.setattr(store, "renew", renew_after_release)
    plan_lease.renew_round()
    assert PLAN not in plan_lease._held
    assert _records(caplog, logging.ERROR) == []


# -- ttl_seconds ---------------------------------------------------------------


def test_ttl_is_sixty_seconds_when_unset(monkeypatch):
    monkeypatch.delenv(TTL_ENV, raising=False)
    assert plan_lease.ttl_seconds() == 60


@pytest.mark.parametrize("raw", ["15", "60", "600"])
def test_ttl_accepts_the_inclusive_range(monkeypatch, raw):
    monkeypatch.setenv(TTL_ENV, raw)
    assert plan_lease.ttl_seconds() == int(raw)


@pytest.mark.parametrize("raw", ["14", "601", "-1", "abc", "1.5", ""])
def test_ttl_falls_back_to_sixty_with_one_warning_naming_the_setting(
    monkeypatch, caplog, raw
):
    caplog.set_level(logging.WARNING, logger=LOGGER_NAME)
    monkeypatch.setenv(TTL_ENV, raw)
    assert plan_lease.ttl_seconds() == 60
    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert TTL_ENV in warnings[0].getMessage()
    if raw:
        assert raw not in warnings[0].getMessage()
