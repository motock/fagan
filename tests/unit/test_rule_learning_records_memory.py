"""The correction-signal capability, run against the in-memory reference store (ADR 0018)."""

from __future__ import annotations

import pytest

from pipeline.rule_learning_records import signal_records
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_records import DEFAULT_NAMESPACE
from pipeline.testing.store_conformance_rule_learning import *
from pipeline.testing.store_conformance_rule_learning import make_signal


@pytest.fixture
def signal_store():
    store = InMemoryRecordStore()
    yield signal_records(store), DEFAULT_NAMESPACE


def test_in_memory_store_is_its_own_signal_capability():
    store = InMemoryRecordStore()
    assert signal_records(store) is store


def test_two_in_memory_stores_share_no_signals():
    first = InMemoryRecordStore()
    second = InMemoryRecordStore()
    first.append_correction_signal(DEFAULT_NAMESPACE, make_signal())
    assert second.list_correction_signals(DEFAULT_NAMESPACE) == []
