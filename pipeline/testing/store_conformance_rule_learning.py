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
from pipeline.rule_lesson_records import (
    STATEMENT_MAX,
    DuplicateLessonError,
    InvalidLessonRecordError,
    LessonStatusConflictError,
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


# -- rule lessons (ADR 0018, decisions 4, 9, 10 and 15) ------------------------
#
# A store that offers rule lessons overrides ``lesson_store`` in its own test
# module, yielding ``(capability, namespace)``. The default here skips, so a
# store without the capability runs no lesson case.

MUTED_UNTIL = (NOW + timedelta(days=90)).isoformat()
TOO_MANY_DRAFTS = 51


@pytest.fixture
def lesson_store():
    """Yield ``(capability, namespace)`` for a store that offers rule lessons; skip otherwise."""
    pytest.skip('store does not offer rule lessons')


@pytest.fixture
def lesson_serves_other_namespaces():
    """Whether the store under test serves a second namespace (the default)."""
    return True


def make_lesson(**changes):
    """Return a valid rule lesson, with ``changes`` applied."""
    record = {
        'lesson_id': uuid4().hex,
        'team': 'core',
        'repo': '',
        'statement': 'Name each test module after the module it covers.',
        'category': 'testing',
        'status': 'open',
        'created_ts': NOW.isoformat(),
        'last_signal_ts': NOW.isoformat(),
        'muted_until': None,
        'closed_ts': None,
        'assign_prompt_sha256': 'b' * 64,
    }
    record.update(changes)
    return record


def make_state(team='core', **changes):
    """Return a valid per-team learning state for ``team``, with ``changes`` applied."""
    state = {'team': team, 'last_assign_ts': None, 'draft_ts': [], 'last_notify_ts': None}
    state.update(changes)
    return state


# -- put / get / list -------------------------------------------------------------


def test_lesson_put_then_get_returns_the_record(lesson_store):
    records, namespace = lesson_store
    lesson = make_lesson()
    records.put_lesson(namespace, lesson)
    assert records.get_lesson(namespace, lesson['lesson_id']) == lesson


def test_lesson_get_unknown_id_is_none(lesson_store):
    records, namespace = lesson_store
    assert records.get_lesson(namespace, 'c' * 32) is None


def test_lesson_get_malformed_id_is_refused(lesson_store):
    records, namespace = lesson_store
    with pytest.raises(InvalidLessonRecordError):
        records.get_lesson(namespace, 'NOT-AN-ID')


def test_lesson_duplicate_id_is_refused_and_the_first_is_kept(lesson_store):
    records, namespace = lesson_store
    first = make_lesson()
    records.put_lesson(namespace, first)
    with pytest.raises(DuplicateLessonError):
        records.put_lesson(
            namespace, make_lesson(lesson_id=first['lesson_id'], statement='Other rule.')
        )
    assert records.list_lessons(namespace) == [first]


def test_lesson_boundary_values_are_accepted(lesson_store):
    records, namespace = lesson_store
    lesson = make_lesson(
        team='t' * 64,
        repo='github.com/acme/' + 'a' * 284,
        statement='s' * STATEMENT_MAX,
    )
    records.put_lesson(namespace, lesson)
    assert records.get_lesson(namespace, lesson['lesson_id']) == lesson


def test_lesson_list_is_oldest_first_and_filters_by_team_and_status(lesson_store):
    records, namespace = lesson_store
    later = make_lesson(created_ts=(NOW - timedelta(days=1)).isoformat())
    other_team = make_lesson(team='team-b', created_ts=(NOW - timedelta(days=3)).isoformat())
    earlier = make_lesson(
        status='closed',
        created_ts=(NOW - timedelta(days=2)).isoformat(),
        closed_ts=(NOW - timedelta(days=1)).isoformat(),
    )
    for lesson in (later, other_team, earlier):
        records.put_lesson(namespace, lesson)
    assert records.list_lessons(namespace) == [other_team, earlier, later]
    assert records.list_lessons(namespace, team='core') == [earlier, later]
    assert records.list_lessons(namespace, statuses=['closed']) == [earlier]
    assert records.list_lessons(namespace, statuses=['open'], team='core') == [later]


@pytest.mark.parametrize('limit', [1, 1000])
def test_lesson_list_limit_at_each_bound_is_accepted(lesson_store, limit):
    records, namespace = lesson_store
    records.put_lesson(namespace, make_lesson())
    assert len(records.list_lessons(namespace, limit=limit)) == 1


@pytest.mark.parametrize('limit', [0, 1001, True, '5'])
def test_lesson_list_limit_outside_bounds_or_of_wrong_type_is_refused(lesson_store, limit):
    records, namespace = lesson_store
    with pytest.raises(ValueError):
        records.list_lessons(namespace, limit=limit)


def test_lesson_list_unknown_status_is_refused(lesson_store):
    records, namespace = lesson_store
    with pytest.raises(ValueError):
        records.list_lessons(namespace, statuses=['sleeping'])


LESSON_INVALID_CHANGES = [
    pytest.param({'statement': 'x' * (STATEMENT_MAX + 1)}, id='statement-201'),
    pytest.param({'statement': ''}, id='statement-empty'),
    pytest.param({'statement': 'Name tests\nafter modules.'}, id='statement-newline'),
    pytest.param({'statement': 'Name\ttests'}, id='statement-tab'),
    pytest.param({'statement': 7}, id='statement-not-text'),
    pytest.param({'category': 'style'}, id='unknown-category'),
    pytest.param({'status': 'deleted'}, id='unknown-status'),
    pytest.param({'lesson_id': 'A' * 32}, id='uppercase-lesson-id'),
    pytest.param({'lesson_id': 'a' * 31}, id='short-lesson-id'),
    pytest.param({'team': ''}, id='empty-team'),
    pytest.param({'repo': 'acme/app'}, id='repo-two-parts'),
    pytest.param({'repo': 'github.com/acme/' + 'a' * 285}, id='repo-301'),
    pytest.param({'created_ts': NOW.replace(tzinfo=None).isoformat()}, id='naive-created-ts'),
    pytest.param({'last_signal_ts': 'not a time'}, id='unparseable-last-signal-ts'),
    pytest.param({'muted_until': 'soon'}, id='muted-until-not-iso'),
    pytest.param({'closed_ts': datetime(2026, 12, 1).isoformat()}, id='naive-closed-ts'),
    pytest.param({'assign_prompt_sha256': 'b' * 63}, id='short-sha256'),
    pytest.param({'assign_prompt_sha256': 'B' * 64}, id='uppercase-sha256'),
    pytest.param({'extra': 'field'}, id='extra-field'),
]


@pytest.mark.parametrize('changes', LESSON_INVALID_CHANGES)
def test_lesson_invalid_field_is_refused_and_nothing_is_written(lesson_store, changes):
    records, namespace = lesson_store
    with pytest.raises(InvalidLessonRecordError):
        records.put_lesson(namespace, make_lesson(**changes))
    assert records.list_lessons(namespace) == []


def test_lesson_missing_field_is_refused_and_nothing_is_written(lesson_store):
    records, namespace = lesson_store
    record = make_lesson()
    del record['category']
    with pytest.raises(InvalidLessonRecordError):
        records.put_lesson(namespace, record)
    assert records.list_lessons(namespace) == []


def test_lesson_refusal_names_the_field_and_never_its_value(lesson_store):
    records, namespace = lesson_store
    with pytest.raises(InvalidLessonRecordError) as raised:
        records.put_lesson(namespace, make_lesson(statement='SECRET-RULE-TEXT\n'))
    assert 'statement' in str(raised.value)
    assert 'SECRET-RULE-TEXT' not in str(raised.value)


# -- update (compare-and-set on status) -------------------------------------------


def test_lesson_update_with_the_expected_status_applies_the_change(lesson_store):
    records, namespace = lesson_store
    lesson = make_lesson()
    records.put_lesson(namespace, lesson)
    updated = records.update_lesson(
        namespace,
        lesson['lesson_id'],
        expected_status='open',
        status='muted',
        muted_until=MUTED_UNTIL,
    )
    assert updated == {**lesson, 'status': 'muted', 'muted_until': MUTED_UNTIL}
    assert records.get_lesson(namespace, lesson['lesson_id']) == updated


def test_lesson_update_with_a_different_current_status_conflicts_and_changes_nothing(
    lesson_store,
):
    records, namespace = lesson_store
    lesson = make_lesson()
    records.put_lesson(namespace, lesson)
    with pytest.raises(LessonStatusConflictError):
        records.update_lesson(
            namespace, lesson['lesson_id'], expected_status='proposed', status='closed'
        )
    assert records.get_lesson(namespace, lesson['lesson_id']) == lesson


@pytest.mark.parametrize(
    'changes',
    [
        pytest.param({'statement': 'Rewritten rule.'}, id='statement'),
        pytest.param({'team': 'team-b'}, id='team'),
        pytest.param({'category': 'docs'}, id='category'),
        pytest.param({'created_ts': NOW.isoformat()}, id='created-ts'),
    ],
)
def test_lesson_update_of_a_field_outside_the_allowed_set_is_refused(lesson_store, changes):
    records, namespace = lesson_store
    lesson = make_lesson()
    records.put_lesson(namespace, lesson)
    with pytest.raises(InvalidLessonRecordError):
        records.update_lesson(namespace, lesson['lesson_id'], expected_status='open', **changes)
    assert records.get_lesson(namespace, lesson['lesson_id']) == lesson


def test_lesson_update_whose_result_is_invalid_is_refused_and_changes_nothing(lesson_store):
    records, namespace = lesson_store
    lesson = make_lesson()
    records.put_lesson(namespace, lesson)
    with pytest.raises(InvalidLessonRecordError):
        records.update_lesson(namespace, lesson['lesson_id'], expected_status='open', muted_until='soon')
    assert records.get_lesson(namespace, lesson['lesson_id']) == lesson


def test_lesson_update_of_an_unknown_id_is_a_key_error(lesson_store):
    records, namespace = lesson_store
    with pytest.raises(KeyError):
        records.update_lesson(namespace, 'd' * 32, expected_status='open', status='closed')


# -- delete of closed lessons -----------------------------------------------------


def test_lesson_delete_closed_before_deletes_only_closed_lessons_strictly_before_the_cutoff(
    lesson_store,
):
    records, namespace = lesson_store
    cutoff = NOW - timedelta(days=90)
    old_closed = make_lesson(
        status='closed', closed_ts=(cutoff - timedelta(days=1)).isoformat()
    )
    at_cutoff = make_lesson(status='closed', closed_ts=cutoff.isoformat())
    recent_closed = make_lesson(
        status='closed', closed_ts=(NOW - timedelta(days=10)).isoformat()
    )
    old_open = make_lesson(
        status='open', created_ts=(cutoff - timedelta(days=200)).isoformat()
    )
    for lesson in (old_closed, at_cutoff, recent_closed, old_open):
        records.put_lesson(namespace, lesson)
    assert records.delete_lessons_closed_before(namespace, cutoff) == 1
    survivors = {row['lesson_id'] for row in records.list_lessons(namespace)}
    assert survivors == {at_cutoff['lesson_id'], recent_closed['lesson_id'], old_open['lesson_id']}


def test_lesson_delete_stops_at_its_limit(lesson_store):
    records, namespace = lesson_store
    for days in (10, 9, 8):
        closed_at = (NOW - timedelta(days=days)).isoformat()
        records.put_lesson(namespace, make_lesson(status='closed', closed_ts=closed_at))
    assert records.delete_lessons_closed_before(namespace, NOW, limit=2) == 2
    assert len(records.list_lessons(namespace)) == 1


def test_lesson_delete_naive_cutoff_is_refused(lesson_store):
    records, namespace = lesson_store
    with pytest.raises(NaiveCutoffError):
        records.delete_lessons_closed_before(namespace, datetime(2026, 12, 1))


# -- per-team learning state -------------------------------------------------------


def test_lesson_state_of_an_unseen_team_is_the_default(lesson_store):
    records, namespace = lesson_store
    assert records.get_rule_learning_state(namespace, 'core') == {
        'team': 'core',
        'last_assign_ts': None,
        'draft_ts': [],
        'last_notify_ts': None,
    }


def test_lesson_state_round_trips(lesson_store):
    records, namespace = lesson_store
    state = make_state(
        last_assign_ts=NOW.isoformat(),
        draft_ts=[NOW.isoformat(), (NOW + timedelta(hours=1)).isoformat()],
        last_notify_ts=NOW.isoformat(),
    )
    records.put_rule_learning_state(namespace, 'core', state)
    assert records.get_rule_learning_state(namespace, 'core') == state


def test_lesson_state_draft_ts_at_its_bound_is_accepted(lesson_store):
    records, namespace = lesson_store
    state = make_state(draft_ts=[NOW.isoformat()] * 50)
    records.put_rule_learning_state(namespace, 'core', state)
    assert records.get_rule_learning_state(namespace, 'core') == state


def test_lesson_state_with_too_many_draft_timestamps_is_refused_and_nothing_is_written(
    lesson_store,
):
    records, namespace = lesson_store
    with pytest.raises(InvalidLessonRecordError):
        records.put_rule_learning_state(
            namespace, 'core', make_state(draft_ts=[NOW.isoformat()] * TOO_MANY_DRAFTS)
        )
    assert records.get_rule_learning_state(namespace, 'core') == make_state()


@pytest.mark.parametrize(
    'state',
    [
        pytest.param(make_state('other'), id='team-mismatch'),
        pytest.param({**make_state(), 'extra': 1}, id='extra-field'),
        pytest.param({k: v for k, v in make_state().items() if k != 'draft_ts'}, id='missing-field'),
        pytest.param(make_state(draft_ts=[NOW.replace(tzinfo=None).isoformat()]), id='naive-draft'),
        pytest.param(make_state(last_assign_ts='yesterday'), id='bad-last-assign'),
    ],
)
def test_lesson_invalid_state_is_refused_and_nothing_is_written(lesson_store, state):
    records, namespace = lesson_store
    with pytest.raises(InvalidLessonRecordError):
        records.put_rule_learning_state(namespace, 'core', state)
    assert records.get_rule_learning_state(namespace, 'core') == make_state()


# -- namespaces ------------------------------------------------------------------


def test_other_namespace_lessons_and_state_never_appear(
    lesson_store, lesson_serves_other_namespaces
):
    records, namespace = lesson_store
    if not lesson_serves_other_namespaces:
        with pytest.raises(UnknownNamespaceError):
            records.list_lessons(OTHER_NAMESPACE)
        return
    records.put_lesson(OTHER_NAMESPACE, make_lesson())
    records.put_rule_learning_state(OTHER_NAMESPACE, 'core', make_state(draft_ts=[NOW.isoformat()]))
    assert records.list_lessons(namespace) == []
    assert records.get_rule_learning_state(namespace, 'core') == make_state()
    assert records.list_lessons(OTHER_NAMESPACE) != []
