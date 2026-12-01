"""``export_namespace`` on the SQLite record store (ADR 0009, decision 6).

The shared cases of the contract live in the conformance suite. These cases
cover what only the SQLite layout can get wrong: a table read in pages, a
database reopened from disk, and a writer that is not blocked by a paused
export. Each case runs against a real database file in ``tmp_path``.
"""

import threading

import pytest

from pipeline.store_export import EXPORT_KINDS
from pipeline.store_records import DEFAULT_NAMESPACE
from pipeline.store_sqlite import SqliteStore
from pipeline.store_sqlite_export import EXPORT_PAGE_ROWS

PLAN = 'contract-plan'
OTHER_PLAN = 'other-plan'
M1 = {'schema_version': 1, 'stories': {'S1': {'status': 'pending'}}}


@pytest.fixture
def sqlite_store(tmp_path):
    store = SqliteStore(str(tmp_path / 'records.db'))
    yield store
    store.close()


def _decision_numbers(export):
    """The ``n`` of every decision the export yields, in the order it yields them."""
    return [record['record']['n'] for kind, record in export if kind == 'decisions']


def test_decisions_spanning_several_pages_are_each_exported_once_in_write_order(sqlite_store):
    total = EXPORT_PAGE_ROWS * 2 + 5
    records = sqlite_store.records()
    for n in range(total):
        records.append_decision(DEFAULT_NAMESPACE, PLAN, {'n': n})

    numbers = _decision_numbers(records.export_namespace(DEFAULT_NAMESPACE))

    assert numbers == list(range(total))


def test_records_written_before_a_reopen_are_exported_by_the_reopened_store(tmp_path):
    first = SqliteStore(str(tmp_path / 'records.db'))
    first.records().append_decision(DEFAULT_NAMESPACE, PLAN, {'n': 1})
    first.close()

    reopened = SqliteStore(str(tmp_path / 'records.db'))
    try:
        pairs = list(reopened.records().export_namespace(DEFAULT_NAMESPACE))
    finally:
        reopened.close()

    assert [record for kind, record in pairs if kind == 'decisions'] == [
        {'plan': PLAN, 'record': {'n': 1}}
    ]


def test_a_writer_is_not_blocked_while_an_export_is_paused_mid_table(sqlite_store):
    records = sqlite_store.records()
    for n in range(EXPORT_PAGE_ROWS + 1):
        records.append_decision(DEFAULT_NAMESPACE, PLAN, {'n': n})
    stream = iter(records.export_namespace(DEFAULT_NAMESPACE))
    next(stream)
    writer = threading.Thread(
        target=records.append_decision,
        args=(DEFAULT_NAMESPACE, OTHER_PLAN, {'n': -1}),
    )

    writer.start()
    writer.join(timeout=5)

    assert not writer.is_alive()


def test_a_manifest_is_exported_as_the_document_the_store_holds(sqlite_store):
    records = sqlite_store.records()
    records.put_manifest(DEFAULT_NAMESPACE, PLAN, M1)

    pairs = list(records.export_namespace(DEFAULT_NAMESPACE))

    assert [record for kind, record in pairs if kind == 'manifest'] == [
        {'plan': PLAN, 'manifest': M1}
    ]


def test_an_export_reports_a_count_for_every_kind_it_yields(sqlite_store):
    records = sqlite_store.records()
    records.append_decision(DEFAULT_NAMESPACE, PLAN, {'n': 1})
    export = records.export_namespace(DEFAULT_NAMESPACE)

    list(export)

    assert set(export.counts) == set(EXPORT_KINDS)
    assert export.counts['decisions'] == 1


def test_an_audit_entry_is_exported_and_the_audit_chain_still_holds_it(sqlite_store):
    audit = sqlite_store.audit_log()
    audit.append(DEFAULT_NAMESPACE, PLAN, {'event': 'dispatched'})

    export = sqlite_store.records().export_namespace(DEFAULT_NAMESPACE)
    list(export)

    assert export.counts['audit'] == 1
    assert len(audit.read_chain(DEFAULT_NAMESPACE, PLAN)) == 1
