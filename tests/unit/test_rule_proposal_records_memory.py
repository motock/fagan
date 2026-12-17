"""The rule-proposal capability, run against the in-memory reference store (ADR 0018)."""

from __future__ import annotations

import pytest

from pipeline.rule_learning_records import signal_records
from pipeline.rule_lesson_records import lesson_records
from pipeline.rule_proposal_records import proposal_records
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_records import DEFAULT_NAMESPACE
from pipeline.testing.store_conformance_rule_learning import *
from pipeline.testing.store_conformance_rule_learning import make_proposal


@pytest.fixture
def proposal_store():
    store = InMemoryRecordStore()
    yield proposal_records(store), DEFAULT_NAMESPACE


@pytest.fixture
def signal_store():
    store = InMemoryRecordStore()
    yield signal_records(store), DEFAULT_NAMESPACE


@pytest.fixture
def lesson_store():
    store = InMemoryRecordStore()
    yield lesson_records(store), DEFAULT_NAMESPACE


def test_in_memory_store_is_its_own_proposal_capability():
    store = InMemoryRecordStore()
    assert proposal_records(store) is store


def test_two_in_memory_stores_share_no_proposals():
    first = InMemoryRecordStore()
    second = InMemoryRecordStore()
    first.append_rule_proposal(DEFAULT_NAMESPACE, make_proposal())
    assert second.list_rule_proposals(DEFAULT_NAMESPACE) == []


def test_proposal_records_is_none_for_an_object_without_the_methods():
    assert proposal_records(object()) is None
