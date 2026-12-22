"""The published lease suite (lease store seam, ``pipeline/leases.py``).

An out-of-tree lease store package runs this suite as part of its conformance
gate. The package's conftest supplies ``lease_store_factory``: a callable that
takes ``clock`` (a zero-argument callable returning seconds as a float) and
returns a fresh, empty store that reads time only through that clock.

Each test declares the protocol names it exercises with ``@covers``;
``test_lease_every_protocol_method_is_covered`` asserts that the declarations
cover every lease method, and
``test_lease_every_covered_name_is_a_lease_method`` asserts that no declaration
names anything else.

This module must stay importable without the repo's ``tests/`` tree and without
loading ``pipeline.server``.
"""

import math

import pytest

from pipeline.leases import LEASE_METHODS, LeaseError

#: Protocol names declared exercised by at least one test in this suite.
COVERED: set[str] = set()

START = 1000.0
TTL = 60.0


def covers(*names):
    """Declare that the decorated test exercises the named Protocol methods."""

    def mark(test):
        COVERED.update(names)
        return test

    return mark


class ManualClock:
    """A clock the test moves by hand. Calling it returns the current instant."""

    def __init__(self, now: float = START) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def set(self, now: float) -> None:
        self.now = now


def _fresh(lease_store_factory):
    """Return a store on a fresh clock, with the clock it reads."""
    clock = ManualClock()
    return lease_store_factory(clock), clock


# -- grants and refusals ------------------------------------------------------


@covers('acquire')
def test_lease_first_grant_has_token_one(lease_store_factory):
    store, _clock = _fresh(lease_store_factory)
    lease = store.acquire('job', 'alice', TTL)
    assert lease is not None
    assert lease.token == 1
    assert lease.owner == 'alice'
    assert lease.expires_at == START + TTL


@covers('acquire')
def test_lease_held_name_refuses_another_owner(lease_store_factory):
    store, _clock = _fresh(lease_store_factory)
    store.acquire('job', 'alice', TTL)
    assert store.acquire('job', 'bob', TTL) is None


@covers('acquire')
def test_lease_held_name_refuses_the_same_owner(lease_store_factory):
    store, _clock = _fresh(lease_store_factory)
    store.acquire('job', 'alice', TTL)
    assert store.acquire('job', 'alice', TTL) is None


@covers('acquire', 'read')
def test_lease_expiry_instant_is_expired_and_one_tick_before_is_held(lease_store_factory):
    store, clock = _fresh(lease_store_factory)
    store.acquire('job', 'alice', TTL)
    clock.set(START + TTL - 0.001)
    assert store.acquire('job', 'bob', TTL) is None
    clock.set(START + TTL)
    taken = store.acquire('job', 'bob', TTL)
    assert taken is not None
    assert taken.owner == 'bob'


@covers('acquire')
def test_lease_takeover_after_expiry_gets_a_greater_token(lease_store_factory):
    store, clock = _fresh(lease_store_factory)
    first = store.acquire('job', 'alice', TTL)
    clock.set(START + TTL + 1)
    second = store.acquire('job', 'bob', TTL)
    assert second is not None
    assert second.token > first.token


# -- renew --------------------------------------------------------------------


@covers('renew', 'read')
def test_lease_renew_keeps_the_token_and_moves_the_expiry(lease_store_factory):
    store, clock = _fresh(lease_store_factory)
    lease = store.acquire('job', 'alice', TTL)
    clock.set(START + 30)
    renewed = store.renew(lease, TTL)
    assert renewed is not None
    assert renewed.token == lease.token
    assert renewed.expires_at == START + 30 + TTL
    assert store.read('job') == renewed


@covers('renew', 'acquire')
def test_lease_renew_after_takeover_returns_none(lease_store_factory):
    store, clock = _fresh(lease_store_factory)
    old = store.acquire('job', 'alice', TTL)
    clock.set(START + TTL + 1)
    store.acquire('job', 'bob', TTL)
    assert store.renew(old, TTL) is None


@covers('renew')
def test_lease_renew_of_an_expired_untaken_lease_returns_the_lease(lease_store_factory):
    store, clock = _fresh(lease_store_factory)
    lease = store.acquire('job', 'alice', TTL)
    clock.set(START + TTL + 500)
    renewed = store.renew(lease, TTL)
    assert renewed is not None
    assert renewed.token == lease.token
    assert renewed.owner == 'alice'
    assert renewed.expires_at == START + TTL + 500 + TTL


# -- release ------------------------------------------------------------------


@covers('release', 'read')
def test_lease_release_frees_the_name_and_returns_true(lease_store_factory):
    store, _clock = _fresh(lease_store_factory)
    lease = store.acquire('job', 'alice', TTL)
    assert store.release(lease) is True
    assert store.read('job') is None
    assert store.acquire('job', 'bob', TTL) is not None


@covers('release', 'acquire')
def test_lease_release_with_a_stale_token_returns_false_and_frees_nothing(lease_store_factory):
    store, clock = _fresh(lease_store_factory)
    old = store.acquire('job', 'alice', TTL)
    clock.set(START + TTL + 1)
    current = store.acquire('job', 'bob', TTL)
    assert store.release(old) is False
    assert store.read('job') == current


@covers('release', 'acquire')
def test_lease_acquire_after_release_gets_a_greater_token(lease_store_factory):
    store, _clock = _fresh(lease_store_factory)
    first = store.acquire('job', 'alice', TTL)
    store.release(first)
    second = store.acquire('job', 'alice', TTL)
    assert second is not None
    assert second.token > first.token


# -- read ---------------------------------------------------------------------


@covers('read')
def test_lease_read_returns_the_current_holder(lease_store_factory):
    store, _clock = _fresh(lease_store_factory)
    lease = store.acquire('job', 'alice', TTL)
    assert store.read('job') == lease


@covers('read')
def test_lease_read_returns_none_when_never_held(lease_store_factory):
    store, _clock = _fresh(lease_store_factory)
    assert store.read('job') is None


@covers('read')
def test_lease_read_returns_none_once_expired(lease_store_factory):
    store, clock = _fresh(lease_store_factory)
    store.acquire('job', 'alice', TTL)
    clock.set(START + TTL)
    assert store.read('job') is None


@covers('acquire', 'read')
def test_lease_two_names_are_independent(lease_store_factory):
    store, _clock = _fresh(lease_store_factory)
    a = store.acquire('alpha', 'alice', TTL)
    b = store.acquire('beta', 'alice', TTL)
    assert a is not None and b is not None
    assert store.read('alpha') == a
    assert store.read('beta') == b


# -- validation: refused before any state is read or changed -----------------

INVALID_NAMES = ['', 'Job', '_job', '-job', '.job', 'a b', 'a\n', '/job', 'a' * 201]
INVALID_OWNERS = ['', 'x' * 201, 'café', 'a\tb', 'a\n', 'a\x7f']
INVALID_TTLS = [0, 0.999, -1, 86400.001, math.nan, math.inf, -math.inf, True, False, '60', None]


@covers('acquire')
@pytest.mark.parametrize('name', INVALID_NAMES)
def test_lease_invalid_name_is_refused_and_changes_nothing(lease_store_factory, name):
    store, _clock = _fresh(lease_store_factory)
    with pytest.raises(LeaseError):
        store.acquire(name, 'alice', TTL)
    assert store.acquire('job', 'alice', TTL).token == 1


@covers('acquire')
@pytest.mark.parametrize('owner', INVALID_OWNERS)
def test_lease_invalid_owner_is_refused_and_changes_nothing(lease_store_factory, owner):
    store, _clock = _fresh(lease_store_factory)
    with pytest.raises(LeaseError):
        store.acquire('job', owner, TTL)
    assert store.acquire('job', 'alice', TTL).token == 1


@covers('acquire')
@pytest.mark.parametrize('ttl', INVALID_TTLS)
def test_lease_invalid_ttl_is_refused_and_changes_nothing(lease_store_factory, ttl):
    store, _clock = _fresh(lease_store_factory)
    with pytest.raises(LeaseError):
        store.acquire('job', 'alice', ttl)
    assert store.acquire('job', 'alice', TTL).token == 1


@covers('acquire')
@pytest.mark.parametrize('ttl', [1, 86400])
def test_lease_ttl_bounds_are_accepted(lease_store_factory, ttl):
    store, _clock = _fresh(lease_store_factory)
    assert store.acquire('job', 'alice', ttl) is not None


@covers('acquire')
@pytest.mark.parametrize('name', ['a', 'a' * 200, 'ci/build.x-1_y'])
def test_lease_name_bounds_are_accepted(lease_store_factory, name):
    store, _clock = _fresh(lease_store_factory)
    assert store.acquire(name, 'alice', TTL) is not None


@covers('acquire')
def test_lease_owner_of_200_printable_characters_is_accepted(lease_store_factory):
    store, _clock = _fresh(lease_store_factory)
    assert store.acquire('job', 'x' * 200, TTL) is not None


# -- shape --------------------------------------------------------------------


def test_lease_shared_is_a_bool(lease_store_factory):
    store, _clock = _fresh(lease_store_factory)
    assert isinstance(store.shared, bool)


# -- completeness -------------------------------------------------------------


def test_lease_every_protocol_method_is_covered():
    """Every lease Protocol method is declared by a test in this suite."""
    assert sorted(set(LEASE_METHODS) - COVERED) == []


def test_lease_every_covered_name_is_a_lease_method():
    """A declaration naming anything else is a typo, not coverage."""
    assert sorted(COVERED - set(LEASE_METHODS)) == []
