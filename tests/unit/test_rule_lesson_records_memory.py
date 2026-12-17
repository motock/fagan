"""The rule-lesson capability, run against the in-memory reference store (ADR 0018)."""

from __future__ import annotations

import pytest

from pipeline.rule_learning_records import signal_records
from pipeline.rule_lesson_records import lesson_records
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_records import DEFAULT_NAMESPACE
from pipeline.testing.store_conformance_rule_learning import *
from pipeline.testing.store_conformance_rule_learning import make_lesson


@pytest.fixture
def signal_store():
    store = InMemoryRecordStore()
    yield signal_records(store), DEFAULT_NAMESPACE


@pytest.fixture
def lesson_store():
    store = InMemoryRecordStore()
    yield lesson_records(store), DEFAULT_NAMESPACE


def test_in_memory_store_is_its_own_lesson_capability():
    store = InMemoryRecordStore()
    assert lesson_records(store) is store


def test_lesson_records_is_none_for_an_object_without_the_methods():
    assert lesson_records(object()) is None


def test_two_in_memory_stores_share_no_lessons():
    first = InMemoryRecordStore()
    second = InMemoryRecordStore()
    first.put_lesson(DEFAULT_NAMESPACE, make_lesson())
    assert second.list_lessons(DEFAULT_NAMESPACE) == []


def test_a_caller_cannot_change_a_stored_lesson_through_its_returned_copy():
    store = InMemoryRecordStore()
    lesson = make_lesson()
    store.put_lesson(DEFAULT_NAMESPACE, lesson)
    lesson['statement'] = 'Changed after the put.'
    fetched = store.get_lesson(DEFAULT_NAMESPACE, lesson['lesson_id'])
    fetched['statement'] = 'Changed after the get.'
    assert store.get_lesson(DEFAULT_NAMESPACE, lesson['lesson_id'])['statement'] == (
        'Name each test module after the module it covers.'
    )
