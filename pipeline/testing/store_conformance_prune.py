"""The ``prune_namespace`` cases of the published record-store contract (ADR 0009, decision 7).

A prune deletes the rows of one kind that are strictly older than a cutoff the
caller passes. The cases here grade the refusals every store makes, the
boundary of the cutoff, the isolation of plans and namespaces, the outbox rule
and the per-call limit. Like the purge cases they live beside the suite and are
re-exported by ``store_conformance``.

Imported through ``pipeline.testing.store_conformance``, never on its own.
"""

from datetime import UTC, datetime

import pytest

from pipeline.store_prune import (
    AuditPruneRefusedError,
    NaiveCutoffError,
    UnknownPruneKindError,
)
from pipeline.store_records import (
    DEFAULT_NAMESPACE,
    LEGACY_OUTBOX_CHANNEL,
    InvalidRecordKeyError,
    UnknownNamespaceError,
)
from pipeline.testing.store_conformance import (
    FOREIGN,
    JOURNAL_RECORD,
    NOTIFICATION,
    OTHER_PLAN,
    PLAN,
    STORY,
    USAGE,
    covers,
)

CUTOFF = datetime(2026, 11, 10, 9, 0, 0, tzinfo=UTC)
#: Exactly the cutoff: a row this old stays.
AT_CUTOFF = '2026-11-10T09:00:00+00:00'
#: One microsecond before the cutoff: a row this old goes.
ONE_MICROSECOND_OLDER = '2026-11-10T08:59:59.999999+00:00'
NEWER = '2026-11-10T09:30:00+00:00'


def _write_notification(store, namespace, plan, ts):
    store.append_notification(namespace, plan, dict(NOTIFICATION, ts=ts))


def _read_notifications(store, namespace, plan):
    return [record['ts'] for record in store.get_notification_history(namespace, plan)[0]]


def _write_usage(store, namespace, plan, ts):
    store.append_usage(namespace, plan, dict(USAGE, plan=plan, ts=ts))


def _read_usage(store, namespace, plan):
    return [record['ts'] for record in store.get_usage(namespace, plan)]


def _write_journal(store, namespace, plan, ts):
    store.append_journal(namespace, plan, STORY, dict(JOURNAL_RECORD, ts=ts))


def _read_journal(store, namespace, plan):
    return [record['ts'] for record in store.get_journal(namespace, plan, STORY)]


#: For each prunable kind: how to write a row stamped ``ts`` and how to read the
#: stamps back, in the order the store holds them.
_ROWS = {
    'notifications': (_write_notification, _read_notifications),
    'usage': (_write_usage, _read_usage),
    'journal': (_write_journal, _read_journal),
}
PRUNABLE = tuple(_ROWS)
#: The store-kind name each prunable kind is served under (``record_store_serves_other``).
_SERVED_AS = {'notifications': 'notification', 'usage': 'usage', 'journal': 'journal'}


def _served_in_a_foreign_namespace(backend, kind):
    return _SERVED_AS[kind] in backend.serves_other


# -- refusals: every store ---------------------------------------------------


@covers('prune_namespace')
def test_pruning_the_audit_kind_is_refused(backend):
    with pytest.raises(AuditPruneRefusedError):
        backend.store.prune_namespace(DEFAULT_NAMESPACE, 'audit', CUTOFF)


@covers('prune_namespace')
@pytest.mark.parametrize('kind', ['manifest', 'settings', 'Notifications', ''])
def test_pruning_a_kind_it_does_not_name_is_refused(backend, kind):
    with pytest.raises(UnknownPruneKindError):
        backend.store.prune_namespace(DEFAULT_NAMESPACE, kind, CUTOFF)


@covers('prune_namespace')
@pytest.mark.parametrize('kind', PRUNABLE)
def test_a_naive_cutoff_is_refused(backend, kind):
    with pytest.raises(NaiveCutoffError):
        backend.store.prune_namespace(DEFAULT_NAMESPACE, kind, datetime(2026, 11, 10, 9, 0))


@covers('prune_namespace')
def test_a_malformed_namespace_is_refused(backend):
    with pytest.raises(InvalidRecordKeyError):
        backend.store.prune_namespace('Bad NS', 'usage', CUTOFF)


@covers('prune_namespace')
@pytest.mark.parametrize('limit', [0, -1, True, 1.5])
def test_a_limit_that_is_not_a_positive_integer_is_refused(backend, limit):
    with pytest.raises(ValueError):
        backend.store.prune_namespace(DEFAULT_NAMESPACE, 'usage', CUTOFF, limit=limit)


@covers('prune_namespace')
def test_a_refused_prune_deletes_nothing(backend):
    _write_usage(backend.store, DEFAULT_NAMESPACE, PLAN, ONE_MICROSECOND_OLDER)

    with pytest.raises(NaiveCutoffError):
        backend.store.prune_namespace(DEFAULT_NAMESPACE, 'usage', datetime(2026, 11, 10, 9, 0))

    assert _read_usage(backend.store, DEFAULT_NAMESPACE, PLAN) == [ONE_MICROSECOND_OLDER]


# -- the cutoff ------------------------------------------------------------------


@covers('prune_namespace')
@pytest.mark.parametrize('kind', PRUNABLE)
def test_a_row_at_the_cutoff_stays_and_one_microsecond_older_is_removed(backend, kind):
    write, read = _ROWS[kind]
    write(backend.store, DEFAULT_NAMESPACE, PLAN, AT_CUTOFF)
    write(backend.store, DEFAULT_NAMESPACE, PLAN, ONE_MICROSECOND_OLDER)
    write(backend.store, DEFAULT_NAMESPACE, PLAN, NEWER)

    removed = backend.store.prune_namespace(DEFAULT_NAMESPACE, kind, CUTOFF)

    assert removed == 1
    assert read(backend.store, DEFAULT_NAMESPACE, PLAN) == [AT_CUTOFF, NEWER]


# -- isolation -------------------------------------------------------------------


@covers('prune_namespace')
@pytest.mark.parametrize('kind', PRUNABLE)
def test_a_prune_reaches_every_plan_of_the_namespace_and_keeps_its_newer_rows(backend, kind):
    write, read = _ROWS[kind]
    write(backend.store, DEFAULT_NAMESPACE, PLAN, ONE_MICROSECOND_OLDER)
    write(backend.store, DEFAULT_NAMESPACE, PLAN, NEWER)
    write(backend.store, DEFAULT_NAMESPACE, OTHER_PLAN, ONE_MICROSECOND_OLDER)
    write(backend.store, DEFAULT_NAMESPACE, OTHER_PLAN, NEWER)

    assert backend.store.prune_namespace(DEFAULT_NAMESPACE, kind, CUTOFF) == 2

    assert read(backend.store, DEFAULT_NAMESPACE, PLAN) == [NEWER]
    assert read(backend.store, DEFAULT_NAMESPACE, OTHER_PLAN) == [NEWER]


@covers('prune_namespace')
@pytest.mark.parametrize('kind', PRUNABLE)
def test_a_foreign_namespace_the_store_does_not_serve_is_refused(backend, kind):
    if _served_in_a_foreign_namespace(backend, kind):
        return  # a store that serves the kind in a foreign namespace is graded below
    with pytest.raises(UnknownNamespaceError):
        backend.store.prune_namespace(FOREIGN, kind, CUTOFF)


@covers('prune_namespace')
@pytest.mark.parametrize('kind', PRUNABLE)
def test_a_prune_of_a_foreign_namespace_leaves_the_default_namespace_untouched(backend, kind):
    write, read = _ROWS[kind]
    write(backend.store, DEFAULT_NAMESPACE, PLAN, ONE_MICROSECOND_OLDER)
    if not _served_in_a_foreign_namespace(backend, kind):
        return  # refused as a whole; see the refusal case above
    write(backend.store, FOREIGN, PLAN, ONE_MICROSECOND_OLDER)

    assert backend.store.prune_namespace(FOREIGN, kind, CUTOFF) == 1

    assert read(backend.store, DEFAULT_NAMESPACE, PLAN) == [ONE_MICROSECOND_OLDER]
    assert read(backend.store, FOREIGN, PLAN) == []


# -- the outbox: a queued entry is undelivered, so it is never pruned --------------


@covers('prune_namespace')
def test_an_undelivered_outbox_entry_is_never_pruned_whatever_its_age(backend):
    backend.store.append_outbox(
        DEFAULT_NAMESPACE, PLAN, LEGACY_OUTBOX_CHANNEL,
        {'ts': ONE_MICROSECOND_OLDER, 'event': 'pending'},
    )

    assert backend.store.prune_namespace(DEFAULT_NAMESPACE, 'outbox', CUTOFF) == 0

    queued = backend.store.read_outbox(DEFAULT_NAMESPACE, PLAN, LEGACY_OUTBOX_CHANNEL)
    assert [entry['record']['event'] for entry in queued] == ['pending']


# -- repeat and bounded work -------------------------------------------------------


@covers('prune_namespace')
@pytest.mark.parametrize('kind', PRUNABLE)
def test_a_limit_bounds_one_call_and_a_repeat_finishes_the_rest(backend, kind):
    write, read = _ROWS[kind]
    write(backend.store, DEFAULT_NAMESPACE, PLAN, ONE_MICROSECOND_OLDER)
    write(backend.store, DEFAULT_NAMESPACE, PLAN, ONE_MICROSECOND_OLDER)
    write(backend.store, DEFAULT_NAMESPACE, PLAN, ONE_MICROSECOND_OLDER)

    assert backend.store.prune_namespace(DEFAULT_NAMESPACE, kind, CUTOFF, limit=2) == 2
    assert backend.store.prune_namespace(DEFAULT_NAMESPACE, kind, CUTOFF, limit=2) == 1
    assert backend.store.prune_namespace(DEFAULT_NAMESPACE, kind, CUTOFF, limit=2) == 0
    assert read(backend.store, DEFAULT_NAMESPACE, PLAN) == []
