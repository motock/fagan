"""Purging one namespace from the record store (ADR 0009, decisions 3 and 4).

``purge_namespace`` deletes every record a namespace holds and nothing else.
The audit chains are kept and only counted (decision 4).  Worktrees, branches
and bus messages belong to the caller, so the store never touches them.

This module holds what every backend shares: the result shape, the refusal
for the default namespace, and the two errors that are not validation errors.
Each backend performs its own deletion.
"""

from pipeline.store_records import (
    DEFAULT_NAMESPACE,
    RecordStoreError,
    validate_namespace,
)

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
    """Refuse a malformed namespace, then the default one, before any storage.

    The two refusals are distinct: a malformed key is an
    :class:`InvalidRecordKeyError`, the default namespace a
    :class:`DefaultNamespacePurgeError`.
    """
    validate_namespace(namespace)
    if namespace == DEFAULT_NAMESPACE:
        raise DefaultNamespacePurgeError('the default namespace cannot be purged')
