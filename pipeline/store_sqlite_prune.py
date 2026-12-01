"""``prune_namespace`` for the SQLite record store (ADR 0009, decision 7).

The rows of a prunable kind are read in pages by ``rowid``, outside the write
lock, until ``limit`` of them are old. Only those rows are then deleted, by
``rowid``, inside one write transaction. That bounds what a call holds: the
transaction covers at most ``limit`` deletions, however large the table.

The outbox is never pruned. Delivery deletes the queued row (``ack_outbox``), so
a row still in the table is undelivered whatever its age.
"""

from __future__ import annotations

import json
from typing import Any

from pipeline import store_sqlite_notifications, store_sqlite_usage
from pipeline.store_prune import is_older_than

#: The rows read per page while looking for old ones. Bounds memory, not work.
_PAGE_SIZE = 500

#: The table each prunable kind is held in. Names are constants, never input.
_TABLES = {
    'notifications': 'notifications',
    'usage': 'usage',
    'journal': 'journal',
}


def _stamp(kind: str, row: tuple) -> Any:
    """Return the row's record timestamp, or ``None`` when the row carries none.

    Notifications and usage keep ``ts`` in a column. A journal row keeps its record
    as JSON, so its ``ts`` is read from there; an unreadable record has no stamp.
    """
    if kind != 'journal':
        return row[1]
    try:
        record = json.loads(row[1])
    except ValueError:
        return None
    return record.get('ts') if isinstance(record, dict) else None


def _ensure_tables(store: Any, kind: str) -> None:
    """Create a lazily-created table so a prune of a store that never wrote it reads nothing."""
    if kind == 'notifications':
        store_sqlite_notifications.ensure_schema(store._conn)
    elif kind == 'usage':
        with store._guard:
            store_sqlite_usage.ensure_usage_table(store)


def _old_rowids(store: Any, namespace: str, kind: str, older_than, limit: int) -> list[int]:
    """Return up to ``limit`` rowids of ``kind`` in ``namespace`` that are older than the cutoff."""
    table = _TABLES[kind]
    columns = 'record_json' if kind == 'journal' else 'ts'
    sql = (
        f'SELECT rowid, {columns} FROM {table} '
        'WHERE namespace = ? AND rowid > ? ORDER BY rowid LIMIT ?'
    )
    rowids: list[int] = []
    after = 0
    while len(rowids) < limit:
        page = store._record_rows(sql, (namespace, after, _PAGE_SIZE))
        if not page:
            break
        for row in page:
            if is_older_than(_stamp(kind, row), older_than):
                rowids.append(row[0])
                if len(rowids) == limit:
                    break
        if len(page) < _PAGE_SIZE:
            break
        after = page[-1][0]
    return rowids


def prune_rows(store: Any, namespace: str, kind: str, older_than, limit: int) -> int:
    """Delete up to ``limit`` old rows of ``kind`` in ``namespace``; return how many went.

    The caller has validated the request (:func:`pipeline.store_prune.validate_prune`).
    """
    _ensure_tables(store, kind)
    table = _TABLES[kind]
    rowids = _old_rowids(store, namespace, kind, older_than, limit)
    if not rowids:
        return 0
    removed = 0
    with store._write_records():
        for rowid in rowids:
            removed += store._conn.execute(
                f'DELETE FROM {table} WHERE rowid = ? AND namespace = ?',
                (rowid, namespace),
            ).rowcount
    return removed
