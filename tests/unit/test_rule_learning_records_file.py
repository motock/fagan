"""The correction-signal capability, run against the JSONL file store (ADR 0018)."""

from __future__ import annotations

import json
import logging

import pytest

from pipeline.rule_learning_records import signal_records
from pipeline.store import FileStore
from pipeline.store_file_rule_learning import FileCorrectionSignals
from pipeline.store_records import DEFAULT_NAMESPACE
from pipeline.store_sqlite import SqliteStore
from pipeline.testing.store_conformance_rule_learning import *
from pipeline.testing.store_conformance_rule_learning import make_signal

SIGNAL_FILE = 'correction-signals.jsonl'
LOGGER_NAME = 'pipeline.store_file_rule_learning'


@pytest.fixture
def plan_dir(tmp_path):
    d = tmp_path / 'plans'
    d.mkdir()
    return d


def _records(plan_dir):
    """The file capability bound to ``plan_dir``; no module-level plans directory is patched."""
    return FileCorrectionSignals(FileStore(), plans_dir=plan_dir)


@pytest.fixture
def signal_store(plan_dir):
    yield _records(plan_dir), DEFAULT_NAMESPACE


@pytest.fixture
def signal_serves_other_namespaces():
    """The file store serves the default namespace only."""
    return False


def _signal_file(plan_dir):
    return plan_dir / SIGNAL_FILE


def _write_raw(plan_dir, text):
    with _signal_file(plan_dir).open('a', encoding='utf-8') as handle:
        handle.write(text)


def test_each_signal_is_one_json_line_in_the_plans_directory(plan_dir):
    records = _records(plan_dir)
    record = make_signal()
    records.append_correction_signal(DEFAULT_NAMESPACE, record)
    lines = _signal_file(plan_dir).read_text(encoding='utf-8').splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == record


def test_signals_survive_a_reopen_of_the_store(plan_dir):
    record = make_signal()
    _records(plan_dir).append_correction_signal(DEFAULT_NAMESPACE, record)
    assert _records(plan_dir).list_correction_signals(DEFAULT_NAMESPACE) == [record]


def test_corrupt_line_is_skipped_and_logged_once_by_line_number(plan_dir, caplog):
    records = _records(plan_dir)
    first = make_signal()
    second = make_signal()
    records.append_correction_signal(DEFAULT_NAMESPACE, first)
    _write_raw(plan_dir, 'CORRUPT-PLANTED {\n')
    records.append_correction_signal(DEFAULT_NAMESPACE, second)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        rows = records.list_correction_signals(DEFAULT_NAMESPACE)
    assert rows == [first, second]
    warnings = [r for r in caplog.records if r.name == LOGGER_NAME]
    assert len(warnings) == 1
    assert 'line 2' in warnings[0].getMessage()
    assert 'CORRUPT-PLANTED' not in caplog.text


def test_assign_rewrites_the_file_and_keeps_a_corrupt_line_verbatim(plan_dir):
    records = _records(plan_dir)
    record = make_signal()
    records.append_correction_signal(DEFAULT_NAMESPACE, record)
    _write_raw(plan_dir, 'CORRUPT-PLANTED {\n')
    records.assign_correction_signal(DEFAULT_NAMESPACE, record['signal_id'], assignment='none')
    assert 'CORRUPT-PLANTED {' in _signal_file(plan_dir).read_text(encoding='utf-8')


def test_signal_records_returns_the_file_implementation():
    assert isinstance(signal_records(FileStore()), FileCorrectionSignals)


def test_signal_records_is_none_for_an_object_without_the_methods():
    assert signal_records(object()) is None


def test_signal_records_is_none_for_an_object_with_only_some_of_the_methods():
    class PartialStore:
        def append_correction_signal(self, namespace, record):
            raise AssertionError('never called')

    assert signal_records(PartialStore()) is None


def test_signal_records_is_none_for_the_sqlite_store(tmp_path):
    store = SqliteStore(str(tmp_path / 'records.db'))
    assert signal_records(store) is None
