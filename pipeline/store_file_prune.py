"""``prune_namespace`` for the file record layout (ADR 0009, decision 7).

The layout serves the default namespace only, and the view that calls this
module has already refused any other. Each plan is pruned under its own plan
lock, as a purge is, and a plan another writer holds stops the call with
:class:`pipeline.store_purge.NamespaceBusyError`; a repeat call finishes the rest.

Notifications and usage are JSON lines, one record a line, and a journal is a
JSON list of records per story. A file is rewritten only when it loses a record,
and the rewrite is atomic, so a crash leaves the old file or the new one.

The free-text ``<plan>.notifications.log`` is not pruned: it is a rendering of
the structured sidecar and carries no record a prune can age.

A journal of a plan with no manifest is found from its file name.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from pipeline.store_prune import is_older_than
from pipeline.store_purge import NamespaceBusyError
from pipeline.store_records import InvalidRecordKeyError

#: How long a prune waits for a plan lock another writer holds. Zero: see the
#: memory backend, which takes the same stance.
_PLAN_LOCK_WAIT_SECONDS = 0.0

#: The sidecar suffix each line-oriented kind is held in, after the plan name.
_SIDECAR_SUFFIX = {'notifications': '.notifications.jsonl', 'usage': '.usage.jsonl'}


def prune_file_namespace(records: Any, namespace: str, kind: str, older_than, limit: int) -> int:
    """Delete up to ``limit`` old rows of ``kind``; return how many went.

    ``records`` is the :class:`pipeline.store.FileRecords` view, which supplies
    the plan lock and the journal keys. The caller has validated the request.
    """
    removed = 0
    for plan_name in _plans_to_scan(records, namespace, kind):
        if removed >= limit:
            break
        with records.transaction(namespace, plan_name, _PLAN_LOCK_WAIT_SECONDS) as held:
            if not held:
                raise NamespaceBusyError('a plan of the namespace is held by another writer')
            removed += _prune_plan(records, namespace, plan_name, kind, older_than, limit - removed)
    return removed


def _plans_to_scan(records: Any, namespace: str, kind: str) -> list[str]:
    """Return the sorted plans whose ``kind`` rows may be old.

    A journal file is ``<plan>.<story>.journal.json`` and a plan name may hold a
    dot, so every dot-prefix of a journal file is a candidate; only those that
    really hold a journal survive. Other kinds come from the manifest plans and
    the sidecar files of that kind.
    """
    from pipeline import persistence

    plan_dir = Path(persistence.PLAN_DIR)
    plans = set(records.list_plans(namespace))
    if kind == 'journal':
        for path in plan_dir.glob('*.journal.json'):
            parts = path.name[: -len('.journal.json')].split('.')
            plans.update('.'.join(parts[:end]) for end in range(1, len(parts)))
        return sorted(name for name in plans if _holds_journal(records, namespace, name))
    suffix = _SIDECAR_SUFFIX.get(kind)
    if suffix is not None:
        for path in plan_dir.glob('*' + suffix):
            plans.add(path.name[: -len(suffix)])
    return sorted(plans)


def _holds_journal(records: Any, namespace: str, plan_name: str) -> bool:
    """Return whether ``plan_name`` has a journal; a name that is not a plan name has none."""
    try:
        return bool(records.list_journal_keys(namespace, plan_name))
    except InvalidRecordKeyError:
        return False


def _prune_plan(records: Any, namespace: str, plan_name: str, kind: str, older_than, budget: int) -> int:
    """Prune one plan's file(s) of ``kind``; the caller holds the plan lock."""
    from pipeline import persistence

    if kind == 'journal':
        removed = 0
        for story_key in records.list_journal_keys(namespace, plan_name):
            if removed >= budget:
                break
            path = persistence._journal_path(plan_name, story_key)
            removed += _prune_journal(path, older_than, budget - removed)
        return removed
    if kind == 'notifications':
        path = records._notification_path(plan_name, '.jsonl')
    else:
        path = persistence._usage_jsonl_path(plan_name)
    return _prune_lines(path, older_than, budget)


def _line_stamp(line: str) -> object:
    """Return a JSON line's top-level ``ts``, or ``None`` when it carries none."""
    try:
        record = json.loads(line)
    except ValueError:
        return None
    return record.get('ts') if isinstance(record, dict) else None


def _prune_lines(path: Path, older_than, budget: int) -> int:
    """Drop up to ``budget`` old JSON lines from a sidecar; keep every other line as it was."""
    if not path.exists():
        return 0
    try:
        lines = path.read_text(errors='replace').splitlines()
    except OSError:
        return 0
    kept = []
    dropped = 0
    for line in lines:
        if dropped < budget and is_older_than(_line_stamp(line), older_than):
            dropped += 1
        else:
            kept.append(line)
    if dropped:
        _replace_text(path, ''.join(f'{line}\n' for line in kept))
    return dropped


def _prune_journal(path: Path, older_than, budget: int) -> int:
    """Drop up to ``budget`` old entries from a story's journal list; keep the rest in order."""
    if not path.exists():
        return 0
    try:
        raw = json.loads(path.read_text(errors='replace'))
    except (ValueError, OSError):
        return 0
    if not isinstance(raw, list):
        return 0
    kept = []
    dropped = 0
    for entry in raw:
        stamp = entry.get('ts') if isinstance(entry, dict) else None
        if dropped < budget and is_older_than(stamp, older_than):
            dropped += 1
        else:
            kept.append(entry)
    if dropped:
        _replace_text(path, json.dumps(kept, indent=2))
    return dropped


def _replace_text(path: Path, text: str) -> None:
    """Write ``text`` beside ``path`` and move it into place, so the file is never half-written."""
    staging = path.with_name(path.name + '.prune')
    staging.write_text(text)
    os.replace(staging, path)
