"""The rule-lesson capability, run against the JSON file store (ADR 0018)."""

from __future__ import annotations

import json

import pytest

from pipeline.rule_lesson_records import InvalidLessonRecordError, lesson_records
from pipeline.store import FileStore
from pipeline.store_file_rule_learning import FileCorrectionSignals, FileLessonRecords
from pipeline.store_records import DEFAULT_NAMESPACE, RecordStoreError
from pipeline.store_sqlite import SqliteStore
from pipeline.testing.store_conformance_rule_learning import *
from pipeline.testing.store_conformance_rule_learning import make_lesson, make_state

LESSON_FILE = 'rule-lessons.json'
STATE_FILE = 'rule-learning-state.json'


@pytest.fixture
def plan_dir(tmp_path):
    d = tmp_path / 'plans'
    d.mkdir()
    return d


def _records(plan_dir):
    """The file capability bound to ``plan_dir``; no module-level plans directory is patched."""
    return FileLessonRecords(FileStore(), plans_dir=plan_dir)


@pytest.fixture
def lesson_store(plan_dir):
    yield _records(plan_dir), DEFAULT_NAMESPACE


@pytest.fixture
def signal_store(plan_dir):
    yield FileCorrectionSignals(FileStore(), plans_dir=plan_dir), DEFAULT_NAMESPACE


@pytest.fixture
def lesson_serves_other_namespaces():
    """The file store serves the default namespace only."""
    return False


@pytest.fixture
def signal_serves_other_namespaces():
    """The file store serves the default namespace only, for signals too."""
    return False


def test_lessons_are_one_json_list_in_the_plans_directory(plan_dir):
    lesson = make_lesson()
    _records(plan_dir).put_lesson(DEFAULT_NAMESPACE, lesson)
    stored = json.loads((plan_dir / LESSON_FILE).read_text(encoding='utf-8'))
    assert stored == [lesson]


def test_learning_state_is_one_json_object_keyed_by_team(plan_dir):
    state = make_state(draft_ts=[make_lesson()['created_ts']])
    _records(plan_dir).put_rule_learning_state(DEFAULT_NAMESPACE, 'core', state)
    stored = json.loads((plan_dir / STATE_FILE).read_text(encoding='utf-8'))
    assert stored == {'core': state}


def test_lessons_and_state_survive_a_reopen_of_the_store(plan_dir):
    lesson = make_lesson()
    state = make_state(last_assign_ts=lesson['created_ts'])
    _records(plan_dir).put_lesson(DEFAULT_NAMESPACE, lesson)
    _records(plan_dir).put_rule_learning_state(DEFAULT_NAMESPACE, 'core', state)
    reopened = _records(plan_dir)
    assert reopened.list_lessons(DEFAULT_NAMESPACE) == [lesson]
    assert reopened.get_rule_learning_state(DEFAULT_NAMESPACE, 'core') == state


def test_a_refused_write_leaves_the_existing_file_untouched(plan_dir):
    records = _records(plan_dir)
    records.put_lesson(DEFAULT_NAMESPACE, make_lesson())
    before = (plan_dir / LESSON_FILE).read_bytes()
    with pytest.raises(InvalidLessonRecordError):
        records.put_lesson(DEFAULT_NAMESPACE, make_lesson(statement='x' * 201))
    assert (plan_dir / LESSON_FILE).read_bytes() == before


def test_an_unreadable_lesson_file_is_refused_and_never_overwritten(plan_dir):
    garbage = 'not json {\n'
    (plan_dir / LESSON_FILE).write_text(garbage, encoding='utf-8')
    with pytest.raises(RecordStoreError):
        _records(plan_dir).put_lesson(DEFAULT_NAMESPACE, make_lesson())
    assert (plan_dir / LESSON_FILE).read_text(encoding='utf-8') == garbage


def test_lesson_records_returns_the_file_implementation():
    assert isinstance(lesson_records(FileStore()), FileLessonRecords)


def test_lesson_records_is_none_for_an_object_without_the_methods():
    assert lesson_records(object()) is None


def test_lesson_records_is_none_for_the_sqlite_store(tmp_path):
    store = SqliteStore(str(tmp_path / 'records.db'))
    assert lesson_records(store) is None
