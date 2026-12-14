"""``remove_purged_audit`` on the in-memory store: retention arithmetic and the purge clock.

The shared contract cases grade the removal through the store's public surface,
with the purge clock set to a moment of the test's choosing. These cases pin
what those do not: the twelve-month clamp at a month's end, the UTC date that
decides due-ness, and that a repeat purge keeps the first purge's moment.
"""

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from pipeline import store_memory_purge
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_purge import (
    AUDIT_RETENTION_MONTHS,
    AuditRemovalNotDueError,
    add_calendar_months,
    audit_retention_due,
)

FOREIGN = 'foreign'
PLAN = 'alpha'
AUDIT_BODY = {'event': 'dispatched'}


@pytest.fixture
def purge_clock(monkeypatch):
    """Replace the in-memory store's purge clock; the test sets the moment."""
    moment = {'now': datetime(2026, 1, 1, tzinfo=UTC)}
    monkeypatch.setattr(store_memory_purge, 'utc_now', lambda: moment['now'])

    def set_now(value):
        moment['now'] = value

    return set_now


@pytest.fixture
def store():
    return InMemoryRecordStore()


def _purge_at(store, purge_clock, moment):
    """Append one audit record to ``FOREIGN``, then purge it at ``moment``."""
    store.audit_log().append(FOREIGN, PLAN, AUDIT_BODY)
    purge_clock(moment)
    store.purge_namespace(FOREIGN)


def test_the_retention_period_is_twelve_calendar_months():
    assert AUDIT_RETENTION_MONTHS == 12


@pytest.mark.parametrize(
    ('day', 'months', 'expected'),
    [
        (date(2026, 1, 31), 12, date(2027, 1, 31)),
        (date(2028, 2, 29), 12, date(2029, 2, 28)),
        (date(2026, 1, 31), 1, date(2026, 2, 28)),
        (date(2028, 1, 31), 1, date(2028, 2, 29)),
        (date(2026, 11, 30), 3, date(2027, 2, 28)),
        (date(2026, 12, 15), 1, date(2027, 1, 15)),
    ],
)
def test_adding_calendar_months_clamps_the_day_to_the_months_last_day(day, months, expected):
    assert add_calendar_months(day, months) == expected


def test_retention_due_for_a_leap_day_purge_is_the_last_day_of_february():
    purged_at = datetime(2028, 2, 29, 9, 0, tzinfo=UTC)

    assert audit_retention_due(purged_at) == date(2029, 2, 28)


def test_removal_is_refused_the_day_before_a_january_31_purge_is_due(store, purge_clock):
    _purge_at(store, purge_clock, datetime(2026, 1, 31, 9, 0, tzinfo=UTC))

    with pytest.raises(AuditRemovalNotDueError, match='2027-01-31'):
        store.remove_purged_audit(FOREIGN, datetime(2027, 1, 30, 23, 59, tzinfo=UTC))


def test_removal_is_allowed_on_the_due_date_of_a_january_31_purge(store, purge_clock):
    _purge_at(store, purge_clock, datetime(2026, 1, 31, 9, 0, tzinfo=UTC))

    result = store.remove_purged_audit(FOREIGN, datetime(2027, 1, 31, 0, 0, tzinfo=UTC))

    assert [chain['chain'] for chain in result['chains']] == [PLAN]


def test_removal_is_refused_the_day_before_a_leap_day_purge_is_due(store, purge_clock):
    _purge_at(store, purge_clock, datetime(2028, 2, 29, 9, 0, tzinfo=UTC))

    with pytest.raises(AuditRemovalNotDueError, match='2029-02-28'):
        store.remove_purged_audit(FOREIGN, datetime(2029, 2, 27, 12, 0, tzinfo=UTC))


def test_removal_is_allowed_on_the_clamped_due_date_of_a_leap_day_purge(store, purge_clock):
    _purge_at(store, purge_clock, datetime(2028, 2, 29, 9, 0, tzinfo=UTC))

    result = store.remove_purged_audit(FOREIGN, datetime(2029, 2, 28, 9, 0, tzinfo=UTC))

    assert [chain['chain'] for chain in result['chains']] == [PLAN]


def test_due_date_is_compared_on_the_utc_date_of_now(store, purge_clock):
    _purge_at(store, purge_clock, datetime(2026, 3, 10, 12, 0, tzinfo=UTC))
    # 2027-03-10 04:00 at UTC+05:00 is 2027-03-09 23:00 UTC: not yet due.
    early = timezone(timedelta(hours=5))

    with pytest.raises(AuditRemovalNotDueError):
        store.remove_purged_audit(FOREIGN, datetime(2027, 3, 10, 4, 0, tzinfo=early))


def test_a_repeat_purge_keeps_the_first_purge_moment(store, purge_clock):
    _purge_at(store, purge_clock, datetime(2026, 3, 10, 12, 0, tzinfo=UTC))
    purge_clock(datetime(2026, 9, 1, 12, 0, tzinfo=UTC))
    store.purge_namespace(FOREIGN)

    with pytest.raises(AuditRemovalNotDueError, match='2027-03-10'):
        store.remove_purged_audit(FOREIGN, datetime(2027, 3, 9, 12, 0, tzinfo=UTC))
    result = store.remove_purged_audit(FOREIGN, datetime(2027, 3, 10, 12, 0, tzinfo=UTC))

    assert [chain['chain'] for chain in result['chains']] == [PLAN]
