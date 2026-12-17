"""Lesson counting and lifecycle (ADR 0018, decisions 3, 4, 5, 10 and 15).

Each test runs against core's in-memory store: ``rule_lesson_count._server_store``
and the settings reader's ``settings_store._store`` both resolve to it, so the
threshold and the lifecycle read the same records.
Time is a fixed ``NOW``; no test reads the clock, the network or a model.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from pipeline import rule_lesson_count, settings_store
from pipeline.rule_lesson_count import (
    LessonCount,
    at_threshold,
    lesson_counts,
    narrowed_repo,
    run_lifecycle,
    threshold,
)
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_records import DEFAULT_NAMESPACE
from pipeline.testing.store_conformance_rule_learning import make_lesson, make_signal

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
TEAM = 'core'
LESSON = 'a' * 32
MIN_KEY = 'rule_proposal_min_occurrences'
WINDOW_KEY = 'rule_proposal_window_days'


class _ServerStore:
    """The server's store exposes its record view through ``records()``, as the real one does."""

    def __init__(self, records):
        self._records = records

    def records(self):
        return self._records


@pytest.fixture
def store(monkeypatch):
    memory = InMemoryRecordStore()
    view = _ServerStore(memory)
    monkeypatch.setattr(rule_lesson_count, '_server_store', lambda: view)
    monkeypatch.setattr(settings_store, '_store', view)
    return memory


def ago(days: int) -> datetime:
    return NOW - timedelta(days=days)


def add_signal(
    store,
    when,
    *,
    story='csc-01',
    plan='plan-a',
    originator='reviewer',
    repo='github.com/acme/app',
    assignment='lesson',
    lesson_id=LESSON,
):
    """Append one signal and assign it (when ``assignment`` is given), as the triage path does."""
    record = make_signal(
        when=when, plan=plan, story_key=story, originator=originator, repo=repo
    )
    store.append_correction_signal(DEFAULT_NAMESPACE, record)
    if assignment is not None:
        store.assign_correction_signal(
            DEFAULT_NAMESPACE,
            record['signal_id'],
            assignment=assignment,
            lesson_id=lesson_id,
        )
    return record


def counted(store, window_days=30):
    return lesson_counts(
        store.list_correction_signals(DEFAULT_NAMESPACE),
        LESSON,
        now=NOW,
        window_days=window_days,
    )


def set_team_setting(store, values):
    store.put_settings(DEFAULT_NAMESPACE, 'team', TEAM, '', values, [], 'test', None)


def fake_settings(monkeypatch, values):
    def fake(key, *, namespace, team, repo, org='', request=None):
        return {'value': values[key]}

    monkeypatch.setattr(rule_lesson_count, 'effective_setting', fake)


# -- threshold: the team's settings, clamped to the ADR bounds ---------------------


def test_threshold_is_the_defaults_when_the_team_sets_nothing(store):
    assert threshold(DEFAULT_NAMESPACE, TEAM) == (3, 30)


def test_threshold_reads_the_team_window_setting(store):
    set_team_setting(store, {WINDOW_KEY: 7})
    assert threshold(DEFAULT_NAMESPACE, TEAM) == (3, 7)


def test_threshold_raises_a_stored_occurrence_floor_of_two_to_three(monkeypatch):
    fake_settings(monkeypatch, {MIN_KEY: 2, WINDOW_KEY: 30})
    assert threshold(DEFAULT_NAMESPACE, TEAM) == (3, 30)


def test_threshold_cuts_a_stored_window_of_120_to_90(monkeypatch):
    fake_settings(monkeypatch, {MIN_KEY: 3, WINDOW_KEY: 120})
    assert threshold(DEFAULT_NAMESPACE, TEAM) == (3, 90)


def test_threshold_gives_the_defaults_for_a_value_that_is_not_an_integer(monkeypatch):
    fake_settings(monkeypatch, {MIN_KEY: 'five', WINDOW_KEY: True})
    assert threshold(DEFAULT_NAMESPACE, TEAM) == (3, 30)


def test_threshold_gives_the_defaults_when_the_setting_read_fails(monkeypatch):
    def broken(key, *, namespace, team, repo, org='', request=None):
        raise RuntimeError('store down')

    monkeypatch.setattr(rule_lesson_count, 'effective_setting', broken)
    assert threshold(DEFAULT_NAMESPACE, TEAM) == (3, 30)


# -- counting and the threshold ---------------------------------------------------


def test_three_stories_from_two_originators_in_the_window_reach_the_threshold(store):
    add_signal(store, ago(1), story='csc-01', originator='reviewer')
    add_signal(store, ago(2), story='csc-02', originator='reviewer')
    add_signal(store, ago(3), story='csc-03', originator='ci')
    count = counted(store)
    assert count.stories == 3
    assert count.originators == 2
    assert at_threshold(count, 3) is True


def test_several_signals_on_one_story_count_once_toward_occurrences(store):
    add_signal(store, ago(1), story='csc-01', originator='reviewer')
    add_signal(store, ago(2), story='csc-01', originator='ci')
    add_signal(store, ago(3), story='csc-02', originator='reviewer')
    count = counted(store)
    assert count.occurrences == 2
    assert count.stories == 2
    assert at_threshold(count, 3) is False


def test_three_stories_from_one_originator_do_not_reach_the_threshold(store):
    for index, story in enumerate(('csc-01', 'csc-02', 'csc-03')):
        add_signal(store, ago(index + 1), story=story, originator='reviewer')
    count = counted(store)
    assert count.stories == 3
    assert count.originators == 1
    assert at_threshold(count, 3) is False


def test_a_signal_older_than_the_window_is_excluded(store):
    add_signal(store, ago(31), story='csc-03', originator='ci')
    add_signal(store, ago(1), story='csc-01', originator='reviewer')
    add_signal(store, ago(2), story='csc-02', originator='reviewer')
    count = counted(store, window_days=30)
    assert count.stories == 2


def test_a_seven_day_window_counts_only_the_last_seven_days(store):
    add_signal(store, ago(1), story='csc-01')
    add_signal(store, ago(10), story='csc-02')
    add_signal(store, ago(20), story='csc-03', originator='ci')
    count = counted(store, window_days=7)
    assert count.stories == 1


def test_a_signal_that_is_not_assigned_to_the_lesson_is_not_counted(store):
    add_signal(store, ago(1), story='csc-01', assignment=None)
    add_signal(store, ago(2), story='csc-02')
    count = counted(store)
    assert count.stories == 1


def test_five_occurrence_setting_is_not_met_by_four_stories(store):
    set_team_setting(store, {MIN_KEY: 5})
    for index in range(4):
        add_signal(store, ago(index + 1), story=f'csc-0{index + 1}', originator='reviewer')
    min_occurrences, _window = threshold(DEFAULT_NAMESPACE, TEAM)
    assert min_occurrences == 5
    assert at_threshold(counted(store), min_occurrences) is False


def test_five_occurrence_setting_is_met_by_five_stories(store):
    set_team_setting(store, {MIN_KEY: 5})
    for index in range(5):
        originator = 'reviewer' if index % 2 == 0 else 'ci'
        add_signal(store, ago(index + 1), story=f'csc-0{index + 1}', originator=originator)
    min_occurrences, _window = threshold(DEFAULT_NAMESPACE, TEAM)
    assert at_threshold(counted(store), min_occurrences) is True


def test_policy_miss_signals_count_only_toward_policy_misses(store):
    add_signal(store, ago(1), story='csc-01', originator='reviewer')
    add_signal(store, ago(2), story='csc-02', originator='reviewer')
    add_signal(store, ago(3), story='csc-03', originator='ci', assignment='policy_miss')
    count = counted(store)
    assert count.policy_misses == 1
    assert count.stories == 2
    assert count.occurrences == 2
    assert count.originators == 1
    assert at_threshold(count, 3) is False


def test_at_threshold_needs_three_stories_whatever_the_setting():
    count = LessonCount(occurrences=2, stories=2, originators=2, policy_misses=0, repos=1)
    assert at_threshold(count, 2) is False


def test_at_threshold_needs_two_originators_whatever_the_setting():
    count = LessonCount(occurrences=3, stories=3, originators=1, policy_misses=0, repos=1)
    assert at_threshold(count, 3) is False


# -- narrowed_repo ----------------------------------------------------------------


def test_narrowed_repo_is_the_one_repo_every_signal_names():
    signals = [
        make_signal(repo='github.com/acme/app'),
        make_signal(repo='github.com/acme/app'),
    ]
    assert narrowed_repo(signals) == 'github.com/acme/app'


def test_narrowed_repo_is_team_wide_when_the_repos_differ():
    signals = [
        make_signal(repo='github.com/acme/app'),
        make_signal(repo='github.com/acme/api'),
    ]
    assert narrowed_repo(signals) == ''


def test_narrowed_repo_is_team_wide_when_any_signal_names_no_repo():
    signals = [
        make_signal(repo='github.com/acme/app'),
        make_signal(repo=''),
    ]
    assert narrowed_repo(signals) == ''


# -- run_lifecycle ----------------------------------------------------------------


def test_a_signal_91_days_old_is_pruned_and_one_89_days_old_is_kept(store):
    add_signal(store, ago(91), story='csc-01')
    kept = add_signal(store, ago(89), story='csc-02')
    counts = run_lifecycle(DEFAULT_NAMESPACE, TEAM, now=NOW)
    assert counts['signals_pruned'] == 1
    remaining = store.list_correction_signals(DEFAULT_NAMESPACE)
    assert [row['signal_id'] for row in remaining] == [kept['signal_id']]


@pytest.mark.parametrize('status', ['open', 'proposed'])
def test_a_lesson_whose_last_signal_is_91_days_old_is_closed(store, status):
    store.put_lesson(
        DEFAULT_NAMESPACE,
        make_lesson(
            lesson_id=LESSON,
            status=status,
            last_signal_ts=ago(91).isoformat(),
        ),
    )
    counts = run_lifecycle(DEFAULT_NAMESPACE, TEAM, now=NOW)
    closed = store.get_lesson(DEFAULT_NAMESPACE, LESSON)
    assert closed['status'] == 'closed'
    assert closed['closed_ts'] == NOW.isoformat()
    assert counts['lessons_closed'] == 1


def test_an_open_lesson_whose_last_signal_is_89_days_old_stays_open(store):
    store.put_lesson(
        DEFAULT_NAMESPACE,
        make_lesson(lesson_id=LESSON, status='open', last_signal_ts=ago(89).isoformat()),
    )
    counts = run_lifecycle(DEFAULT_NAMESPACE, TEAM, now=NOW)
    assert store.get_lesson(DEFAULT_NAMESPACE, LESSON)['status'] == 'open'
    assert counts['lessons_closed'] == 0


def test_a_muted_lesson_past_its_muted_until_is_reopened(store):
    store.put_lesson(
        DEFAULT_NAMESPACE,
        make_lesson(
            lesson_id=LESSON,
            status='muted',
            muted_until=ago(1).isoformat(),
        ),
    )
    counts = run_lifecycle(DEFAULT_NAMESPACE, TEAM, now=NOW)
    reopened = store.get_lesson(DEFAULT_NAMESPACE, LESSON)
    assert reopened['status'] == 'open'
    assert reopened['muted_until'] is None
    assert counts['lessons_unmuted'] == 1


def test_a_muted_lesson_before_its_muted_until_stays_muted(store):
    store.put_lesson(
        DEFAULT_NAMESPACE,
        make_lesson(
            lesson_id=LESSON,
            status='muted',
            muted_until=(NOW + timedelta(days=1)).isoformat(),
        ),
    )
    counts = run_lifecycle(DEFAULT_NAMESPACE, TEAM, now=NOW)
    assert store.get_lesson(DEFAULT_NAMESPACE, LESSON)['status'] == 'muted'
    assert counts['lessons_unmuted'] == 0


def test_a_lesson_closed_91_days_ago_is_deleted(store):
    store.put_lesson(
        DEFAULT_NAMESPACE,
        make_lesson(
            lesson_id=LESSON,
            status='closed',
            closed_ts=ago(91).isoformat(),
        ),
    )
    counts = run_lifecycle(DEFAULT_NAMESPACE, TEAM, now=NOW)
    assert store.get_lesson(DEFAULT_NAMESPACE, LESSON) is None
    assert counts['lessons_deleted'] == 1


def test_a_lesson_closed_89_days_ago_is_kept(store):
    store.put_lesson(
        DEFAULT_NAMESPACE,
        make_lesson(
            lesson_id=LESSON,
            status='closed',
            closed_ts=ago(89).isoformat(),
        ),
    )
    counts = run_lifecycle(DEFAULT_NAMESPACE, TEAM, now=NOW)
    assert store.get_lesson(DEFAULT_NAMESPACE, LESSON) is not None
    assert counts['lessons_deleted'] == 0


@pytest.mark.parametrize('status', ['never', 'accepted'])
def test_a_never_or_accepted_lesson_is_never_changed(store, status):
    store.put_lesson(
        DEFAULT_NAMESPACE,
        make_lesson(
            lesson_id=LESSON,
            status=status,
            last_signal_ts=ago(200).isoformat(),
        ),
    )
    run_lifecycle(DEFAULT_NAMESPACE, TEAM, now=NOW)
    assert store.get_lesson(DEFAULT_NAMESPACE, LESSON)['status'] == status


def test_a_store_without_the_capabilities_gives_all_zeros(monkeypatch):
    monkeypatch.setattr(rule_lesson_count, '_server_store', lambda: object())
    counts = run_lifecycle(DEFAULT_NAMESPACE, TEAM, now=NOW)
    assert counts == {
        'signals_pruned': 0,
        'lessons_closed': 0,
        'lessons_unmuted': 0,
        'lessons_deleted': 0,
    }


def test_a_failing_step_counts_zero_and_the_other_steps_still_run(store, monkeypatch):
    def broken(namespace, older_than, limit=10000):
        raise RuntimeError('prune failed')

    monkeypatch.setattr(store, 'prune_correction_signals', broken)
    store.put_lesson(
        DEFAULT_NAMESPACE,
        make_lesson(lesson_id=LESSON, status='open', last_signal_ts=ago(91).isoformat()),
    )
    counts = run_lifecycle(DEFAULT_NAMESPACE, TEAM, now=NOW)
    assert counts['signals_pruned'] == 0
    assert counts['lessons_closed'] == 1
