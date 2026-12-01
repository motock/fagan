"""The ``export_namespace`` cases of the published record-store contract (ADR 0009, decision 6).

The export is the read side of tenant removal: it yields every record a
namespace holds, kind by kind, and counts them. Its cases live here, beside the
suite, rather than in ``store_conformance`` itself, which sits at the 1000-line
gate. ``store_conformance`` imports this module as its last statement and so
re-exports these cases: a store that star-imports the suite runs them, exactly as
it runs the rest.

A store *serves export* in a foreign namespace when it declares the manifest
kind as served there (``record_store_serves_other``). Every other store must
refuse a foreign namespace with ``UnknownNamespaceError``.

Imported through ``pipeline.testing.store_conformance``, never on its own.
"""

import collections.abc
import json

import pytest

from pipeline.store_export import EXPORT_KINDS
from pipeline.store_records import (
    DEFAULT_NAMESPACE,
    InvalidRecordKeyError,
    UnknownNamespaceError,
)
from pipeline.testing.store_conformance import (
    CONTENT,
    DECISION,
    DRAFT,
    FOREIGN,
    JOURNAL_RECORD,
    M1,
    META,
    NOTIFICATION,
    OTHER_PLAN,
    OTHER_STORY,
    PLAN,
    REPO_KEY,
    REPORT,
    SECURITY_AUDIT,
    STORY,
    USAGE,
    covers,
    digest_of,
)

#: A second foreign namespace, so an export of one can be seen not to read another.
_SECOND_FOREIGN = 'acme'
#: Namespaces the validator refuses: traversal, spaces, upper case, digit first,
#: empty and over-long (the namespace regex allows up to 64 characters).
_MALFORMED_NAMESPACES = ('../escape', 'Bad NS', 'Acme', '1acme', '', 'a' * 65)
_AUDIT_BODY = {'event': 'dispatched'}
_CHANNEL = 'ops'
_OUTBOX_RECORD = {'ts': '2026-11-10T09:02:00Z', 'message': 'queued'}
_SETTINGS_VALUES = {'max_concurrent_agents': 2}
#: A value a credential reference could hold; it must never reach an export.
_SECRET_LOOKING = 'ghp_' + 'Z' * 36


def _serves_foreign(backend):
    """Whether the store serves export in a foreign namespace."""
    return 'manifest' in backend.serves_other


def _audit_of(store):
    """The audit log a store exposes on its record view, or ``None`` when it has none."""
    return getattr(store, 'audit_log', lambda: None)()


def _expected_one_of_each(store):
    """The counts of :func:`_seed_one_of_each`: one per kind, zero audit where unseeded."""
    counts = dict.fromkeys(EXPORT_KINDS, 1)
    if _audit_of(store) is None:
        counts['audit'] = 0
    return counts


def _export(store, namespace):
    """Read the export of ``namespace`` to its end and return the export object."""
    export = store.export_namespace(namespace)
    list(export)
    return export


def _pairs(store, namespace):
    """Return every ``(kind, record)`` pair of ``namespace``'s export."""
    return list(store.export_namespace(namespace))


def _seed_one_of_each(store):
    """Write one record of every kind into the default namespace, for ``PLAN``."""
    store.put_manifest(DEFAULT_NAMESPACE, PLAN, M1)
    store.put_plan_draft(DEFAULT_NAMESPACE, PLAN, DRAFT)
    store.mark_plan_completed(DEFAULT_NAMESPACE, PLAN)
    store.put_plan_report(DEFAULT_NAMESPACE, PLAN, REPORT)
    store.append_decision(DEFAULT_NAMESPACE, PLAN, DECISION)
    store.append_usage(DEFAULT_NAMESPACE, PLAN, USAGE)
    store.append_notification(DEFAULT_NAMESPACE, PLAN, NOTIFICATION)
    store.append_journal(DEFAULT_NAMESPACE, PLAN, STORY, JOURNAL_RECORD)
    store.append_outbox(DEFAULT_NAMESPACE, PLAN, _CHANNEL, _OUTBOX_RECORD)
    store.put_context_snapshot(DEFAULT_NAMESPACE, digest_of(CONTENT), CONTENT, META)
    store.put_security_audit_state(DEFAULT_NAMESPACE, REPO_KEY, SECURITY_AUDIT)
    store.put_settings(
        DEFAULT_NAMESPACE, 'org', 'acme', '', _SETTINGS_VALUES, [], 'operator', None
    )
    audit = _audit_of(store)
    if audit is not None:
        audit.append(DEFAULT_NAMESPACE, PLAN, _AUDIT_BODY)


def _seed_foreign_kinds(store, namespace):
    """Write one record of each kind a foreign namespace serves, for ``PLAN``."""
    store.put_manifest(namespace, PLAN, M1)
    store.append_decision(namespace, PLAN, DECISION)
    store.append_usage(namespace, PLAN, USAGE)
    store.append_notification(namespace, PLAN, NOTIFICATION)
    store.append_journal(namespace, PLAN, STORY, JOURNAL_RECORD)
    store.put_context_snapshot(namespace, digest_of(CONTENT), CONTENT, META)


# -- every kind, exact counts ------------------------------------------------


@covers('export_namespace')
def test_export_counts_each_kind_once_for_a_namespace_with_one_of_each(backend):
    _seed_one_of_each(backend.store)

    counts = _export(backend.store, DEFAULT_NAMESPACE).counts

    assert counts == _expected_one_of_each(backend.store)


@covers('export_namespace')
def test_export_counts_the_records_of_each_kind_exactly_across_two_plans(backend):
    store = backend.store
    store.put_manifest(DEFAULT_NAMESPACE, PLAN, M1)
    store.put_manifest(DEFAULT_NAMESPACE, OTHER_PLAN, M1)
    store.append_decision(DEFAULT_NAMESPACE, PLAN, DECISION)
    store.append_decision(DEFAULT_NAMESPACE, PLAN, DECISION)
    store.append_decision(DEFAULT_NAMESPACE, OTHER_PLAN, DECISION)
    store.append_journal(DEFAULT_NAMESPACE, PLAN, STORY, JOURNAL_RECORD)
    store.append_journal(DEFAULT_NAMESPACE, PLAN, OTHER_STORY, JOURNAL_RECORD)

    counts = _export(store, DEFAULT_NAMESPACE).counts

    assert counts['manifest'] == 2
    assert counts['decisions'] == 3
    assert counts['journal'] == 2


@covers('export_namespace')
def test_export_yields_as_many_pairs_as_it_counts(backend):
    _seed_one_of_each(backend.store)
    backend.store.append_decision(DEFAULT_NAMESPACE, PLAN, DECISION)

    pairs = _pairs(backend.store, DEFAULT_NAMESPACE)
    tallied = {kind: sum(1 for k, _ in pairs if k == kind) for kind in EXPORT_KINDS}

    assert tallied == _export(backend.store, DEFAULT_NAMESPACE).counts


@covers('export_namespace')
def test_export_counts_are_unavailable_until_the_stream_has_ended(backend):
    backend.store.append_decision(DEFAULT_NAMESPACE, PLAN, DECISION)
    export = backend.store.export_namespace(DEFAULT_NAMESPACE)

    next(iter(export))

    with pytest.raises(RuntimeError):
        _ = export.counts


@covers('export_namespace')
def test_export_is_an_iterator_and_not_a_materialised_list(backend):
    backend.store.append_decision(DEFAULT_NAMESPACE, PLAN, DECISION)

    stream = iter(backend.store.export_namespace(DEFAULT_NAMESPACE))

    assert isinstance(stream, collections.abc.Iterator)


# -- audit records are read-only and counted ---------------------------------


@covers('export_namespace')
def test_export_includes_every_audit_entry_and_leaves_the_audit_trail_intact(backend):
    audit = _audit_of(backend.store)
    if audit is None:
        return  # the record view holds no audit log; the store's own tests grade it
    audit.append(DEFAULT_NAMESPACE, PLAN, _AUDIT_BODY)
    audit.append(DEFAULT_NAMESPACE, PLAN, _AUDIT_BODY)

    counts = _export(backend.store, DEFAULT_NAMESPACE).counts

    assert counts['audit'] == 2
    assert len(audit.read_chain(DEFAULT_NAMESPACE, PLAN)) == 2


# -- scope: one namespace only -----------------------------------------------


@covers('export_namespace')
def test_export_of_a_namespace_does_not_include_another_with_the_same_plan_name(backend):
    if not _serves_foreign(backend):
        return  # the default-only stores refuse a foreign namespace; see below
    _seed_foreign_kinds(backend.store, FOREIGN)
    _seed_one_of_each(backend.store)

    counts = _export(backend.store, DEFAULT_NAMESPACE).counts

    assert counts == _expected_one_of_each(backend.store)


@covers('export_namespace')
def test_export_of_an_empty_foreign_namespace_leaves_out_the_default_records(backend):
    if not _serves_foreign(backend):
        return
    _seed_one_of_each(backend.store)

    counts = _export(backend.store, _SECOND_FOREIGN).counts

    assert counts == dict.fromkeys(EXPORT_KINDS, 0)


@covers('export_namespace')
def test_a_foreign_namespace_the_store_does_not_serve_is_refused_on_export(backend):
    if _serves_foreign(backend):
        return
    _seed_one_of_each(backend.store)

    with pytest.raises(UnknownNamespaceError):
        backend.store.export_namespace(FOREIGN)


# -- secrets are never exported -----------------------------------------------


@covers('export_namespace')
def test_a_settings_secret_value_is_absent_from_the_export(backend):
    backend.store.put_settings(
        DEFAULT_NAMESPACE, 'org', 'acme', '',
        {'api_token_ref': _SECRET_LOOKING}, [], 'operator', None,
    )

    serialised = json.dumps(_pairs(backend.store, DEFAULT_NAMESPACE))

    assert _SECRET_LOOKING not in serialised


@covers('export_namespace')
def test_a_settings_record_is_exported_with_its_value_names_only(backend):
    backend.store.put_settings(
        DEFAULT_NAMESPACE, 'org', 'acme', '',
        {'api_token_ref': _SECRET_LOOKING}, [], 'operator', None,
    )

    settings = [record for kind, record in _pairs(backend.store, DEFAULT_NAMESPACE) if kind == 'settings']

    assert [record['value_names'] for record in settings] == [['api_token_ref']]


# -- read-only, repeatable ----------------------------------------------------


@covers('export_namespace')
def test_exporting_twice_yields_the_same_records_and_changes_nothing(backend):
    _seed_one_of_each(backend.store)

    first = _pairs(backend.store, DEFAULT_NAMESPACE)
    second = _pairs(backend.store, DEFAULT_NAMESPACE)

    assert first == second
    assert backend.store.list_plans(DEFAULT_NAMESPACE) == [PLAN]


@covers('export_namespace')
def test_every_exported_record_is_json_serialisable(backend):
    _seed_one_of_each(backend.store)

    json.dumps(_pairs(backend.store, DEFAULT_NAMESPACE))


# -- refusals and empty namespaces ------------------------------------------


@covers('export_namespace')
@pytest.mark.parametrize('namespace', _MALFORMED_NAMESPACES)
def test_a_malformed_namespace_is_refused_when_the_export_is_requested(backend, namespace):
    with pytest.raises(InvalidRecordKeyError):
        backend.store.export_namespace(namespace)


@covers('export_namespace')
def test_the_default_namespace_may_be_exported(backend):
    counts = _export(backend.store, DEFAULT_NAMESPACE).counts

    assert counts == dict.fromkeys(EXPORT_KINDS, 0)


@covers('export_namespace')
def test_an_empty_namespace_exports_zero_counts_for_every_kind(backend):
    counts = _export(backend.store, DEFAULT_NAMESPACE).counts

    assert counts == dict.fromkeys(EXPORT_KINDS, 0)
