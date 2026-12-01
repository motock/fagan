"""``export_namespace`` for the SQLite record store (ADR 0009, decision 6).

Mixed into :class:`pipeline.store_sqlite.SqliteRecords`, whose host supplies
``_namespace`` (which validates the key and refuses every namespace but the
default one) and ``_record_rows`` (a read under the store's guard). The view
serves only the default namespace, so each table is read for that namespace
alone, one page at a time, in rowid order. A page is the only part of a table
held in memory, and no lock is held between pages, so the export never blocks
a plan transaction for the length of the stream. Audit entries come from the
store's audit log, one chain at a time, and the export never writes.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

from pipeline.manifest_revision import manifest_content
from pipeline.store_export import NamespaceExport, settings_export_record
from pipeline.store_records import USAGE_RECORD_FIELDS

#: Rows read per page: the most of any table held in memory at once.
EXPORT_PAGE_ROWS = 256

_USAGE_COLUMNS = ', '.join(USAGE_RECORD_FIELDS)


class SqliteExportMixin:
    """The namespace export of :class:`pipeline.store_sqlite.SqliteRecords`."""

    _store: Any
    #: The host's namespace check; declared as an attribute so the mixin never shadows it.
    _namespace: Any

    def export_namespace(self, namespace: str) -> NamespaceExport:
        """Return a single-pass export of every record ``namespace`` holds.

        The namespace is validated before anything is read, so a malformed key
        or a namespace this view does not serve is refused here, not on first
        iteration.
        """
        self._namespace(namespace)
        return NamespaceExport(namespace, [
            ('manifest', self._export_manifests),
            ('plan_draft', lambda: self._export_drafts(namespace)),
            ('completion', lambda: self._export_completions(namespace)),
            ('plan_report', lambda: self._export_reports(namespace)),
            ('decisions', lambda: self._export_decisions(namespace)),
            ('usage', lambda: self._export_usage(namespace)),
            ('notification', lambda: self._export_notifications(namespace)),
            ('journal', lambda: self._export_journal(namespace)),
            ('outbox', lambda: self._export_outbox(namespace)),
            ('context_snapshot', lambda: self._export_snapshots(namespace)),
            ('security_audit_state', lambda: self._export_audit_states(namespace)),
            ('settings', lambda: self._export_settings(namespace)),
            ('audit', lambda: self._export_audit(namespace)),
        ])

    def _export_rows(
        self, table: str, columns: str, where: str, params: tuple
    ) -> Iterator[tuple]:
        """Yield the ``columns`` of each row of ``table`` matching ``where``, page by page."""
        last = 0
        while True:
            with self._store._guard:
                rows = self._store._conn.execute(
                    f'SELECT rowid, {columns} FROM {table} WHERE {where} '
                    'AND rowid > ? ORDER BY rowid LIMIT ?',
                    (*params, last, EXPORT_PAGE_ROWS),
                ).fetchall()
            if not rows:
                return
            for row in rows:
                yield row[1:]
            last = rows[-1][0]

    def _export_manifests(self) -> Iterator[dict]:
        """The plan manifests. The table has no namespace column: only the default is served."""
        for plan, manifest in self._export_rows(
            'story_manifests', 'plan_name, manifest_json', '1 = 1', ()
        ):
            yield {'plan': plan, 'manifest': manifest_content(json.loads(manifest))}

    def _export_drafts(self, namespace: str) -> Iterator[dict]:
        for plan, draft in self._export_rows(
            'plan_drafts', 'plan, plan_json', 'namespace = ?', (namespace,)
        ):
            yield {'plan': plan, 'draft': json.loads(draft)}

    def _export_completions(self, namespace: str) -> Iterator[dict]:
        for (plan,) in self._export_rows(
            'plan_completions', 'plan',
            'namespace = ? AND completed_at IS NOT NULL', (namespace,),
        ):
            yield {'plan': plan}

    def _export_reports(self, namespace: str) -> Iterator[dict]:
        for plan, report in self._export_rows(
            'plan_completions', 'plan, report_text',
            'namespace = ? AND report_text IS NOT NULL', (namespace,),
        ):
            yield {'plan': plan, 'report': report}

    def _export_decisions(self, namespace: str) -> Iterator[dict]:
        for plan, record in self._export_rows(
            'decisions', 'plan, record_json', 'namespace = ?', (namespace,)
        ):
            yield {'plan': plan, 'record': json.loads(record)}

    def _export_usage(self, namespace: str) -> Iterator[dict]:
        for row in self._export_rows(
            'usage', _USAGE_COLUMNS, 'namespace = ?', (namespace,)
        ):
            record = dict(zip(USAGE_RECORD_FIELDS, row))
            yield {'plan': record['plan'], 'record': record}

    def _export_notifications(self, namespace: str) -> Iterator[dict]:
        for plan, record in self._export_rows(
            'notifications', 'plan, record', 'namespace = ?', (namespace,)
        ):
            yield {'plan': plan, 'record': json.loads(record)}

    def _export_journal(self, namespace: str) -> Iterator[dict]:
        for plan, story_key, record in self._export_rows(
            'journal', 'plan, story_key, record_json', 'namespace = ?', (namespace,)
        ):
            yield {'plan': plan, 'story_key': story_key, 'record': json.loads(record)}

    def _export_outbox(self, namespace: str) -> Iterator[dict]:
        for plan, channel, record in self._export_rows(
            'outbox', 'plan, channel, record', 'namespace = ?', (namespace,)
        ):
            yield {'plan': plan, 'channel': channel, 'record': json.loads(record)}

    def _export_snapshots(self, namespace: str) -> Iterator[dict]:
        for digest, content, meta in self._export_rows(
            'context_snapshots', 'digest, content, meta_json', 'namespace = ?', (namespace,)
        ):
            yield {'digest': digest, 'content': content, 'meta': json.loads(meta)}

    def _export_audit_states(self, namespace: str) -> Iterator[dict]:
        for repo_key, state in self._export_rows(
            'security_audit_state', 'repo_key, state_json', 'namespace = ?', (namespace,)
        ):
            yield {'repo_key': repo_key, 'state': json.loads(state)}

    def _export_settings(self, namespace: str) -> Iterator[dict]:
        columns = (
            'scope, scope_id, repo, values_json, allow_loosen_json, version, updated_by'
        )
        for scope, scope_id, repo, values, allow_loosen, version, updated_by in (
            self._export_rows('settings', columns, 'namespace = ?', (namespace,))
        ):
            yield settings_export_record({
                'scope': scope,
                'scope_id': scope_id,
                'repo': repo,
                'values': json.loads(values),
                'allow_loosen': json.loads(allow_loosen),
                'version': version,
                'updated_by': updated_by,
            })

    def _export_audit(self, namespace: str) -> Iterator[dict]:
        """Yield every audit entry of the namespace; the audit trail is read, never written."""
        log = self._store.audit_log()
        for chain in log.list_chains(namespace):
            for entry in log.read_chain(namespace, chain):
                if entry is not None:
                    yield {'chain': chain, 'entry': entry}
