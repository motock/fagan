"""Exporting one namespace from the record store (ADR 0009, decisions 5 and 6).

``export_namespace`` reads every record a namespace holds and yields it as a
JSON-serialisable dict, tagged with its record kind.  It is read-only and
streams: a backend yields one record at a time, copied out of storage under
the read it needs, so no table is ever loaded whole and no plan lock is held
across the export.

This module holds what every backend shares: the kinds and the field names of
each kind's record (stable, the export format), the counting stream the caller
reads, and the settings projection that keeps values out of the export.  Each
backend supplies its own record sources.
"""

from collections.abc import Callable, Iterable, Iterator

#: The record kinds an export yields, in the order it yields them.  Audit
#: records come last and are read-only; the export never writes them.
EXPORT_KINDS = (
    'manifest',
    'plan_draft',
    'completion',
    'plan_report',
    'decisions',
    'usage',
    'notification',
    'journal',
    'outbox',
    'context_snapshot',
    'security_audit_state',
    'settings',
    'audit',
)

#: The field names of each kind's record, the stable export format.  A plan
#: kind carries its ``plan``; ``journal`` and ``outbox`` add their story key or
#: channel; ``record`` is one stored record exactly as the store holds it.
EXPORT_FIELDS = {
    'manifest': ('plan', 'manifest'),
    'plan_draft': ('plan', 'draft'),
    'completion': ('plan',),
    'plan_report': ('plan', 'report'),
    'decisions': ('plan', 'record'),
    'usage': ('plan', 'record'),
    'notification': ('plan', 'record'),
    'journal': ('plan', 'story_key', 'record'),
    'outbox': ('plan', 'channel', 'record'),
    'context_snapshot': ('digest', 'content', 'meta'),
    'security_audit_state': ('repo_key', 'state'),
    'settings': ('scope', 'scope_id', 'repo', 'version', 'updated_by', 'value_names', 'allow_loosen'),
    'audit': ('chain', 'entry'),
}


class NamespaceExport:
    """A single-pass stream of a namespace's records, with counts at the end.

    Iterating yields ``(kind, record)`` pairs, kind by kind in
    :data:`EXPORT_KINDS` order.  :attr:`counts` maps every kind to the number
    of records yielded for it, and it is only available once the stream has
    been read to the end: a caller that asks earlier is told so, rather than
    handed a partial count that looks final.  An export is read once.
    """

    def __init__(
        self,
        namespace: str,
        sources: Iterable[tuple[str, Callable[[], Iterable[dict]]]],
    ) -> None:
        self.namespace = namespace
        self._sources = tuple(sources)
        self._counts = dict.fromkeys(EXPORT_KINDS, 0)
        self._started = False
        self._finished = False

    def __iter__(self) -> Iterator[tuple[str, dict]]:
        if self._started:
            raise RuntimeError('an export is read once')
        self._started = True
        for kind, source in self._sources:
            for record in source():
                self._counts[kind] += 1
                yield kind, record
        self._finished = True

    @property
    def counts(self) -> dict[str, int]:
        """The records yielded per kind; raises until the stream is exhausted."""
        if not self._finished:
            raise RuntimeError('export counts are available after the stream ends')
        return dict(self._counts)


def settings_export_record(record: dict) -> dict:
    """Project a stored settings record to names only; values never leave the store.

    A settings value may be a credential reference or other sensitive setting,
    and the store does not tell them apart.  The export therefore carries the
    key identity, the version and the names of the value keys, never a value.
    """
    return {
        'scope': record['scope'],
        'scope_id': record['scope_id'],
        'repo': record['repo'],
        'version': record['version'],
        'updated_by': record['updated_by'],
        'value_names': sorted(record['values']),
        'allow_loosen': list(record['allow_loosen']),
    }
