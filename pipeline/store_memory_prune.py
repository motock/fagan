"""``prune_namespace`` for the in-memory record store (ADR 0009, decision 7).

Mixed into :class:`pipeline.store_memory.InMemoryRecordStore`, which owns every
structure this module reads and writes. Each plan is pruned inside its own
``transaction``, as the namespace purge is, so a plan another writer holds stops
the call with :class:`pipeline.store_purge.NamespaceBusyError` and a repeat call
finishes the rest. The outbox is never pruned: an entry still queued is
undelivered, and delivery removes the entry (``ack_outbox``).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from pipeline.store_prune import (
    DEFAULT_PRUNE_LIMIT,
    is_older_than,
    validate_prune,
)
from pipeline.store_purge import NamespaceBusyError

#: How long a prune waits for a plan lock another writer holds. Zero: a prune
#: that meets a busy plan stops and reports it, and the caller repeats the call.
_PLAN_LOCK_WAIT_SECONDS = 0.0


class MemoryPruneMixin:
    """The age prune of :class:`pipeline.store_memory.InMemoryRecordStore`.

    The host store supplies the lock, the transaction and undo log, and the
    record structures this module filters.
    """

    _lock: Any
    _record_undo: Callable[[dict, Any], None]
    transaction: Callable[..., Any]
    _notifications: dict
    _usage: dict
    _journals: dict

    def prune_namespace(
        self,
        namespace: str,
        kind: str,
        older_than: datetime,
        limit: int = DEFAULT_PRUNE_LIMIT,
    ) -> int:
        """Delete up to ``limit`` rows of ``kind`` older than ``older_than``; return the count."""
        validate_prune(namespace, kind, older_than, limit)
        if kind == 'outbox':
            return 0
        structure = self._prunable_structure(kind)
        removed = 0
        for key in self._prune_keys(structure, namespace):
            if removed >= limit:
                break
            with self.transaction(namespace, key[1], _PLAN_LOCK_WAIT_SECONDS) as held:
                if not held:
                    raise NamespaceBusyError('a plan of the namespace is held by another writer')
                removed += self._prune_key(structure, key, older_than, limit - removed)
        return removed

    def _prunable_structure(self, kind: str) -> dict:
        """Return the record structure a prunable kind is held in."""
        structures = {
            'notifications': self._notifications,
            'usage': self._usage,
            'journal': self._journals,
        }
        return structures[kind]

    def _prune_keys(self, structure: dict, namespace: str) -> list[tuple]:
        """Return the sorted keys of ``structure`` that belong to ``namespace``."""
        with self._lock:
            return sorted(key for key in structure if key[0] == namespace)

    def _prune_key(self, structure: dict, key: tuple, older_than: datetime, budget: int) -> int:
        """Drop up to ``budget`` old records under ``key``; the caller holds its transaction.

        Records keep their order. A key left with no records is removed, so the
        store lists no plan or story that holds nothing.
        """
        with self._lock:
            records = structure.get(key, [])
            kept = []
            dropped = 0
            for record in records:
                if dropped < budget and is_older_than(record.get('ts'), older_than):
                    dropped += 1
                else:
                    kept.append(record)
            if not dropped:
                return 0
            self._record_undo(structure, key)
            if kept:
                structure[key] = kept
            else:
                structure.pop(key)
            return dropped
