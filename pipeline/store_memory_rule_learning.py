"""The correction-signal capability of the in-memory record store (ADR 0018).

Mixed into :class:`pipeline.store_memory.InMemoryRecordStore`, which owns the
lock. Signals are not transactional: each call is one write, so none joins the
store's undo log. Every row is copied on the way in and on the way out, so a
caller never holds a reference into the store.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from pipeline.rule_learning_records import (
    DEFAULT_PRUNE_LIMIT,
    DEFAULT_SIGNAL_LIMIT,
    DuplicateSignalError,
    apply_assignment,
    select_signals,
    split_by_age,
    validate_assignment_request,
    validate_list_args,
    validate_new_signal,
    validate_prune_args,
)
from pipeline.rule_lesson_records import (
    DEFAULT_LESSON_LIMIT,
    DuplicateLessonError,
    apply_lesson_update,
    default_learning_state,
    select_lessons,
    split_closed_before,
    validate_learning_state,
    validate_lesson,
    validate_lesson_id,
    validate_list_lessons_args,
    validate_team,
    validate_update_request,
)
from pipeline.rule_proposal_records import (
    DEFAULT_PROPOSAL_LIMIT,
    DuplicateProposalError,
    check_expirable,
    select_proposals,
    split_proposals,
    validate_list_proposals_args,
    validate_new_proposal,
)
from pipeline.store_records import validate_namespace


class MemoryCorrectionSignalsMixin:
    """The correction-signal methods of :class:`pipeline.store_memory.InMemoryRecordStore`."""

    _lock: Any

    def _signal_table(self) -> dict[str, list[dict]]:
        """Return the per-namespace signal lists, created on first use.

        Created lazily here rather than in the host's ``__init__``, so a store
        that never uses the capability carries no extra state.
        """
        return self.__dict__.setdefault('_correction_signals', {})

    def append_correction_signal(self, namespace: str, record: dict) -> None:
        """Record one correction signal in ``namespace``; a repeated id is refused."""
        validate_namespace(namespace)
        validate_new_signal(record)
        with self._lock:
            rows = self._signal_table().setdefault(namespace, [])
            if any(row['signal_id'] == record['signal_id'] for row in rows):
                raise DuplicateSignalError('correction signal id already recorded')
            rows.append(copy.deepcopy(record))

    def list_correction_signals(
        self,
        namespace: str,
        *,
        team: str | None = None,
        since: datetime | None = None,
        unassigned_only: bool = False,
        limit: int = DEFAULT_SIGNAL_LIMIT,
    ) -> list[dict]:
        """Return the matching signals in ``namespace``, oldest first."""
        validate_namespace(namespace)
        validate_list_args(since, limit)
        with self._lock:
            rows = self._signal_table().get(namespace, [])
            return select_signals(
                rows, team=team, since=since, unassigned_only=unassigned_only, limit=limit
            )

    def assign_correction_signal(
        self,
        namespace: str,
        signal_id: str,
        *,
        assignment: str,
        lesson_id: str | None = None,
    ) -> None:
        """Assign a recorded signal once; an unknown id raises ``KeyError``."""
        validate_namespace(namespace)
        validate_assignment_request(assignment, lesson_id)
        with self._lock:
            for row in self._signal_table().get(namespace, []):
                if row['signal_id'] == signal_id:
                    apply_assignment(row, assignment, lesson_id)
                    return
        raise KeyError('unknown correction signal')

    def prune_correction_signals(
        self, namespace: str, older_than: datetime, limit: int = DEFAULT_PRUNE_LIMIT
    ) -> int:
        """Delete up to ``limit`` signals strictly older than ``older_than``; return the count."""
        validate_prune_args(namespace, older_than, limit)
        with self._lock:
            table = self._signal_table()
            kept, dropped = split_by_age(table.get(namespace, []), older_than, limit)
            if dropped:
                table[namespace] = kept
            return dropped


class MemoryLessonRecordsMixin:
    """The rule-lesson methods of :class:`pipeline.store_memory.InMemoryRecordStore`.

    Like the signal methods, lessons and learning state are not transactional:
    each call is one write, so none joins the store's undo log.
    """

    _lock: Any

    def _lesson_table(self, namespace: str) -> dict[str, dict]:
        """Return the lessons of ``namespace`` keyed by id, created on first use."""
        return self.__dict__.setdefault('_rule_lessons', {}).setdefault(namespace, {})

    def _state_table(self, namespace: str) -> dict[str, dict]:
        """Return the learning state of ``namespace`` keyed by team, created on first use."""
        return self.__dict__.setdefault('_rule_learning_states', {}).setdefault(namespace, {})

    def put_lesson(self, namespace: str, record: dict) -> None:
        """Record one lesson in ``namespace``; a repeated id is refused."""
        validate_namespace(namespace)
        validate_lesson(record)
        with self._lock:
            table = self._lesson_table(namespace)
            if record['lesson_id'] in table:
                raise DuplicateLessonError('lesson id already recorded')
            table[record['lesson_id']] = copy.deepcopy(record)

    def get_lesson(self, namespace: str, lesson_id: str) -> dict | None:
        """Return a copy of the lesson with ``lesson_id``, or ``None`` when there is none."""
        validate_namespace(namespace)
        validate_lesson_id(lesson_id)
        with self._lock:
            row = self._lesson_table(namespace).get(lesson_id)
            return None if row is None else copy.deepcopy(row)

    def list_lessons(
        self,
        namespace: str,
        *,
        team: str | None = None,
        statuses: Iterable[str] | None = None,
        limit: int = DEFAULT_LESSON_LIMIT,
    ) -> list[dict]:
        """Return the matching lessons in ``namespace``, oldest first."""
        validate_namespace(namespace)
        selected = validate_list_lessons_args(team=team, statuses=statuses, limit=limit)
        with self._lock:
            rows = list(self._lesson_table(namespace).values())
            return select_lessons(rows, team=team, statuses=selected, limit=limit)

    def update_lesson(
        self, namespace: str, lesson_id: str, *, expected_status: str, **changes: Any
    ) -> dict:
        """Change a lesson's allowed fields if its status is ``expected_status``; return the result."""
        validate_namespace(namespace)
        validate_lesson_id(lesson_id)
        validate_update_request(expected_status, changes)
        with self._lock:
            table = self._lesson_table(namespace)
            row = table.get(lesson_id)
            if row is None:
                raise KeyError('unknown lesson')
            updated = apply_lesson_update(row, expected_status, changes)
            table[lesson_id] = updated
            return copy.deepcopy(updated)

    def delete_lessons_closed_before(
        self, namespace: str, cutoff: datetime, limit: int = DEFAULT_PRUNE_LIMIT
    ) -> int:
        """Delete up to ``limit`` closed lessons closed strictly before ``cutoff``; return the count."""
        validate_prune_args(namespace, cutoff, limit)
        with self._lock:
            table = self._lesson_table(namespace)
            kept, dropped = split_closed_before(list(table.values()), cutoff, limit)
            if dropped:
                table.clear()
                table.update({row['lesson_id']: row for row in kept})
            return dropped

    def get_rule_learning_state(self, namespace: str, team: str) -> dict:
        """Return a copy of ``team``'s learning state, or the default when none is stored."""
        validate_namespace(namespace)
        validate_team(team)
        with self._lock:
            state = self._state_table(namespace).get(team)
            return default_learning_state(team) if state is None else copy.deepcopy(state)

    def put_rule_learning_state(self, namespace: str, team: str, state: dict) -> None:
        """Store ``team``'s learning state, replacing any earlier one."""
        validate_namespace(namespace)
        validate_learning_state(team, state)
        with self._lock:
            self._state_table(namespace)[team] = copy.deepcopy(state)


class MemoryRuleProposalsMixin:
    """The rule-proposal methods of :class:`pipeline.store_memory.InMemoryRecordStore`.

    Proposals are not transactional: each call is one write, so none joins the
    store's undo log.
    """

    _lock: Any

    def _proposal_table(self, namespace: str) -> list[dict]:
        """Return the proposals of ``namespace`` in append order, created on first use."""
        return self.__dict__.setdefault('_rule_proposals', {}).setdefault(namespace, [])

    def _find_proposal(self, namespace: str, proposal_id: str) -> dict:
        for row in self._proposal_table(namespace):
            if row['proposal_id'] == proposal_id:
                return row
        raise KeyError('unknown rule proposal')

    def append_rule_proposal(self, namespace: str, record: dict) -> None:
        """Record one proposal in ``namespace``; a repeated id is refused."""
        validate_namespace(namespace)
        validate_new_proposal(record)
        with self._lock:
            rows = self._proposal_table(namespace)
            if any(row['proposal_id'] == record['proposal_id'] for row in rows):
                raise DuplicateProposalError('rule proposal id already recorded')
            rows.append(copy.deepcopy(record))

    def list_rule_proposals(
        self,
        namespace: str,
        *,
        team: str | None = None,
        statuses: Iterable[str] | None = None,
        since: datetime | None = None,
        limit: int = DEFAULT_PROPOSAL_LIMIT,
    ) -> list[dict]:
        """Return the matching proposals in ``namespace``, newest first."""
        validate_namespace(namespace)
        wanted = None if statuses is None else tuple(statuses)
        validate_list_proposals_args(wanted, since, limit)
        selected = None if wanted is None else frozenset(wanted)
        with self._lock:
            rows = self._proposal_table(namespace)
            return select_proposals(
                rows, team=team, statuses=selected, since=since, limit=limit
            )

    def mark_rule_proposal_delivered(self, namespace: str, proposal_id: str) -> None:
        """Record that the sink has a copy; repeating it changes nothing. An unknown id raises ``KeyError``."""
        validate_namespace(namespace)
        with self._lock:
            self._find_proposal(namespace, proposal_id)['delivered'] = True

    def expire_rule_proposal(self, namespace: str, proposal_id: str) -> None:
        """Expire a pending, undelivered proposal; any other state is refused."""
        validate_namespace(namespace)
        with self._lock:
            row = self._find_proposal(namespace, proposal_id)
            check_expirable(row)
            row['status'] = 'expired'

    def prune_rule_proposals(
        self, namespace: str, older_than: datetime, limit: int = DEFAULT_PRUNE_LIMIT
    ) -> int:
        """Delete up to ``limit`` prunable proposals strictly older than ``older_than``; return the count."""
        validate_prune_args(namespace, older_than, limit)
        with self._lock:
            table = self._proposal_table(namespace)
            kept, dropped = split_proposals(table, older_than, limit)
            if dropped:
                table[:] = kept
            return dropped
