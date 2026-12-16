"""The correction-signal capability of the in-memory record store (ADR 0018).

Mixed into :class:`pipeline.store_memory.InMemoryRecordStore`, which owns the
lock. Signals are not transactional: each call is one write, so none joins the
store's undo log. Every row is copied on the way in and on the way out, so a
caller never holds a reference into the store.
"""

from __future__ import annotations

import copy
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
