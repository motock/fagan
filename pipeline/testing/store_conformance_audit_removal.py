"""The ``remove_purged_audit`` cases of the published record-store contract (ADR 0015, decision 7).

Removing a purged namespace's audit chains is the one operation that deletes
audit records, so its cases live here, beside the suite, rather than in
``store_conformance`` itself, which sits at the 1000-line gate.
``store_conformance`` imports this module as its last statement and so re-exports
these cases: a store that star-imports the suite runs them, exactly as it runs
the rest.

A store *serves removal* in a foreign namespace when it declares the manifest
kind as served there (``record_store_serves_other``), the same anchor the purge
cases use. Every other store must refuse a foreign namespace with
``UnknownNamespaceError``, and the cases below check that instead.

The cases need the store to record when it purged a namespace, so they set that
moment through the optional ``purge_clock`` fixture:

* ``purge_clock`` -- optional. Its value is ``set_now(moment)``: calling it with
  a timezone-aware ``datetime`` sets the moment the store's next
  ``purge_namespace`` records as the purge time. A backend whose clock cannot be
  set this way provides this fixture in its conftest; a backend that does not
  provide it is graded against the in-memory store's clock, which the cases
  replace with ``monkeypatch``. An external store that serves removal and does
  not provide ``purge_clock`` runs against the wrong clock and fails these cases.

Imported through ``pipeline.testing.store_conformance``, never on its own.
"""

from datetime import UTC, datetime

import pytest

from pipeline import store_memory_purge
from pipeline.audit_chain import verify_entries
from pipeline.store_prune import NaiveCutoffError
from pipeline.store_purge import (
    AuditRemovalNotDueError,
    AuditRemovalNotPurgedError,
    DefaultNamespacePurgeError,
)
from pipeline.store_records import (
    DEFAULT_NAMESPACE,
    InvalidRecordKeyError,
    UnknownNamespaceError,
)
from pipeline.testing.store_conformance import (
    FOREIGN,
    OTHER_PLAN,
    PLAN,
    covers,
)
from pipeline.testing.store_conformance_purge import SECOND_FOREIGN

#: The moment the cases purge at. The retention period ends twelve months later.
PURGED_AT = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
#: Purge date plus twelve calendar months: the first moment removal is allowed.
RETENTION_END = datetime(2027, 3, 10, 12, 0, tzinfo=UTC)
#: One day before the retention period ends: removal is still refused.
ONE_DAY_BEFORE_RETENTION_END = datetime(2027, 3, 9, 12, 0, tzinfo=UTC)
#: Namespaces the validator refuses; the same set the purge cases refuse.
_MALFORMED_NAMESPACES = ('../escape', 'Bad NS', 'Acme', '1acme', '', 'a' * 65)
_AUDIT_BODY = {'event': 'dispatched'}


def _serves_removal(backend):
    """Whether the store serves a foreign namespace's audit removal."""
    return 'manifest' in backend.serves_other


def _set_purge_clock(request):
    """Return ``set_now`` for the store's purge clock; see the module docstring."""
    try:
        return request.getfixturevalue('purge_clock')
    except pytest.FixtureLookupError:
        return _memory_purge_clock(request.getfixturevalue('monkeypatch'))


def _memory_purge_clock(monkeypatch):
    """Replace the in-memory store's purge clock and return its setter."""
    moment = {'now': PURGED_AT}
    monkeypatch.setattr(store_memory_purge, 'utc_now', lambda: moment['now'])

    def set_now(value):
        moment['now'] = value

    return set_now


def _seed_and_purge(backend, request):
    """Purge ``FOREIGN`` at ``PURGED_AT`` after appending two chains of audit."""
    audit = backend.store.audit_log()
    audit.append(FOREIGN, PLAN, _AUDIT_BODY)
    audit.append(FOREIGN, PLAN, _AUDIT_BODY)
    audit.append(FOREIGN, OTHER_PLAN, _AUDIT_BODY)
    _set_purge_clock(request)(PURGED_AT)
    backend.store.purge_namespace(FOREIGN)


# -- refusals: every store -----------------------------------------------------


@covers('remove_purged_audit')
def test_removing_the_audit_of_the_default_namespace_is_refused(backend):
    if _serves_removal(backend):
        backend.store.audit_log().append(DEFAULT_NAMESPACE, PLAN, _AUDIT_BODY)

    with pytest.raises(DefaultNamespacePurgeError):
        backend.store.remove_purged_audit(DEFAULT_NAMESPACE, RETENTION_END)

    if _serves_removal(backend):
        assert len(backend.store.audit_log().read_chain(DEFAULT_NAMESPACE, PLAN)) == 1


@covers('remove_purged_audit')
@pytest.mark.parametrize('namespace', _MALFORMED_NAMESPACES)
def test_a_malformed_namespace_is_refused_and_nothing_is_removed(backend, namespace):
    if _serves_removal(backend):
        backend.store.audit_log().append(DEFAULT_NAMESPACE, PLAN, _AUDIT_BODY)

    with pytest.raises(InvalidRecordKeyError):
        backend.store.remove_purged_audit(namespace, RETENTION_END)

    if _serves_removal(backend):
        assert len(backend.store.audit_log().read_chain(DEFAULT_NAMESPACE, PLAN)) == 1


@covers('remove_purged_audit')
def test_a_foreign_namespace_the_store_does_not_serve_is_refused(backend):
    if _serves_removal(backend):
        return  # the served-namespace cases below cover this store

    with pytest.raises(UnknownNamespaceError):
        backend.store.remove_purged_audit(FOREIGN, RETENTION_END)


# -- served namespaces ---------------------------------------------------------


@covers('remove_purged_audit', 'purge_namespace')
def test_a_namespace_never_purged_is_refused_and_keeps_its_audit(backend, request):
    if not _serves_removal(backend):
        return
    audit = backend.store.audit_log()
    audit.append(FOREIGN, PLAN, _AUDIT_BODY)

    with pytest.raises(AuditRemovalNotPurgedError):
        backend.store.remove_purged_audit(FOREIGN, RETENTION_END)

    assert len(audit.read_chain(FOREIGN, PLAN)) == 1


@covers('remove_purged_audit', 'purge_namespace')
def test_a_purged_namespace_not_yet_due_is_refused_with_its_due_date(backend, request):
    if not _serves_removal(backend):
        return
    _seed_and_purge(backend, request)

    with pytest.raises(AuditRemovalNotDueError, match='2027-03-10'):
        backend.store.remove_purged_audit(FOREIGN, ONE_DAY_BEFORE_RETENTION_END)

    assert len(backend.store.audit_log().read_chain(FOREIGN, PLAN)) == 2


@covers('remove_purged_audit', 'purge_namespace')
def test_removal_at_twelve_months_after_the_purge_removes_every_chain(backend, request):
    if not _serves_removal(backend):
        return
    _seed_and_purge(backend, request)
    audit = backend.store.audit_log()

    backend.store.remove_purged_audit(FOREIGN, RETENTION_END)

    assert audit.read_chain(FOREIGN, PLAN) == []
    assert audit.read_chain(FOREIGN, OTHER_PLAN) == []
    assert audit.list_chains(FOREIGN) == []


@covers('remove_purged_audit', 'purge_namespace')
def test_removal_reports_each_chains_count_and_bounds_before_removing(backend, request):
    if not _serves_removal(backend):
        return
    _seed_and_purge(backend, request)
    audit = backend.store.audit_log()
    plan_chain = audit.read_chain(FOREIGN, PLAN)
    other_chain = audit.read_chain(FOREIGN, OTHER_PLAN)

    result = backend.store.remove_purged_audit(FOREIGN, RETENTION_END)

    assert result == {
        'chains': [
            {
                'chain': PLAN,
                'count': 2,
                'first_seq': plan_chain[0]['seq'],
                'last_seq': plan_chain[-1]['seq'],
                'last_hash': plan_chain[-1]['hash'],
            },
            {
                'chain': OTHER_PLAN,
                'count': 1,
                'first_seq': other_chain[0]['seq'],
                'last_seq': other_chain[-1]['seq'],
                'last_hash': other_chain[-1]['hash'],
            },
        ],
    }


@covers('remove_purged_audit', 'purge_namespace')
def test_removal_leaves_another_namespace_untouched_and_verifiable(backend, request):
    if not _serves_removal(backend):
        return
    audit = backend.store.audit_log()
    audit.append(SECOND_FOREIGN, PLAN, _AUDIT_BODY)
    audit.append(SECOND_FOREIGN, PLAN, _AUDIT_BODY)
    _seed_and_purge(backend, request)

    backend.store.remove_purged_audit(FOREIGN, RETENTION_END)

    kept = audit.read_chain(SECOND_FOREIGN, PLAN)
    assert len(kept) == 2
    assert verify_entries(kept) is None


@covers('remove_purged_audit', 'purge_namespace')
def test_a_repeated_removal_returns_no_chains(backend, request):
    if not _serves_removal(backend):
        return
    _seed_and_purge(backend, request)
    backend.store.remove_purged_audit(FOREIGN, RETENTION_END)

    assert backend.store.remove_purged_audit(FOREIGN, RETENTION_END) == {'chains': []}


@covers('remove_purged_audit')
def test_a_naive_now_is_refused_and_removes_nothing(backend, request):
    naive = datetime(2027, 3, 10, 12, 0)
    if _serves_removal(backend):
        _seed_and_purge(backend, request)

    with pytest.raises(NaiveCutoffError):
        backend.store.remove_purged_audit(FOREIGN, naive)

    if _serves_removal(backend):
        assert len(backend.store.audit_log().read_chain(FOREIGN, PLAN)) == 2
