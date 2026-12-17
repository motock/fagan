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
from pipeline.rule_proposal_records import (
    MAX_EVIDENCE,
    RATIONALE_MAX,
    RULE_TEXT_MAX,
    DuplicateProposalError,
    InvalidProposalRecordError,
    ProposalStatusConflictError,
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


# -- rule proposals (ADR 0018, decisions 7 and 12) ----------------------------
# A store that offers rule proposals overrides ``proposal_store``; any other store
# skips these cases, as it skips the lesson cases above.

PROPOSAL_OLD = NOW - timedelta(days=100)
PROPOSAL_CUTOFF = NOW - timedelta(days=90)


@pytest.fixture
def proposal_store():
    """Yield ``(capability, namespace)`` for a store that offers rule proposals; skip otherwise."""
    pytest.skip('store does not offer rule proposals')


@pytest.fixture
def proposal_serves_other_namespaces():
    """Whether the store under test serves a second namespace (the default)."""
    return True


def make_proposal(when=NOW, **changes):
    """Return a valid pending rule proposal stamped ``when``, with ``changes`` applied."""
    record = {
        'proposal_id': uuid4().hex,
        'ts': when.isoformat(),
        'team': 'core',
        'repo': 'github.com/acme/app',
        'lesson_id': LESSON_ID,
        'status': 'pending',
        'scope': 'team',
        'target_file': 'docs/testing.md',
        'target_sha256': 'c' * 64,
        'category': 'testing',
        'rule_text': 'Name each test module after the module it covers.',
        'rationale': 'Three reviews asked for it this month.',
        'evidence': [uuid4().hex],
        'reason_tokens': [],
        'model': 'claude-haiku-5-5',
        'prompt_sha256': 'd' * 64,
        'policy_misses': 0,
        'delivered': False,
    }
    record.update(changes)
    return record


def make_refused_proposal(when=NOW, **changes):
    """Return a valid guard-refused proposal: no text, no rationale, and its reason tokens."""
    record = make_proposal(when, status='refused_guard', rule_text=None, rationale=None)
    record['reason_tokens'] = ['secret_like']
    record.update(changes)
    return record


# -- store, list and status ----------------------------------------------------


def test_proposal_append_then_list_returns_the_record(proposal_store):
    records, namespace = proposal_store
    proposal = make_proposal()
    records.append_rule_proposal(namespace, proposal)
    assert records.list_rule_proposals(namespace) == [proposal]


def test_proposal_list_is_newest_first_and_honours_limit(proposal_store):
    records, namespace = proposal_store
    older = make_proposal(NOW - timedelta(hours=2))
    middle = make_proposal(NOW - timedelta(hours=1))
    newest = make_proposal(NOW)
    for proposal in (older, newest, middle):
        records.append_rule_proposal(namespace, proposal)
    assert records.list_rule_proposals(namespace) == [newest, middle, older]
    assert records.list_rule_proposals(namespace, limit=2) == [newest, middle]


def test_proposal_list_filters_by_team_statuses_and_since(proposal_store):
    records, namespace = proposal_store
    pending = make_proposal(NOW)
    refused = make_refused_proposal(NOW - timedelta(days=1))
    other_team = make_proposal(NOW, team='platform')
    records.append_rule_proposal(namespace, pending)
    records.append_rule_proposal(namespace, refused)
    records.append_rule_proposal(namespace, other_team)
    assert records.list_rule_proposals(namespace, team='core', statuses=['pending']) == [pending]
    assert records.list_rule_proposals(namespace, statuses=['refused_guard']) == [refused]
    assert records.list_rule_proposals(namespace, since=NOW - timedelta(hours=1)) == [
        other_team,
        pending,
    ]


def test_proposal_repeated_id_is_refused_and_the_first_is_kept(proposal_store):
    records, namespace = proposal_store
    first = make_proposal()
    records.append_rule_proposal(namespace, first)
    with pytest.raises(DuplicateProposalError):
        records.append_rule_proposal(namespace, make_proposal(proposal_id=first['proposal_id']))
    assert records.list_rule_proposals(namespace) == [first]


def test_proposal_boundary_values_are_accepted(proposal_store):
    records, namespace = proposal_store
    boundary = make_proposal(
        rule_text='r' * RULE_TEXT_MAX,
        rationale='t' * RATIONALE_MAX,
        evidence=[uuid4().hex for _ in range(MAX_EVIDENCE)],
        target_file='f' * 100,
        policy_misses=0,
    )
    records.append_rule_proposal(namespace, boundary)
    assert records.list_rule_proposals(namespace) == [boundary]


def test_proposal_new_file_target_and_no_rationale_are_accepted(proposal_store):
    records, namespace = proposal_store
    new_file = make_proposal(target_file=None, target_sha256='', rationale=None)
    records.append_rule_proposal(namespace, new_file)
    assert records.list_rule_proposals(namespace) == [new_file]


def test_refused_guard_stores_its_reason_tokens_and_no_text(proposal_store):
    records, namespace = proposal_store
    refused = make_refused_proposal()
    records.append_rule_proposal(namespace, refused)
    assert records.list_rule_proposals(namespace, statuses=['refused_guard']) == [refused]


@pytest.mark.parametrize(
    'changes',
    [
        {'rule_text': 'r' * (RULE_TEXT_MAX + 1)},
        {'rule_text': None},
        {'rationale': 't' * (RATIONALE_MAX + 1)},
        {'evidence': [uuid4().hex for _ in range(MAX_EVIDENCE + 1)]},
        {'evidence': []},
        {'evidence': ['not-a-signal-id']},
        {'reason_tokens': ['secret_like']},
        {'delivered': True},
        {'status': 'delivered'},
        {'scope': 'org'},
        {'category': 'unknown'},
        {'target_sha256': 'C' * 64},
        {'target_sha256': 'c' * 63},
        {'prompt_sha256': 'd' * 65},
        {'target_file': 'f' * 101},
        {'model': 'm' * 201},
        {'policy_misses': -1},
        {'policy_misses': True},
        {'proposal_id': 'not-hex'},
        {'lesson_id': 'b' * 31},
        {'team': ''},
        {'repo': 'not a repo'},
        {'ts': NOW.replace(tzinfo=None).isoformat()},
        {'reason_tokens': ['Has Spaces and text']},
    ],
)
def test_proposal_invalid_pending_record_is_refused_and_nothing_is_written(
    proposal_store, changes
):
    records, namespace = proposal_store
    with pytest.raises(InvalidProposalRecordError):
        records.append_rule_proposal(namespace, make_proposal(**changes))
    assert records.list_rule_proposals(namespace) == []


@pytest.mark.parametrize(
    'changes',
    [
        {'rule_text': 'text that must not be stored'},
        {'rationale': 'a rationale that must not be stored'},
        {'reason_tokens': []},
        {'evidence': [uuid4().hex for _ in range(MAX_EVIDENCE + 1)]},
    ],
)
def test_proposal_invalid_refused_guard_record_is_refused(proposal_store, changes):
    records, namespace = proposal_store
    with pytest.raises(InvalidProposalRecordError):
        records.append_rule_proposal(namespace, make_refused_proposal(**changes))
    assert records.list_rule_proposals(namespace) == []


def test_proposal_missing_and_extra_fields_are_refused(proposal_store):
    records, namespace = proposal_store
    missing = make_proposal()
    del missing['model']
    with pytest.raises(InvalidProposalRecordError):
        records.append_rule_proposal(namespace, missing)
    extra = make_proposal(surprise='x')
    with pytest.raises(InvalidProposalRecordError):
        records.append_rule_proposal(namespace, extra)
    assert records.list_rule_proposals(namespace) == []


def test_proposal_refusal_names_the_field_and_never_its_text(proposal_store):
    records, namespace = proposal_store
    secret_text = 'x' * (RULE_TEXT_MAX + 1)
    with pytest.raises(InvalidProposalRecordError) as refusal:
        records.append_rule_proposal(namespace, make_proposal(rule_text=secret_text))
    assert 'rule_text' in str(refusal.value)
    assert secret_text not in str(refusal.value)


def test_proposal_list_bad_arguments_are_refused(proposal_store):
    records, namespace = proposal_store
    with pytest.raises(ValueError):
        records.list_rule_proposals(namespace, statuses=['accepted'])
    with pytest.raises(ValueError):
        records.list_rule_proposals(namespace, since=NOW.replace(tzinfo=None))
    for limit in (0, 501, True):
        with pytest.raises(ValueError):
            records.list_rule_proposals(namespace, limit=limit)


@pytest.mark.parametrize('limit', [1, 500])
def test_proposal_list_limit_at_each_bound_is_accepted(proposal_store, limit):
    records, namespace = proposal_store
    records.append_rule_proposal(namespace, make_proposal())
    assert len(records.list_rule_proposals(namespace, limit=limit)) == 1


def test_proposal_mark_delivered_twice_is_fine(proposal_store):
    records, namespace = proposal_store
    proposal = make_proposal()
    records.append_rule_proposal(namespace, proposal)
    records.mark_rule_proposal_delivered(namespace, proposal['proposal_id'])
    records.mark_rule_proposal_delivered(namespace, proposal['proposal_id'])
    (listed,) = records.list_rule_proposals(namespace)
    assert listed['delivered'] is True


def test_proposal_mark_unknown_id_is_a_key_error(proposal_store):
    records, namespace = proposal_store
    with pytest.raises(KeyError):
        records.mark_rule_proposal_delivered(namespace, 'e' * 32)


def test_proposal_expire_pending_undelivered_becomes_expired(proposal_store):
    records, namespace = proposal_store
    proposal = make_proposal()
    records.append_rule_proposal(namespace, proposal)
    records.expire_rule_proposal(namespace, proposal['proposal_id'])
    (listed,) = records.list_rule_proposals(namespace)
    assert listed['status'] == 'expired'


@pytest.mark.parametrize('make', [make_refused_proposal, make_proposal])
def test_proposal_expire_is_refused_for_delivered_or_refused_records(proposal_store, make):
    records, namespace = proposal_store
    proposal = make()
    records.append_rule_proposal(namespace, proposal)
    if proposal['status'] == 'pending':
        records.mark_rule_proposal_delivered(namespace, proposal['proposal_id'])
    with pytest.raises(ProposalStatusConflictError):
        records.expire_rule_proposal(namespace, proposal['proposal_id'])
    (listed,) = records.list_rule_proposals(namespace)
    assert listed['status'] == proposal['status']


def test_proposal_expire_of_an_expired_record_is_refused(proposal_store):
    records, namespace = proposal_store
    proposal = make_proposal()
    records.append_rule_proposal(namespace, proposal)
    records.expire_rule_proposal(namespace, proposal['proposal_id'])
    with pytest.raises(ProposalStatusConflictError):
        records.expire_rule_proposal(namespace, proposal['proposal_id'])


def test_proposal_expire_unknown_id_is_a_key_error(proposal_store):
    records, namespace = proposal_store
    with pytest.raises(KeyError):
        records.expire_rule_proposal(namespace, 'e' * 32)


# -- prune ---------------------------------------------------------------------


def test_proposal_prune_leaves_undelivered_pending_records(proposal_store):
    records, namespace = proposal_store
    undelivered = make_proposal(PROPOSAL_OLD)
    delivered = make_proposal(PROPOSAL_OLD)
    refused = make_refused_proposal(PROPOSAL_OLD)
    expired = make_proposal(PROPOSAL_OLD)
    fresh = make_proposal(NOW)
    for proposal in (undelivered, delivered, refused, expired, fresh):
        records.append_rule_proposal(namespace, proposal)
    records.mark_rule_proposal_delivered(namespace, delivered['proposal_id'])
    records.expire_rule_proposal(namespace, expired['proposal_id'])
    assert records.prune_rule_proposals(namespace, PROPOSAL_CUTOFF) == 3
    assert records.list_rule_proposals(namespace) == [fresh, undelivered]


def test_proposal_prune_stops_at_its_limit(proposal_store):
    records, namespace = proposal_store
    for _ in range(3):
        records.append_rule_proposal(namespace, make_refused_proposal(PROPOSAL_OLD))
    assert records.prune_rule_proposals(namespace, PROPOSAL_CUTOFF, limit=2) == 2
    assert len(records.list_rule_proposals(namespace)) == 1


def test_proposal_prune_naive_cutoff_or_zero_limit_is_refused(proposal_store):
    records, namespace = proposal_store
    with pytest.raises(NaiveCutoffError):
        records.prune_rule_proposals(namespace, PROPOSAL_CUTOFF.replace(tzinfo=None))
    with pytest.raises(ValueError):
        records.prune_rule_proposals(namespace, PROPOSAL_CUTOFF, limit=0)


# -- namespaces ----------------------------------------------------------------


def test_other_namespace_proposals_never_appear(proposal_store, proposal_serves_other_namespaces):
    records, namespace = proposal_store
    if not proposal_serves_other_namespaces:
        with pytest.raises(UnknownNamespaceError):
            records.list_rule_proposals(OTHER_NAMESPACE)
        return
    records.append_rule_proposal(OTHER_NAMESPACE, make_proposal())
    assert records.list_rule_proposals(namespace) == []
    assert records.list_rule_proposals(OTHER_NAMESPACE) != []
