"""Validation and refusal messages of the correction-signal contract (ADR 0018)."""

from __future__ import annotations

import logging

import pytest

from pipeline.rule_learning_records import (
    InvalidSignalRecordError,
    signal_records,
    validate_signal,
)
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_records import RecordStoreError
from pipeline.testing.store_conformance_rule_learning import make_signal

PLANTED = 'PLANTED-7f3'


def test_a_well_formed_signal_is_accepted():
    assert validate_signal(make_signal()) is None


@pytest.mark.parametrize(
    'changes, field',
    [
        pytest.param({'source': PLANTED}, 'source', id='source'),
        pytest.param({'team': PLANTED * 10}, 'team', id='team'),
        pytest.param({'plan': PLANTED + ' bad!'}, 'plan', id='plan'),
        pytest.param({'story_key': PLANTED + ' bad!'}, 'story_key', id='story-key'),
        pytest.param({'originator': PLANTED * 30}, 'originator', id='originator'),
        pytest.param({'files': [PLANTED * 30]}, 'files', id='files'),
        pytest.param({'excerpt': PLANTED * 200}, 'excerpt', id='excerpt'),
        pytest.param({'ruling_ref': PLANTED * 20}, 'ruling_ref', id='ruling-ref'),
        pytest.param({'lesson_id': PLANTED, 'assignment': 'lesson'}, 'lesson_id', id='lesson-id'),
    ],
)
def test_refusal_names_the_field_and_never_the_value(changes, field):
    with pytest.raises(InvalidSignalRecordError) as caught:
        validate_signal(make_signal(**changes))
    assert field in str(caught.value)
    assert PLANTED not in str(caught.value)


def test_unknown_field_refusal_does_not_echo_the_field_name():
    with pytest.raises(InvalidSignalRecordError) as caught:
        validate_signal(make_signal(**{PLANTED: 'x'}))
    assert PLANTED not in str(caught.value)


def test_missing_field_refusal_names_the_field():
    record = make_signal()
    del record['team']
    with pytest.raises(InvalidSignalRecordError) as caught:
        validate_signal(record)
    assert 'team' in str(caught.value)


def test_refusal_is_a_record_store_error_and_a_value_error():
    with pytest.raises(RecordStoreError) as caught:
        validate_signal(make_signal(source='rumour'))
    assert isinstance(caught.value, ValueError)


@pytest.mark.parametrize('lesson_id', ['A' * 32, 'a' * 31, None])
def test_lesson_assignment_needs_a_lowercase_32_hex_lesson_id(lesson_id):
    with pytest.raises(InvalidSignalRecordError):
        validate_signal(make_signal(assignment='lesson', lesson_id=lesson_id))


def test_a_records_failure_is_logged_by_type_and_treated_as_absent(caplog):
    class BrokenStore:
        def records(self):
            raise RuntimeError(PLANTED)

    with caplog.at_level(logging.WARNING):
        assert signal_records(BrokenStore()) is None
    assert 'RuntimeError' in caplog.text
    assert PLANTED not in caplog.text


def test_a_store_that_has_the_methods_is_returned_as_its_own_capability():
    store = InMemoryRecordStore()
    assert signal_records(store) is store
