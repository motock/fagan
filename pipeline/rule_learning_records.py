"""The correction-signal record kind (ADR 0018, decisions 2 and 7).

Every correction (a reviewer send-back, human guidance, an overturned ruling, a
CI failure after approval, a verified PR comment) is stored once as a
correction signal. This module is the contract: the record shape, its bounds,
the refusals, and the protocol a store implements.

The capability is OPTIONAL. It is not in
:data:`pipeline.store_records.RECORD_STORE_METHODS`, so a plugin store that does
not implement it still loads; :func:`signal_records` returns ``None`` for such a
store and the feature stays off. The SQLite store does not offer it in v1.

Refusals name the offending field, never its value: a correction carries review
text and rule text that must not become a second copy in an error message.
"""

from __future__ import annotations

import copy
import logging
import re
from datetime import datetime
from typing import Any, Protocol

from pipeline.store_prune import NaiveCutoffError, is_older_than
from pipeline.store_records import (
    InvalidRecordKeyError,
    RecordStoreError,
    validate_namespace,
    validate_plan_name,
    validate_story_key,
)

logger = logging.getLogger(__name__)

SIGNAL_SOURCES = ('review', 'human_guidance', 'overturned_ruling', 'ci', 'pr_comment')
#: Assignments a signal may hold once a reviewer has triaged it.
ASSIGNMENTS = ('lesson', 'policy_miss', 'none')
#: Assignments that point at a lesson, so they must name it.
LESSON_ASSIGNMENTS = ('lesson', 'policy_miss')
EXCERPT_MAX = 600
MAX_SIGNAL_FILES = 20
MAX_PATH_CHARS = 200
#: The retention period a caller applies when it prunes. The store never decides it.
SIGNAL_RETENTION_DAYS = 90
DEFAULT_SIGNAL_LIMIT = 500
MAX_SIGNAL_LIMIT = 1000
DEFAULT_PRUNE_LIMIT = 10000

SIGNAL_FIELDS = frozenset(
    {
        'signal_id',
        'ts',
        'team',
        'repo',
        'plan',
        'story_key',
        'source',
        'originator',
        'files',
        'excerpt',
        'ruling_ref',
        'assignment',
        'lesson_id',
    }
)
SIGNAL_METHODS = (
    'append_correction_signal',
    'list_correction_signals',
    'assign_correction_signal',
    'prune_correction_signals',
)

_ID_RE = re.compile(r'[0-9a-f]{32}')
_TEAM_MAX = 64
_REPO_MAX = 300
_ORIGINATOR_MAX = 200
_REF_MAX = 64


class InvalidSignalRecordError(RecordStoreError, ValueError):
    """A correction signal, or an assignment, is not valid. The message names the field only."""


class SignalAlreadyAssignedError(RecordStoreError):
    """The signal already holds an assignment; an assignment is made once."""


class DuplicateSignalError(RecordStoreError):
    """A signal with this ``signal_id`` is already recorded."""


class CorrectionSignalRecords(Protocol):
    """The optional correction-signal capability a store may implement."""

    def append_correction_signal(self, namespace: str, record: dict) -> None: ...

    def list_correction_signals(
        self,
        namespace: str,
        *,
        team: str | None = None,
        since: datetime | None = None,
        unassigned_only: bool = False,
        limit: int = DEFAULT_SIGNAL_LIMIT,
    ) -> list[dict]: ...

    def assign_correction_signal(
        self,
        namespace: str,
        signal_id: str,
        *,
        assignment: str,
        lesson_id: str | None = None,
    ) -> None: ...

    def prune_correction_signals(
        self, namespace: str, older_than: datetime, limit: int = DEFAULT_PRUNE_LIMIT
    ) -> int: ...


def _refuse(field: str) -> None:
    raise InvalidSignalRecordError(f'correction signal field {field} is invalid')


def _check_text(value: Any, field: str, minimum: int, maximum: int) -> None:
    if not isinstance(value, str) or not minimum <= len(value) <= maximum:
        _refuse(field)


def _check_name(value: Any, field: str, validator: Any) -> None:
    if not isinstance(value, str):
        _refuse(field)
    try:
        validator(value)
    except InvalidRecordKeyError:
        _refuse(field)


def _check_files(value: Any) -> None:
    if not isinstance(value, list) or len(value) > MAX_SIGNAL_FILES:
        _refuse('files')
    for path in value:
        if not isinstance(path, str) or not 1 <= len(path) <= MAX_PATH_CHARS or '\x00' in path:
            _refuse('files')


def _parse_ts(value: Any) -> datetime:
    if not isinstance(value, str):
        _refuse('ts')
    try:
        stamped = datetime.fromisoformat(value)
    except ValueError:
        _refuse('ts')
    if stamped.utcoffset() is None:
        _refuse('ts')
    return stamped


def validate_assignment(assignment: Any, lesson_id: Any) -> None:
    """Refuse an assignment and lesson id that do not agree; ``None`` is unassigned."""
    if assignment is None:
        if lesson_id is not None:
            _refuse('lesson_id')
        return
    if assignment not in ASSIGNMENTS:
        _refuse('assignment')
    if assignment not in LESSON_ASSIGNMENTS:
        if lesson_id is not None:
            _refuse('lesson_id')
    elif not isinstance(lesson_id, str) or _ID_RE.fullmatch(lesson_id) is None:
        _refuse('lesson_id')


def validate_signal(record: object) -> None:
    """Refuse a correction signal that is not a valid record of this kind."""
    if not isinstance(record, dict):
        raise InvalidSignalRecordError('correction signal must be a dict')
    for field in sorted(SIGNAL_FIELDS):
        if field not in record:
            raise InvalidSignalRecordError(f'correction signal is missing field {field}')
    if not set(record) <= SIGNAL_FIELDS:
        raise InvalidSignalRecordError('correction signal has an unknown field')
    if not isinstance(record['signal_id'], str) or _ID_RE.fullmatch(record['signal_id']) is None:
        _refuse('signal_id')
    _parse_ts(record['ts'])
    _check_text(record['team'], 'team', 1, _TEAM_MAX)
    _check_text(record['repo'], 'repo', 0, _REPO_MAX)
    _check_name(record['plan'], 'plan', validate_plan_name)
    _check_name(record['story_key'], 'story_key', validate_story_key)
    if record['source'] not in SIGNAL_SOURCES:
        _refuse('source')
    _check_text(record['originator'], 'originator', 1, _ORIGINATOR_MAX)
    _check_files(record['files'])
    _check_text(record['excerpt'], 'excerpt', 0, EXCERPT_MAX)
    if record['ruling_ref'] is not None:
        _check_text(record['ruling_ref'], 'ruling_ref', 0, _REF_MAX)
    validate_assignment(record['assignment'], record['lesson_id'])


def validate_new_signal(record: dict) -> None:
    """Refuse a signal for appending: a valid record that carries no assignment yet."""
    validate_signal(record)
    if record['assignment'] is not None:
        _refuse('assignment')
    if record['lesson_id'] is not None:
        _refuse('lesson_id')


def validate_assignment_request(assignment: Any, lesson_id: Any) -> None:
    """Refuse an assignment request: one must be named, and it must agree with its lesson id."""
    if assignment is None or assignment not in ASSIGNMENTS:
        _refuse('assignment')
    validate_assignment(assignment, lesson_id)


def apply_assignment(record: dict, assignment: str, lesson_id: str | None) -> None:
    """Set the assignment on ``record`` in place; an assigned signal refuses it."""
    if record['assignment'] is not None:
        raise SignalAlreadyAssignedError('correction signal is already assigned')
    record['assignment'] = assignment
    record['lesson_id'] = lesson_id


def validate_list_args(since: object, limit: object) -> None:
    """Refuse a list request whose time or size bound no store may serve."""
    if since is not None and (not isinstance(since, datetime) or since.utcoffset() is None):
        raise ValueError('since must be a timezone-aware datetime')
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_SIGNAL_LIMIT:
        raise ValueError(f'limit must be an integer from 1 to {MAX_SIGNAL_LIMIT}')


def validate_prune_args(namespace: str, older_than: object, limit: object) -> None:
    """Refuse a prune whose cutoff is naive or whose limit is not a positive integer."""
    validate_namespace(namespace)
    if not isinstance(older_than, datetime):
        raise NaiveCutoffError('cutoff must be a datetime')
    if older_than.utcoffset() is None:
        raise NaiveCutoffError('cutoff must be timezone-aware')
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError('limit must be a positive integer')


def select_signals(
    rows: list[dict],
    *,
    team: str | None,
    since: datetime | None,
    unassigned_only: bool,
    limit: int,
) -> list[dict]:
    """Return copies of the matching ``rows``, oldest first, at most ``limit`` of them."""
    matched = [
        row
        for row in rows
        if (team is None or row['team'] == team)
        and (since is None or datetime.fromisoformat(row['ts']) >= since)
        and (not unassigned_only or row['assignment'] is None)
    ]
    matched.sort(key=lambda row: datetime.fromisoformat(row['ts']))
    return [copy.deepcopy(row) for row in matched[:limit]]


def split_by_age(rows: list[dict], older_than: datetime, limit: int) -> tuple[list[dict], int]:
    """Return the rows that survive a prune and how many it removed.

    A row whose stamp cannot be trusted is kept (see
    :func:`pipeline.store_prune.is_older_than`).
    """
    kept: list[dict] = []
    dropped = 0
    for row in rows:
        if dropped < limit and is_older_than(row.get('ts'), older_than):
            dropped += 1
        else:
            kept.append(row)
    return kept, dropped


def _has_signal_methods(candidate: Any) -> bool:
    return all(callable(getattr(candidate, name, None)) for name in SIGNAL_METHODS)


def _records_of(store: Any) -> Any:
    if not callable(getattr(store, 'records', None)):
        return None
    try:
        return store.records()
    except Exception as exc:  # noqa: BLE001 - a plugin's records() may raise anything; logged by type, feature off
        logger.warning('correction signal records unavailable: %s', type(exc).__name__)
        return None


def signal_records(store: Any) -> CorrectionSignalRecords | None:
    """Return the correction-signal capability of ``store``, or ``None`` when it has none.

    The store itself is tried first, then its ``records()`` view. A
    :class:`pipeline.store.FileStore` gets the file layout. Never raises.
    """
    if _has_signal_methods(store):
        return store
    records = _records_of(store)
    if records is not None and _has_signal_methods(records):
        return records
    # Imported here: both modules import this one, and pipeline.store sits near the line gate.
    from pipeline.store import FileStore
    from pipeline.store_file_rule_learning import FileCorrectionSignals

    if isinstance(store, FileStore):
        return FileCorrectionSignals(store)
    return None
