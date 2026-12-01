"""Pruning one record kind of a namespace by age (ADR 0009, decisions 3 and 7).

``prune_namespace`` deletes the rows of one kind that are strictly older than a
caller-supplied cutoff. The store never decides a retention period: the caller
passes the cutoff, and the caller loops when more rows remain than one call
removes.

This module holds what every backend shares: the kinds a prune may name, the
refusals and the age rule. Each backend performs its own deletion.
"""

from datetime import datetime

from pipeline.store_records import RecordStoreError, validate_namespace

#: The record kinds a prune may delete, named as the protocol names them.
PRUNABLE_KINDS = ('notifications', 'outbox', 'journal', 'usage')

#: The kind the application never prunes (ADR 0009 decision 4).
AUDIT_KIND = 'audit'

#: How many rows one call removes when the caller names no limit.
DEFAULT_PRUNE_LIMIT = 10000


class UnknownPruneKindError(RecordStoreError, ValueError):
    """The kind names no record kind a prune may delete."""


class AuditPruneRefusedError(RecordStoreError):
    """The audit chains are never pruned by the application (decision 4)."""


class NaiveCutoffError(RecordStoreError, ValueError):
    """The cutoff carries no timezone, so it cannot be compared with a record's time."""


def validate_prune(namespace: str, kind: str, older_than: object, limit: object) -> None:
    """Refuse a prune request that no backend may act on, before storage is touched.

    The namespace is checked first, then the kind, then the cutoff and the limit.
    Messages name the offending argument only, never its value.
    """
    validate_namespace(namespace)
    if kind == AUDIT_KIND:
        raise AuditPruneRefusedError('audit records are never pruned by the application')
    if kind not in PRUNABLE_KINDS:
        raise UnknownPruneKindError('unknown record kind')
    if not isinstance(older_than, datetime):
        raise NaiveCutoffError('cutoff must be a datetime')
    if older_than.utcoffset() is None:
        raise NaiveCutoffError('cutoff must be timezone-aware')
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError('limit must be a positive integer')


def is_older_than(ts: object, cutoff: datetime) -> bool:
    """Return whether a record stamped ``ts`` is strictly older than ``cutoff``.

    A row whose stamp is missing, not a string, not an ISO-8601 datetime, or not
    timezone-aware has no age the store can trust, so it is kept. Keeping it is
    the safe side of a prune: nothing is deleted on a guess.
    """
    if not isinstance(ts, str):
        return False
    try:
        stamped = datetime.fromisoformat(ts)
    except ValueError:
        return False
    if stamped.utcoffset() is None:
        return False
    return stamped < cutoff
