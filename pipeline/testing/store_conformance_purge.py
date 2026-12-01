"""The ``purge_namespace`` cases of the published record-store contract (ADR 0009).

Purge is the one operation that deletes a whole namespace, so its cases live
here, beside the suite, rather than in ``store_conformance`` itself, which sits
at the 1000-line gate. ``store_conformance`` imports this module as its last
statement and so re-exports these cases: a store that star-imports the suite
runs them, exactly as it runs the rest.

A store *serves purge* in a foreign namespace when it declares the manifest kind
as served there (``record_store_serves_other``), the same anchor the transaction
cases use. Every other store must refuse a foreign namespace with
``UnknownNamespaceError``, and the cases below check that instead.

Imported through ``pipeline.testing.store_conformance``, never on its own.
"""

import pytest

from pipeline.store_purge import (
    DefaultNamespacePurgeError,
    empty_purge_result,
)
from pipeline.store_records import (
    DEFAULT_NAMESPACE,
    InvalidRecordKeyError,
    UnknownNamespaceError,
)
from pipeline.testing.store_conformance import (
    DECISION,
    FOREIGN,
    JOURNAL_RECORD,
    KIND_IDS,
    KINDS,
    M1,
    M2,
    OTHER_DECISION,
    OTHER_JOURNAL_RECORD,
    OTHER_PLAN,
    OTHER_STORY,
    PLAN,
    STORY,
    covers,
)

#: A second foreign namespace, so a purge of one can be seen not to touch another.
SECOND_FOREIGN = 'acme'
#: Namespaces the validator refuses: traversal, spaces, upper case, digit first,
#: empty and over-long (the namespace regex allows up to 64 characters).
_MALFORMED_NAMESPACES = ('../escape', 'Bad NS', 'Acme', '1acme', '', 'a' * 65)
_AUDIT_BODY = {'event': 'dispatched'}


def _serves_purge(backend):
    """Whether the store serves purge in a foreign namespace."""
    return 'manifest' in backend.serves_other


# -- refusals: every store ---------------------------------------------------


@covers('purge_namespace')
def test_purging_the_default_namespace_is_refused(backend):
    backend.store.put_manifest(DEFAULT_NAMESPACE, PLAN, M1)

    with pytest.raises(DefaultNamespacePurgeError):
        backend.store.purge_namespace(DEFAULT_NAMESPACE)

    assert backend.store.get_manifest(DEFAULT_NAMESPACE, PLAN) == M1


@covers('purge_namespace')
def test_the_default_refusal_is_not_an_invalid_key_error(backend):
    with pytest.raises(DefaultNamespacePurgeError) as refused:
        backend.store.purge_namespace(DEFAULT_NAMESPACE)

    assert not isinstance(refused.value, InvalidRecordKeyError)


@covers('purge_namespace')
@pytest.mark.parametrize('namespace', _MALFORMED_NAMESPACES)
def test_a_malformed_namespace_is_refused_and_nothing_is_purged(backend, namespace):
    backend.store.put_manifest(DEFAULT_NAMESPACE, PLAN, M1)

    with pytest.raises(InvalidRecordKeyError):
        backend.store.purge_namespace(namespace)

    assert backend.store.get_manifest(DEFAULT_NAMESPACE, PLAN) == M1


@covers('purge_namespace')
def test_a_foreign_namespace_the_store_does_not_serve_is_refused(backend):
    if _serves_purge(backend):
        return  # the served-namespace cases below cover this store
    backend.store.put_manifest(DEFAULT_NAMESPACE, PLAN, M1)

    with pytest.raises(UnknownNamespaceError):
        backend.store.purge_namespace(FOREIGN)

    assert backend.store.get_manifest(DEFAULT_NAMESPACE, PLAN) == M1


# -- served namespaces ---------------------------------------------------------


def _check_purge_deletes_kind(store, kind):
    """Seed one record of ``kind`` in ``FOREIGN``, purge it, and count it once."""
    kind.write(store, FOREIGN, kind.first)

    result = store.purge_namespace(FOREIGN)

    assert kind.read(store, FOREIGN) == kind.empty
    assert result['deleted'][kind.name] == 1


@covers('purge_namespace')
@pytest.mark.parametrize('kind', KINDS, ids=KIND_IDS)
def test_purge_deletes_the_records_of_each_kind_it_serves(backend, kind):
    if kind.name not in backend.serves_other:
        with pytest.raises(UnknownNamespaceError):
            kind.write(backend.store, FOREIGN, kind.first)
        return
    if not _serves_purge(backend):
        return  # refused as a whole; see the refusal cases above
    _check_purge_deletes_kind(backend.store, kind)


@covers('purge_namespace')
@pytest.mark.parametrize('kind', KINDS, ids=KIND_IDS)
def test_purge_leaves_another_namespace_with_the_same_plan_untouched(backend, kind):
    if not _serves_purge(backend) or kind.name not in backend.serves_other:
        return  # nothing to seed in a second namespace for this store
    kind.write(backend.store, SECOND_FOREIGN, kind.first)
    kind.write(backend.store, FOREIGN, kind.first)
    before = kind.read(backend.store, SECOND_FOREIGN)
    assert before != kind.empty

    backend.store.purge_namespace(FOREIGN)

    assert kind.read(backend.store, SECOND_FOREIGN) == before
    assert kind.read(backend.store, FOREIGN) == kind.empty


@covers('purge_namespace')
def test_purge_counts_every_record_it_deletes_exactly(backend):
    if not _serves_purge(backend):
        return
    store = backend.store
    store.put_manifest(FOREIGN, PLAN, M1)
    store.put_manifest(FOREIGN, OTHER_PLAN, M2)
    store.append_decision(FOREIGN, PLAN, DECISION)
    store.append_decision(FOREIGN, PLAN, OTHER_DECISION)
    store.append_journal(FOREIGN, PLAN, STORY, JOURNAL_RECORD)
    store.append_journal(FOREIGN, PLAN, STORY, OTHER_JOURNAL_RECORD)
    store.append_journal(FOREIGN, PLAN, OTHER_STORY, JOURNAL_RECORD)

    result = store.purge_namespace(FOREIGN)

    assert result['deleted']['manifest'] == 2
    assert result['deleted']['decisions'] == 2
    assert result['deleted']['journal'] == 3


@covers('purge_namespace')
def test_purge_result_names_every_kind_and_carries_only_counts(backend):
    if not _serves_purge(backend):
        return
    backend.store.put_manifest(FOREIGN, PLAN, M1)

    result = backend.store.purge_namespace(FOREIGN)

    assert set(result['deleted']) == set(empty_purge_result()['deleted'])
    assert set(result['retained']) == set(empty_purge_result()['retained'])
    assert all(type(count) is int for count in result['deleted'].values())
    assert all(type(count) is int for count in result['retained'].values())


@covers('purge_namespace')
def test_a_repeated_purge_returns_zero_counts_and_no_error(backend):
    if not _serves_purge(backend):
        return
    backend.store.put_manifest(FOREIGN, PLAN, M1)
    backend.store.purge_namespace(FOREIGN)

    second = backend.store.purge_namespace(FOREIGN)

    assert second == empty_purge_result()


@covers('purge_namespace')
def test_purging_a_served_namespace_that_was_never_written_returns_zero_counts(backend):
    if not _serves_purge(backend):
        return

    assert backend.store.purge_namespace(SECOND_FOREIGN) == empty_purge_result()


@covers('purge_namespace')
def test_audit_records_are_kept_and_counted_as_retained(backend):
    if not _serves_purge(backend):
        return
    audit = backend.store.audit_log()
    audit.append(FOREIGN, PLAN, _AUDIT_BODY)
    audit.append(FOREIGN, PLAN, _AUDIT_BODY)
    audit.append(FOREIGN, OTHER_PLAN, _AUDIT_BODY)

    result = backend.store.purge_namespace(FOREIGN)

    assert result['retained']['audit'] == 3
    assert len(audit.read_chain(FOREIGN, PLAN)) == 2
    assert len(audit.read_chain(FOREIGN, OTHER_PLAN)) == 1
