"""``export_namespace`` on the in-memory record store (ADR 0009, decision 6).

The export is read-only, streams one record at a time, carries counts only
once it has been read to the end, and never carries a settings value. The
cases seed real records through the store's own writes; nothing is mocked.
"""

import collections.abc
import json

import pytest

from pipeline.store_export import EXPORT_KINDS, NamespaceExport
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_records import DEFAULT_NAMESPACE, InvalidRecordKeyError

NS = 'acme'
OTHER_NS = 'globex'
PLAN = 'plan-a'
OTHER_PLAN = 'plan-b'
STORY = 'S-1'
CHANNEL = 'ops'
MANIFEST = {'schema_version': 1, 'stories': {'S-1': {'status': 'pending'}}}
DECISION = {'decision': 'approve', 'by': 'operator'}
JOURNAL = {'ts': '2026-11-10T09:00:00Z', 'event': 'dispatched'}
USAGE = {
    'ts': '2026-11-05T10:12:33.412Z',
    'plan': PLAN,
    'story_key': STORY,
    'attempt': 1,
    'correlation_id': None,
    'role': 'dispatch',
    'backend': 'claude',
    'model': 'claude-sonnet-4-5',
    'served_model': None,
    'input_tokens': 10,
    'output_tokens': 5,
    'cache_creation_input_tokens': 0,
    'cache_read_input_tokens': 0,
    'cost_usd': 0.001,
    'duration_ms': 100,
}
NOTIFICATION = {'ts': '2026-11-10T09:01:00Z', 'message': 'plan ready'}
DRAFT = {'epics': [{'summary': 'e', 'stories': [{'key': 'S-1'}]}]}
REPORT = 'all stories merged'
CONTENT = 'context body'
SECURITY_STATE = {
    'repo_root': '/repos/app',
    'last_audited_sha': 'a' * 40,
    'last_audited_at': '2026-09-26T12:00:00+00:00',
}
REPO_KEY = 'a' * 16
OUTBOX_RECORD = {'ts': '2026-11-10T09:02:00Z', 'message': 'queued'}
SETTINGS_VALUES = {'max_concurrent_agents': 2}
SECRET_LOOKING = 'ghp_' + 'Z' * 36
#: Kinds the in-memory store serves in the default namespace only.
DEFAULT_ONLY_KINDS = ('plan_draft', 'completion', 'plan_report', 'settings')
MALFORMED_NAMESPACES = ('../escape', 'Bad NS', 'Acme', '1acme', '', 'a' * 65)


@pytest.fixture
def store():
    return InMemoryRecordStore()


def _seed_foreign_kinds(store, namespace, plan):
    """Write one record of each kind a foreign namespace serves, for ``plan``."""
    store.put_manifest(namespace, plan, MANIFEST)
    store.append_decision(namespace, plan, DECISION)
    store.append_usage(namespace, plan, USAGE)
    store.append_notification(namespace, plan, NOTIFICATION)
    store.append_journal(namespace, plan, STORY, JOURNAL)
    store.append_outbox(namespace, plan, CHANNEL, OUTBOX_RECORD)
    store.put_context_snapshot(namespace, _digest(CONTENT), CONTENT, {'source': 'unit'})
    store.put_security_audit_state(namespace, REPO_KEY, SECURITY_STATE)
    store.audit_log().append(namespace, plan, {'event': 'dispatched'})


def _seed_every_kind(store, plan):
    """Write one record of every kind for ``plan`` in the default namespace."""
    _seed_foreign_kinds(store, DEFAULT_NAMESPACE, plan)
    store.put_plan_draft(DEFAULT_NAMESPACE, plan, DRAFT)
    store.mark_plan_completed(DEFAULT_NAMESPACE, plan)
    store.put_plan_report(DEFAULT_NAMESPACE, plan, REPORT)
    store.put_settings(DEFAULT_NAMESPACE, 'org', 'acme', '', SETTINGS_VALUES, [], 'operator', None)


def _digest(content):
    import hashlib

    return 'sha256:' + hashlib.sha256(content.encode('utf-8')).hexdigest()


def _drain(export):
    """Read an export to the end and return the ``(kind, record)`` pairs."""
    return list(export)


def _count_by_kind(pairs):
    counts = dict.fromkeys(EXPORT_KINDS, 0)
    for kind, _record in pairs:
        counts[kind] += 1
    return counts


# -- every kind, exact counts ----------------------------------------------------


def test_export_yields_one_record_for_each_kind_seeded_once(store):
    _seed_every_kind(store, PLAN)

    counts = _count_by_kind(_drain(store.export_namespace(DEFAULT_NAMESPACE)))

    assert counts == dict.fromkeys(EXPORT_KINDS, 1)


def test_export_counts_the_records_of_a_kind_exactly(store):
    store.append_decision(NS, PLAN, DECISION)
    store.append_decision(NS, PLAN, DECISION)
    store.append_decision(NS, OTHER_PLAN, DECISION)

    export = store.export_namespace(NS)
    _drain(export)

    assert export.counts['decisions'] == 3


def test_export_counts_are_reported_after_the_end_of_the_stream(store):
    _seed_every_kind(store, PLAN)
    export = store.export_namespace(DEFAULT_NAMESPACE)

    _drain(export)

    assert export.counts == dict.fromkeys(EXPORT_KINDS, 1)


def test_a_manifest_record_carries_its_plan_name_and_document(store):
    store.put_manifest(NS, PLAN, MANIFEST)

    pairs = _drain(store.export_namespace(NS))

    manifests = [record for kind, record in pairs if kind == 'manifest']
    assert manifests == [{'plan': PLAN, 'manifest': MANIFEST}]


# -- scope: one namespace only ------------------------------------------------------


def test_another_namespace_with_the_same_plan_name_is_not_exported(store):
    _seed_foreign_kinds(store, NS, PLAN)
    _seed_foreign_kinds(store, OTHER_NS, PLAN)

    counts = _count_by_kind(_drain(store.export_namespace(NS)))

    served_abroad = {kind: 0 if kind in DEFAULT_ONLY_KINDS else 1 for kind in EXPORT_KINDS}
    assert counts == served_abroad


def test_a_plan_that_is_a_prefix_of_another_plan_name_is_not_exported_with_it(store):
    store.append_decision(NS, 'release', DECISION)
    store.append_decision(NS, 'release.x', DECISION)

    pairs = _drain(store.export_namespace(NS))

    plans = [record['plan'] for kind, record in pairs if kind == 'decisions']
    assert sorted(plans) == ['release', 'release.x']
    assert len(plans) == 2


# -- secrets are never exported -------------------------------------------------------


def test_a_settings_value_is_exported_as_names_only(store):
    store.put_settings(DEFAULT_NAMESPACE, 'org', 'acme', '', {'api_token_ref': SECRET_LOOKING}, [], 'operator', None)

    pairs = _drain(store.export_namespace(DEFAULT_NAMESPACE))

    settings = [record for kind, record in pairs if kind == 'settings']
    assert settings[0]['value_names'] == ['api_token_ref']
    assert SECRET_LOOKING not in json.dumps(settings)


def test_a_secret_value_is_absent_from_the_whole_export(store):
    store.put_settings(DEFAULT_NAMESPACE, 'org', 'acme', '', {'api_token_ref': SECRET_LOOKING}, [], 'operator', None)

    serialised = json.dumps(_drain(store.export_namespace(DEFAULT_NAMESPACE)))

    assert SECRET_LOOKING not in serialised


# -- streaming and read-only ------------------------------------------------------------


def test_export_is_an_iterator_that_yields_before_the_stream_is_read_to_the_end(store):
    for _ in range(3):
        store.append_decision(NS, PLAN, DECISION)
    export = store.export_namespace(NS)

    first = next(iter(export))

    assert first[0] == 'decisions'
    with pytest.raises(RuntimeError):
        _ = export.counts


def test_a_large_kind_streams_one_record_at_a_time(store):
    for _ in range(1000):
        store.append_decision(NS, PLAN, DECISION)
    export = store.export_namespace(NS)

    stream = iter(export)

    assert isinstance(stream, collections.abc.Iterator)
    assert not isinstance(stream, list)
    assert sum(1 for _ in stream) == 1000


def test_the_export_holds_no_plan_lock_between_records(store):
    store.append_decision(NS, PLAN, DECISION)
    store.append_decision(NS, PLAN, DECISION)
    stream = iter(store.export_namespace(NS))
    next(stream)

    with store.transaction(NS, PLAN) as held:
        assert held is True


def test_exporting_writes_nothing(store):
    _seed_every_kind(store, PLAN)
    before = _drain(store.export_namespace(DEFAULT_NAMESPACE))

    after = _drain(store.export_namespace(DEFAULT_NAMESPACE))

    assert after == before
    assert store.list_plans(DEFAULT_NAMESPACE) == [PLAN]


def test_a_yielded_record_is_a_copy_the_caller_cannot_use_to_change_the_store(store):
    store.put_manifest(NS, PLAN, MANIFEST)
    pairs = _drain(store.export_namespace(NS))

    next(record for kind, record in pairs if kind == 'manifest')['manifest']['stories'].clear()

    assert store.get_manifest(NS, PLAN) == MANIFEST


def test_an_export_can_be_read_only_once(store):
    store.append_decision(NS, PLAN, DECISION)
    export = store.export_namespace(NS)
    _drain(export)

    with pytest.raises(RuntimeError):
        _drain(export)


def test_every_record_is_json_serialisable(store):
    _seed_every_kind(store, PLAN)

    for _kind, record in _drain(store.export_namespace(DEFAULT_NAMESPACE)):
        json.dumps(record)


# -- refusals and empty namespaces ----------------------------------------------------


@pytest.mark.parametrize('namespace', MALFORMED_NAMESPACES)
def test_a_malformed_namespace_is_refused_when_the_export_is_requested(store, namespace):
    with pytest.raises(InvalidRecordKeyError):
        store.export_namespace(namespace)


def test_a_malformed_namespace_yields_no_record(store):
    store.append_decision(NS, PLAN, DECISION)

    with pytest.raises(InvalidRecordKeyError):
        store.export_namespace('Bad NS')


def test_the_default_namespace_may_be_exported(store):
    store.append_decision('default', PLAN, DECISION)

    counts = _count_by_kind(_drain(store.export_namespace('default')))

    assert counts['decisions'] == 1


def test_an_empty_namespace_exports_zero_counts_for_every_kind(store):
    export = store.export_namespace(NS)

    assert _drain(export) == []
    assert export.counts == dict.fromkeys(EXPORT_KINDS, 0)


def test_the_export_is_a_namespace_export_object(store):
    assert isinstance(store.export_namespace(NS), NamespaceExport)
