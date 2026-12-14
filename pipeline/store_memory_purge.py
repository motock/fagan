"""``purge_namespace`` for the in-memory record store (ADR 0009).

Mixed into :class:`pipeline.store_memory.InMemoryRecordStore`, which owns every
structure this module reads and writes. The store lock guards each structure,
and each plan is purged inside its own ``transaction`` so a failure part way
rolls that plan back whole. Plan-independent records (snapshots, security-audit
states, settings) are removed in one step under the store lock, which cannot
fail part way.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from pipeline.store_purge import (
    NamespaceBusyError,
    chain_removal_summary,
    check_audit_removal_due,
    empty_purge_result,
    validate_audit_removal,
    validate_purge_namespace,
)

#: How long a purge waits for a plan lock another writer holds. Zero: a purge
#: that meets a busy plan stops and reports it, and the caller repeats the call.
_PLAN_LOCK_WAIT_SECONDS = 0.0


def utc_now() -> datetime:
    """Return the moment a purge is recorded; a module-level function so a test can replace it."""
    return datetime.now(UTC)


class MemoryPurgeMixin:
    """The namespace purge of :class:`pipeline.store_memory.InMemoryRecordStore`.

    The host store supplies the lock, the transaction and undo log, every
    record structure and the audit log (see ``InMemoryRecordStore.__init__``).
    """

    _lock: Any
    _audit_log: Any
    _record_undo: Callable[[dict, Any], None]
    transaction: Callable[..., Any]
    _manifests: dict
    _manifest_updated_at: dict
    _drafts: dict
    _completed: dict
    _reports: dict
    _snapshots: dict
    _decisions: dict
    _audit_states: dict
    _settings: dict
    _usage: dict
    _journals: dict
    _notifications: dict
    _journal_updated_at: dict
    _outboxes: dict
    _refuse_default_purge: Callable[[str], None]
    _purged_at: dict[str, datetime]

    def purge_namespace(self, namespace: str) -> dict:
        """Delete every record of ``namespace`` and return the counts."""
        validate_purge_namespace(namespace)
        self._refuse_default_purge(namespace)
        result = empty_purge_result()
        for plan_name in self._purge_plan_names(namespace):
            with self.transaction(namespace, plan_name, _PLAN_LOCK_WAIT_SECONDS) as held:
                if not held:
                    raise NamespaceBusyError('a plan of the namespace is held by another writer')
                for kind, count in self._purge_plan(namespace, plan_name).items():
                    result['deleted'][kind] += count
        with self._lock:
            for kind, count in self._purge_namespace_rows(namespace).items():
                result['deleted'][kind] += count
            result['retained']['audit'] = self._audit_record_count(namespace)
            self._purged_at.setdefault(namespace, utc_now())
        return result

    def remove_purged_audit(self, namespace: str, now: datetime) -> dict:
        """Remove every audit chain of a purged namespace whose retention has ended.

        The store lock is held from the check to the removal, so the removal is
        one step. A namespace never purged, or purged less than the retention
        period ago, is refused and keeps its audit.
        """
        validate_audit_removal(namespace, now)
        self._refuse_default_purge(namespace)
        with self._lock:
            check_audit_removal_due(self._purged_at.get(namespace), now)
            # Private on purpose: the audit log's public surface has no mutator
            # (tests/unit/test_audit_log_protocol.py); only the store removes chains.
            removed = self._audit_log._pop_namespace(namespace)
        return {
            'chains': [
                chain_removal_summary(chain, removed[chain]) for chain in sorted(removed)
            ],
        }

    def _purge_plan_names(self, namespace: str) -> list[str]:
        """Return the sorted plan names that hold any record in ``namespace``."""
        with self._lock:
            plan_keyed = (
                self._manifests,
                self._drafts,
                self._completed,
                self._reports,
                self._decisions,
                self._usage,
                self._notifications,
            )
            names = {
                key[1]
                for structure in plan_keyed
                for key in structure
                if key[0] == namespace
            }
            names.update(
                key[1]
                for structure in (self._journals, self._outboxes)
                for key in structure
                if key[0] == namespace
            )
        return sorted(names)

    def _purge_plan(self, namespace: str, plan_name: str) -> dict[str, int]:
        """Delete one plan's records; the caller holds its transaction."""
        with self._lock:
            counts = {
                'manifest': self._drop(self._manifests, (namespace, plan_name)),
                'plan_draft': self._drop(self._drafts, (namespace, plan_name)),
                'completion': self._drop(self._completed, (namespace, plan_name)),
                'plan_report': self._drop(self._reports, (namespace, plan_name)),
                'decisions': self._drop(self._decisions, (namespace, plan_name)),
                'usage': self._drop(self._usage, (namespace, plan_name)),
                'notification': self._drop(self._notifications, (namespace, plan_name)),
            }
            self._drop(self._manifest_updated_at, (namespace, plan_name))
            counts['journal'] = 0
            for key in [k for k in self._journals if k[:2] == (namespace, plan_name)]:
                counts['journal'] += self._drop(self._journals, key)
                self._drop(self._journal_updated_at, key)
            counts['outbox'] = 0
            for key in [k for k in self._outboxes if k[:2] == (namespace, plan_name)]:
                counts['outbox'] += self._drop(self._outboxes, key)
        return counts

    def _purge_namespace_rows(self, namespace: str) -> dict[str, int]:
        """Delete the plan-independent records of ``namespace``; hold the store lock."""
        counts = {'context_snapshot': 0, 'security_audit_state': 0, 'settings': 0}
        for key in [k for k in self._snapshots if k[0] == namespace]:
            counts['context_snapshot'] += self._drop(self._snapshots, key)
        for key in [k for k in self._audit_states if k[0] == namespace]:
            counts['security_audit_state'] += self._drop(self._audit_states, key)
        for key in [k for k in self._settings if k[0] == namespace]:
            counts['settings'] += self._drop(self._settings, key)
        return counts

    def _drop(self, structure: dict, key) -> int:
        """Remove ``key`` and return how many records it held (0 when absent).

        Records the removal in the transaction undo log first, so a rollback
        restores the key. A list counts its records; any other value is one.
        """
        if key not in structure:
            return 0
        self._record_undo(structure, key)
        value = structure.pop(key)
        return len(value) if isinstance(value, list) else 1

    def _audit_record_count(self, namespace: str) -> int:
        """Count the audit records of ``namespace``; they are kept, never removed."""
        log = self._audit_log
        return sum(
            len(log.read_chain(namespace, chain))
            for chain in log.list_chains(namespace)
        )
