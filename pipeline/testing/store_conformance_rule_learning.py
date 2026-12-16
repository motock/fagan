"""The correction-signal cases of the optional record-store capability (ADR 0018).

A store that offers correction signals runs these cases from its own test
module, through a ``signal_store`` fixture that yields ``(capability,
namespace)``: the object :func:`pipeline.rule_learning_records.signal_records`
returns for the store, and the namespace the cases write to. A store that serves
only one namespace overrides ``signal_serves_other_namespaces`` to ``False``;
the cases then check that another namespace is refused instead of served.

Star-imported by the store's test module. Nothing here imports a concrete store.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from pipeline.rule_learning_records import (
    EXCERPT_MAX,
    MAX_PATH_CHARS,
    MAX_SIGNAL_FILES,
    DuplicateSignalError,
    InvalidSignalRecordError,
    SignalAlreadyAssignedError,
)
from pipeline.store_prune import NaiveCutoffError
from pipeline.store_records import UnknownNamespaceError

OTHER_NAMESPACE = 'team-b'
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
LESSON_ID = 'a' * 32


@pytest.fixture
def signal_serves_other_namespaces():
    """Whether the store under test serves a second namespace (the default)."""
    return True


def make_signal(when=NOW, **changes):
    """Return a valid correction signal stamped ``when``, with ``changes`` applied."""
    record = {
        'signal_id': uuid4().hex,
        'ts': when.isoformat(),
        'team': 'core',
        'repo': 'github.com/acme/app',
        'plan': 'plan-a',
        'story_key': 'csc-01',
        'source': 'review',
        'originator': 'reviewer',
        'files': ['pipeline/store.py'],
        'excerpt': 'a short excerpt',
        'ruling_ref': None,
        'assignment': None,
        'lesson_id': None,
    }
    record.update(changes)
    return record


# -- append ----------------------------------------------------------------------


def test_append_then_list_returns_the_record(signal_store):
    records, namespace = signal_store
    record = make_signal()
    records.append_correction_signal(namespace, record)
    assert records.list_correction_signals(namespace) == [record]


def test_repeated_signal_id_is_refused(signal_store):
    records, namespace = signal_store
    first = make_signal()
    records.append_correction_signal(namespace, first)
    with pytest.raises(DuplicateSignalError):
        records.append_correction_signal(
            namespace, make_signal(signal_id=first['signal_id'], team='other')
        )
    assert records.list_correction_signals(namespace) == [first]


def test_boundary_values_are_accepted(signal_store):
    records, namespace = signal_store
    record = make_signal(
        team='t' * 64,
        repo='r' * 300,
        excerpt='x' * EXCERPT_MAX,
        files=['f' * MAX_PATH_CHARS] * MAX_SIGNAL_FILES,
        ruling_ref='q' * 64,
    )
    records.append_correction_signal(namespace, record)
    assert records.list_correction_signals(namespace) == [record]


def test_empty_excerpt_and_unknown_repo_are_accepted(signal_store):
    records, namespace = signal_store
    record = make_signal(excerpt='', repo='')
    records.append_correction_signal(namespace, record)
    assert records.list_correction_signals(namespace) == [record]


INVALID_CHANGES = [
    pytest.param({'source': 'rumour'}, id='unknown-source'),
    pytest.param({'excerpt': 'x' * (EXCERPT_MAX + 1)}, id='excerpt-601'),
    pytest.param({'excerpt': 7}, id='excerpt-not-text'),
    pytest.param({'files': ['a.py'] * (MAX_SIGNAL_FILES + 1)}, id='files-21'),
    pytest.param({'files': 'pipeline/store.py'}, id='files-not-a-list'),
    pytest.param({'files': ['p' * (MAX_PATH_CHARS + 1)]}, id='path-201'),
    pytest.param({'files': ['']}, id='empty-path'),
    pytest.param({'files': ['a\x00b']}, id='path-with-nul'),
    pytest.param({'ts': datetime(2026, 12, 1).isoformat()}, id='naive-ts'),
    pytest.param({'ts': 'not a time'}, id='unparseable-ts'),
    pytest.param({'team': ''}, id='empty-team'),
    pytest.param({'team': 't' * 65}, id='team-65'),
    pytest.param({'repo': 'r' * 301}, id='repo-301'),
    pytest.param({'plan': 'Bad Plan!'}, id='bad-plan'),
    pytest.param({'story_key': ''}, id='empty-story-key'),
    pytest.param({'signal_id': 'ABC'}, id='short-signal-id'),
    pytest.param({'signal_id': 'A' * 32}, id='uppercase-signal-id'),
    pytest.param({'originator': ''}, id='empty-originator'),
    pytest.param({'originator': 'o' * 201}, id='originator-201'),
    pytest.param({'ruling_ref': 'q' * 65}, id='ruling-ref-65'),
    pytest.param({'assignment': 'lesson', 'lesson_id': LESSON_ID}, id='assignment-on-append'),
    pytest.param({'lesson_id': LESSON_ID}, id='lesson-id-on-append'),
]


@pytest.mark.parametrize('changes', INVALID_CHANGES)
def test_invalid_field_is_refused_and_nothing_is_written(signal_store, changes):
    records, namespace = signal_store
    with pytest.raises(InvalidSignalRecordError):
        records.append_correction_signal(namespace, make_signal(**changes))
    assert records.list_correction_signals(namespace) == []


def test_missing_field_is_refused_and_nothing_is_written(signal_store):
    records, namespace = signal_store
    record = make_signal()
    del record['team']
    with pytest.raises(InvalidSignalRecordError):
        records.append_correction_signal(namespace, record)
    assert records.list_correction_signals(namespace) == []


def test_extra_field_is_refused_and_nothing_is_written(signal_store):
    records, namespace = signal_store
    with pytest.raises(InvalidSignalRecordError):
        records.append_correction_signal(namespace, make_signal(extra='x'))
    assert records.list_correction_signals(namespace) == []


# -- assign ----------------------------------------------------------------------


def test_assign_lesson_is_listed_with_its_lesson_id(signal_store):
    records, namespace = signal_store
    record = make_signal()
    records.append_correction_signal(namespace, record)
    records.assign_correction_signal(
        namespace, record['signal_id'], assignment='lesson', lesson_id=LESSON_ID
    )
    (listed,) = records.list_correction_signals(namespace)
    assert (listed['assignment'], listed['lesson_id']) == ('lesson', LESSON_ID)


def test_assign_none_with_a_lesson_id_is_refused(signal_store):
    records, namespace = signal_store
    record = make_signal()
    records.append_correction_signal(namespace, record)
    with pytest.raises(InvalidSignalRecordError):
        records.assign_correction_signal(
            namespace, record['signal_id'], assignment='none', lesson_id=LESSON_ID
        )
    (listed,) = records.list_correction_signals(namespace)
    assert listed['assignment'] is None


@pytest.mark.parametrize('assignment', ['lesson', 'policy_miss'])
def test_assign_without_a_lesson_id_is_refused(signal_store, assignment):
    records, namespace = signal_store
    record = make_signal()
    records.append_correction_signal(namespace, record)
    with pytest.raises(InvalidSignalRecordError):
        records.assign_correction_signal(namespace, record['signal_id'], assignment=assignment)


def test_assign_once_and_a_second_assign_is_refused(signal_store):
    records, namespace = signal_store
    record = make_signal()
    records.append_correction_signal(namespace, record)
    records.assign_correction_signal(namespace, record['signal_id'], assignment='none')
    with pytest.raises(SignalAlreadyAssignedError):
        records.assign_correction_signal(
            namespace, record['signal_id'], assignment='lesson', lesson_id=LESSON_ID
        )
    (listed,) = records.list_correction_signals(namespace)
    assert listed['assignment'] == 'none'


def test_assign_unknown_id_is_a_key_error(signal_store):
    records, namespace = signal_store
    with pytest.raises(KeyError):
        records.assign_correction_signal(namespace, 'b' * 32, assignment='none')


# -- list ------------------------------------------------------------------------


def test_list_returns_oldest_first_and_honours_limit(signal_store):
    records, namespace = signal_store
    newer = make_signal(NOW)
    older = make_signal(NOW - timedelta(days=1))
    records.append_correction_signal(namespace, newer)
    records.append_correction_signal(namespace, older)
    assert records.list_correction_signals(namespace) == [older, newer]
    assert records.list_correction_signals(namespace, limit=1) == [older]


def test_list_team_filter_keeps_only_that_team(signal_store):
    records, namespace = signal_store
    core = make_signal(team='core')
    other = make_signal(team='payments')
    records.append_correction_signal(namespace, core)
    records.append_correction_signal(namespace, other)
    assert records.list_correction_signals(namespace, team='payments') == [other]


def test_list_since_keeps_rows_at_or_after_the_datetime(signal_store):
    records, namespace = signal_store
    old = make_signal(NOW - timedelta(days=2))
    recent = make_signal(NOW)
    records.append_correction_signal(namespace, old)
    records.append_correction_signal(namespace, recent)
    assert records.list_correction_signals(namespace, since=NOW) == [recent]


def test_list_naive_since_is_refused(signal_store):
    records, namespace = signal_store
    with pytest.raises(ValueError):
        records.list_correction_signals(namespace, since=datetime(2026, 12, 1))


def test_list_unassigned_only_skips_assigned_rows(signal_store):
    records, namespace = signal_store
    assigned = make_signal()
    pending = make_signal()
    records.append_correction_signal(namespace, assigned)
    records.append_correction_signal(namespace, pending)
    records.assign_correction_signal(namespace, assigned['signal_id'], assignment='none')
    rows = records.list_correction_signals(namespace, unassigned_only=True)
    assert rows == [pending]


@pytest.mark.parametrize('limit', [1, 1000])
def test_list_limit_at_each_bound_is_accepted(signal_store, limit):
    records, namespace = signal_store
    assert records.list_correction_signals(namespace, limit=limit) == []


@pytest.mark.parametrize('limit', [0, 1001, True, '5'])
def test_list_limit_outside_bounds_or_of_wrong_type_is_refused(signal_store, limit):
    records, namespace = signal_store
    with pytest.raises(ValueError):
        records.list_correction_signals(namespace, limit=limit)


# -- prune -----------------------------------------------------------------------


def test_prune_deletes_only_rows_strictly_older_than_the_cutoff(signal_store):
    records, namespace = signal_store
    cutoff = NOW - timedelta(days=5)
    old = make_signal(NOW - timedelta(days=10))
    at_cutoff = make_signal(cutoff)
    recent = make_signal(NOW - timedelta(days=1))
    for record in (old, at_cutoff, recent):
        records.append_correction_signal(namespace, record)
    assert records.prune_correction_signals(namespace, cutoff) == 1
    assert records.list_correction_signals(namespace) == [at_cutoff, recent]


def test_prune_stops_at_its_limit(signal_store):
    records, namespace = signal_store
    for days in (10, 9, 8):
        records.append_correction_signal(namespace, make_signal(NOW - timedelta(days=days)))
    assert records.prune_correction_signals(namespace, NOW, limit=2) == 2
    assert len(records.list_correction_signals(namespace)) == 1


def test_prune_naive_cutoff_is_refused(signal_store):
    records, namespace = signal_store
    with pytest.raises(NaiveCutoffError):
        records.prune_correction_signals(namespace, datetime(2026, 12, 1))


# -- namespaces ------------------------------------------------------------------


def test_other_namespace_rows_never_appear(signal_store, signal_serves_other_namespaces):
    records, namespace = signal_store
    if not signal_serves_other_namespaces:
        with pytest.raises(UnknownNamespaceError):
            records.list_correction_signals(OTHER_NAMESPACE)
        return
    records.append_correction_signal(OTHER_NAMESPACE, make_signal())
    assert records.list_correction_signals(namespace) == []
    assert records.list_correction_signals(OTHER_NAMESPACE) != []
