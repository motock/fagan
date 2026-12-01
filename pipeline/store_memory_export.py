"""``export_namespace`` for the in-memory record store (ADR 0009, decision 6).

Mixed into :class:`pipeline.store_memory.InMemoryRecordStore`, which owns every
structure this module reads.  The export never writes: each record is copied out
under the store lock by itself, so no plan transaction is taken and no lock is
held between two records.  Append-only lists are read by index, so a record
appended while the export runs is either seen or not, never torn.

Limit: a purge of the namespace while its export runs removes the entries the
export has yet to read, so the stream ends early with fewer records than a
clean run would give. An export and a purge of one namespace must not overlap.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator
from typing import Any

from pipeline.store_export import NamespaceExport, settings_export_record
from pipeline.store_records import validate_namespace


class MemoryExportMixin:
    """The namespace export of :class:`pipeline.store_memory.InMemoryRecordStore`."""

    _lock: Any
    _audit_log: Any
    _manifests: dict
    _drafts: dict
    _completed: dict
    _reports: dict
    _decisions: dict
    _usage: dict
    _notifications: dict
    _journals: dict
    _outboxes: dict
    _snapshots: dict
    _audit_states: dict
    _settings: dict

    def export_namespace(self, namespace: str) -> NamespaceExport:
        """Return a single-pass export of every record ``namespace`` holds.

        The namespace is validated before anything is read, so a malformed key
        is refused here, not on first iteration.
        """
        validate_namespace(namespace)
        return NamespaceExport(namespace, [
            ('manifest', lambda: self._export_single(
                self._manifests, namespace,
                lambda key, value: {'plan': key[1], 'manifest': value})),
            ('plan_draft', lambda: self._export_single(
                self._drafts, namespace,
                lambda key, value: {'plan': key[1], 'draft': value})),
            ('completion', lambda: self._export_single(
                self._completed, namespace,
                lambda key, _value: {'plan': key[1]})),
            ('plan_report', lambda: self._export_single(
                self._reports, namespace,
                lambda key, value: {'plan': key[1], 'report': value})),
            ('decisions', lambda: self._export_list(
                self._decisions, namespace,
                lambda key, value: {'plan': key[1], 'record': value})),
            ('usage', lambda: self._export_list(
                self._usage, namespace,
                lambda key, value: {'plan': key[1], 'record': value})),
            ('notification', lambda: self._export_list(
                self._notifications, namespace,
                lambda key, value: {'plan': key[1], 'record': value})),
            ('journal', lambda: self._export_list(
                self._journals, namespace,
                lambda key, value: {'plan': key[1], 'story_key': key[2], 'record': value})),
            ('outbox', lambda: self._export_outbox(namespace)),
            ('context_snapshot', lambda: self._export_single(
                self._snapshots, namespace,
                lambda key, value: {'digest': key[1], 'content': value['content'], 'meta': value['meta']})),
            ('security_audit_state', lambda: self._export_single(
                self._audit_states, namespace,
                lambda key, value: {'repo_key': key[1], 'state': value})),
            ('settings', lambda: self._export_single(
                self._settings, namespace,
                lambda _key, value: settings_export_record(value))),
            ('audit', lambda: self._export_audit(namespace)),
        ])

    def _keys(self, structure: dict, namespace: str) -> list[tuple]:
        """Return the keys of ``structure`` that belong to ``namespace``, sorted."""
        with self._lock:
            return sorted(key for key in structure if key[0] == namespace)

    def _export_single(
        self,
        structure: dict,
        namespace: str,
        build: Callable[[tuple, Any], dict],
    ) -> Iterator[dict]:
        """Yield one record per key of a structure whose values are single records."""
        for key in self._keys(structure, namespace):
            with self._lock:
                if key not in structure:
                    continue
                record = build(key, copy.deepcopy(structure[key]))
            yield record

    def _export_list(
        self,
        structure: dict,
        namespace: str,
        build: Callable[[tuple, Any], dict],
    ) -> Iterator[dict]:
        """Yield one record per element of each key's append-only list, by index."""
        for key in self._keys(structure, namespace):
            index = 0
            while True:
                with self._lock:
                    items = structure.get(key, [])
                    if index >= len(items):
                        break
                    record = build(key, copy.deepcopy(items[index]))
                index += 1
                yield record

    def _export_outbox(self, namespace: str) -> Iterator[dict]:
        """Yield one record per outbox entry, tagged with its plan and channel."""
        for key in self._keys(self._outboxes, namespace):
            index = 0
            while True:
                with self._lock:
                    queue = self._outboxes.get(key, [])
                    if index >= len(queue):
                        break
                    _entry_id, entry = queue[index]
                    record = {'plan': key[1], 'channel': key[2], 'record': copy.deepcopy(entry)}
                index += 1
                yield record

    def _export_audit(self, namespace: str) -> Iterator[dict]:
        """Yield every audit entry of the namespace; audit is read, never written."""
        log = self._audit_log
        for chain in log.list_chains(namespace):
            for entry in log.read_chain(namespace, chain):
                if entry is not None:
                    yield {'chain': chain, 'entry': copy.deepcopy(entry)}
