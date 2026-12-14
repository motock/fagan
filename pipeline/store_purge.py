"""Purging one namespace from the record store (ADR 0009, decisions 3 and 4).

``purge_namespace`` deletes every record a namespace holds and nothing else.
The audit chains are kept and only counted (decision 4).  Worktrees, branches
and bus messages belong to the caller, so the store never touches them.

This module holds what every backend shares: the result shape, the refusal
for the default namespace, and the two errors that are not validation errors.
Each backend performs its own deletion.
"""

import calendar
from datetime import UTC, date, datetime

from pipeline.store_prune import NaiveCutoffError
from pipeline.store_records import RecordStoreError, validate_namespace

#: The record kinds a purge deletes, named as the purge result reports them.
#: The first nine are the kinds of ``store_conformance.KINDS`` and keep their
#: names; the last three are the outbox, the security-audit state and settings.
PURGED_KINDS = (
    'manifest',
    'decisions',
    'journal',
    'usage',
    'notification',
    'plan_draft',
    'completion',
    'plan_report',
    'context_snapshot',
    'outbox',
    'security_audit_state',
    'settings',
)

#: The kinds a purge keeps and only counts (ADR 0009 decision 4).
RETAINED_KINDS = ('audit',)

#: The audit retention period the in-tree stores apply (ADR 0015, decision 7):
#: a purged namespace's audit chains may be removed from twelve calendar months
#: after its purge date. A plugin backend may hold a longer period, never shorter.
AUDIT_RETENTION_MONTHS = 12


class DefaultNamespacePurgeError(RecordStoreError):
    """The default namespace is never purged: core's own records live there."""


class NamespaceBusyError(RecordStoreError):
    """A plan of the namespace is held by another writer, so the purge stopped.

    The plans before the held one stay purged and the held one is untouched.
    A repeat call completes the rest.
    """


def empty_purge_result() -> dict:
    """Return a purge result with every kind present at zero."""
    return {
        'deleted': dict.fromkeys(PURGED_KINDS, 0),
        'retained': dict.fromkeys(RETAINED_KINDS, 0),
    }


def validate_purge_namespace(namespace: str) -> None:
    """Refuse a malformed namespace before any storage is touched.

    A malformed key is an :class:`InvalidRecordKeyError`. The default namespace
    is refused by each backend, which knows which namespaces it serves, with a
    :class:`DefaultNamespacePurgeError`.
    """
    validate_namespace(namespace)


class AuditRemovalNotPurgedError(RecordStoreError):
    """The namespace was never purged, so its audit chains are kept."""


class AuditRemovalNotDueError(RecordStoreError):
    """The namespace was purged, but its audit retention period has not ended."""


def add_calendar_months(day: date, months: int) -> date:
    """Return ``day`` moved forward by ``months``, the day clamped to the month's last day."""
    index = day.year * 12 + (day.month - 1) + months
    year, month_index = divmod(index, 12)
    month = month_index + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last_day))


def audit_retention_due(purged_at: datetime) -> date:
    """Return the first UTC date on which a namespace purged at ``purged_at`` may lose its audit."""
    purge_date = purged_at.astimezone(UTC).date()
    return add_calendar_months(purge_date, AUDIT_RETENTION_MONTHS)


def validate_audit_removal(namespace: str, now: object) -> None:
    """Refuse a removal request no backend may act on, before storage is touched.

    The namespace is checked first, then ``now``, which must be timezone-aware
    (:class:`pipeline.store_prune.NaiveCutoffError`).
    """
    validate_purge_namespace(namespace)
    if not isinstance(now, datetime):
        raise NaiveCutoffError('now must be a datetime')
    if now.utcoffset() is None:
        raise NaiveCutoffError('now must be timezone-aware')


def check_audit_removal_due(purged_at: datetime | None, now: datetime) -> None:
    """Refuse removal unless the namespace was purged and its retention period has ended.

    ``purged_at`` is the moment the store recorded the namespace's first purge,
    or ``None`` when it never purged it. Both comparisons use the UTC date.
    """
    if purged_at is None:
        raise AuditRemovalNotPurgedError('the namespace was never purged')
    due = audit_retention_due(purged_at)
    if now.astimezone(UTC).date() < due:
        raise AuditRemovalNotDueError(f'audit records are due for removal on {due.isoformat()}')


def chain_removal_summary(chain: str, entries: list[dict]) -> dict:
    """Return one chain's entry in the removal result, from the entries about to be removed."""
    first, last = entries[0], entries[-1]
    return {
        'chain': chain,
        'count': len(entries),
        'first_seq': first['seq'],
        'last_seq': last['seq'],
        'last_hash': last['hash'],
    }
