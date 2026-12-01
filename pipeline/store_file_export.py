"""``export_namespace`` for the file record layout (ADR 0009, decision 6).

The file layout keeps one file (or one folder) per record, and has no index of
the plans it holds. The plan names therefore come from the sidecar files
themselves: a plan is any name a manifest, draft, completion marker, report,
decisions, usage or notification sidecar carries. Each kind is then read through
the view's own getters, so the export and the store cannot disagree about a
record's content. The layout serves only the default namespace, so the view
refuses every other one before anything is read.

The export never writes. Two refusals are made when the export is requested,
before the first record is yielded:

* a journal file that no visible plan accounts for is refused, because a record
  the export cannot attribute to a plan cannot be exported to the right tenant;
* a namespace or key the layout does not serve is refused by the view.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from pipeline.manifest_revision import manifest_content
from pipeline.store_export import NamespaceExport, settings_export_record
from pipeline.store_records import (
    RecordStoreError,
    validate_namespace,
    validate_plan_name,
)

#: The sidecars whose names carry a plan name. A journal is not listed: its
#: story key is part of its name, so it is attributed to a plan, never a source.
_PLAN_SIDECARS = (
    '.plan_completed',
    '.report.md',
    '.decisions.json',
    '.usage.jsonl',
    '.notifications.jsonl',
)
_JOURNAL_SUFFIX = '.journal.json'
_SECURITY_PREFIX = 'security-audit.'
_SECURITY_SUFFIX = '.json'


def export_file_namespace(records: Any, namespace: str) -> NamespaceExport:
    """Return the single-pass export of ``namespace`` read through ``records``.

    ``records`` is the :class:`pipeline.store.FileRecords` view. Its getters and
    its plans directory (``_store._plans_dir()``) are the only things read.
    """
    validate_namespace(namespace)
    records._refuse_other_namespace(namespace)
    plans = _plan_names(records, namespace)
    _refuse_unattributable_journals(records, plans)
    return NamespaceExport(namespace, [
        ('manifest', lambda: _manifests(records, namespace, plans)),
        ('plan_draft', lambda: _drafts(records, namespace)),
        ('completion', lambda: _completions(records, namespace, plans)),
        ('plan_report', lambda: _reports(records, namespace, plans)),
        ('decisions', lambda: _decisions(records, namespace, plans)),
        ('usage', lambda: _usage(records, namespace, plans)),
        ('notification', lambda: _notifications(records, namespace, plans)),
        ('journal', lambda: _journals(records, namespace, plans)),
        ('outbox', lambda: _outbox(records, namespace)),
        ('context_snapshot', lambda: _snapshots(records, namespace)),
        ('security_audit_state', lambda: _audit_states(records, namespace)),
        ('settings', lambda: _settings(records, namespace)),
        ('audit', lambda: _audit(records, namespace)),
    ])


def _plan_names(records: Any, namespace: str) -> list[str]:
    """Return the sorted plan names the layout holds, from its manifests and sidecars."""
    names = set(records.list_plans(namespace)) | set(records.list_plan_drafts(namespace))
    plans_dir = records._store._plans_dir()
    for sidecar in _PLAN_SIDECARS:
        for path in plans_dir.glob(f'*{sidecar}'):
            names.add(path.name[: -len(sidecar)])
    return sorted(name for name in names if _is_plan_name(name))


def _is_plan_name(name: str) -> bool:
    """Whether ``name`` is a valid plan name; a sidecar name that is not, is not a plan."""
    try:
        validate_plan_name(name)
    except ValueError:
        return False
    return True


def _story_of_journal(filename: str, plan: str) -> str | None:
    """Return the story key ``filename`` records for ``plan``, or ``None``.

    A story key never carries the plan separator, so a candidate plan that
    leaves a dotted remainder is not the owner.
    """
    prefix = f'{plan}.'
    if not filename.startswith(prefix) or not filename.endswith(_JOURNAL_SUFFIX):
        return None
    story = filename[len(prefix): -len(_JOURNAL_SUFFIX)]
    return story if story and '.' not in story else None


def _refuse_unattributable_journals(records: Any, plans: list[str]) -> None:
    """Refuse the export if a journal file belongs to no plan it can see."""
    for path in records._store._plans_dir().glob(f'*{_JOURNAL_SUFFIX}'):
        if not any(_story_of_journal(path.name, plan) for plan in plans):
            raise RecordStoreError('a journal file belongs to no plan the export can see')


def _manifests(records: Any, namespace: str, plans: list[str]) -> Iterator[dict]:
    for plan in plans:
        manifest = records.get_manifest(namespace, plan)
        if manifest is not None:
            yield {'plan': plan, 'manifest': manifest_content(manifest)}


def _drafts(records: Any, namespace: str) -> Iterator[dict]:
    for plan in records.list_plan_drafts(namespace):
        yield {'plan': plan, 'draft': records.get_plan_draft(namespace, plan)}


def _completions(records: Any, namespace: str, plans: list[str]) -> Iterator[dict]:
    for plan in plans:
        if records.is_plan_completed(namespace, plan):
            yield {'plan': plan}


def _reports(records: Any, namespace: str, plans: list[str]) -> Iterator[dict]:
    for plan in plans:
        report = records.get_plan_report(namespace, plan)
        if report is not None:
            yield {'plan': plan, 'report': report}


def _decisions(records: Any, namespace: str, plans: list[str]) -> Iterator[dict]:
    for plan in plans:
        for record in records.get_decisions(namespace, plan):
            yield {'plan': plan, 'record': record}


def _usage(records: Any, namespace: str, plans: list[str]) -> Iterator[dict]:
    for plan in plans:
        for record in records.get_usage(namespace, plan):
            yield {'plan': plan, 'record': record}


def _notifications(records: Any, namespace: str, plans: list[str]) -> Iterator[dict]:
    for plan in plans:
        history, _malformed = records.get_notification_history(namespace, plan)
        for record in history:
            yield {'plan': plan, 'record': record}


def _journals(records: Any, namespace: str, plans: list[str]) -> Iterator[dict]:
    for plan in plans:
        for story_key in records.list_journal_keys(namespace, plan):
            for record in records.get_journal(namespace, plan, story_key):
                yield {'plan': plan, 'story_key': story_key, 'record': record}


def _outbox(records: Any, namespace: str) -> Iterator[dict]:
    for plan, channel in records.list_outboxes(namespace):
        for entry in records.read_outbox(namespace, plan, channel):
            yield {'plan': plan, 'channel': channel, 'record': entry['record']}


def _snapshots(records: Any, namespace: str) -> Iterator[dict]:
    root = records._snapshots_root()
    if not root.is_dir():
        return
    for folder in sorted(root.iterdir()):
        if not folder.is_dir():
            continue
        digest = f'sha256:{folder.name}'
        snapshot = records.get_context_snapshot(namespace, digest)
        if snapshot is not None:
            yield {'digest': digest, 'content': snapshot['content'], 'meta': snapshot['meta']}


def _audit_states(records: Any, namespace: str) -> Iterator[dict]:
    for path in sorted(records._store._plans_dir().glob(f'{_SECURITY_PREFIX}*{_SECURITY_SUFFIX}')):
        repo_key = path.name[len(_SECURITY_PREFIX): -len(_SECURITY_SUFFIX)]
        state = records.get_security_audit_state(namespace, repo_key)
        if state is not None:
            yield {'repo_key': repo_key, 'state': state}


def _settings(records: Any, namespace: str) -> Iterator[dict]:
    for record in records.list_settings(namespace):
        yield settings_export_record(record)


def _audit(records: Any, namespace: str) -> Iterator[dict]:
    """Yield every audit entry of the namespace; the audit trail is read, never written."""
    log = records._store.audit_log()
    for chain in log.list_chains(namespace):
        for entry in log.read_chain(namespace, chain):
            if entry is not None:
                yield {'chain': chain, 'entry': entry}
