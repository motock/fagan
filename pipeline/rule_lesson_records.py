"""The rule-lesson record kinds (ADR 0018, decisions 4, 9, 10 and 15).

A team keeps a lesson catalog: each lesson is one canonical statement of a
rule a correction points at, with a closed category and a lifecycle status.
Each team also keeps a small learning-state record holding the timestamps the
per-team call caps (decision 9) need. This module is the contract: the record
shapes, their bounds, the refusals, and the protocol a store implements.

The capability is OPTIONAL, like the correction-signal capability. It is not in
:data:`pipeline.store_records.RECORD_STORE_METHODS`, so a plugin store that does
not implement it still loads; :func:`lesson_records` returns ``None`` for such a
store and the feature stays off.

Refusals name the offending field, never its value: a statement is rule text
that must not become a second copy in an error message.
"""

from __future__ import annotations

import copy
import logging
import re
from collections.abc import Iterable
from datetime import datetime
from typing import Any, Protocol

from pipeline.rule_learning_records import DEFAULT_PRUNE_LIMIT
from pipeline.store_prune import is_older_than
from pipeline.store_records import RecordStoreError

logger = logging.getLogger(__name__)

LESSON_CATEGORIES = (
    'testing',
    'error_handling',
    'naming',
    'structure',
    'security',
    'docs',
    'dependencies',
    'scope',
    'ci_config',
    'other',
)
LESSON_STATUSES = ('open', 'proposed', 'accepted', 'muted', 'never', 'closed')
STATEMENT_MAX = 200
DEFAULT_LESSON_LIMIT = 500
MAX_LESSON_LIMIT = 1000
#: The most draft timestamps one team's learning state may hold.
DRAFT_TS_MAX = 50

LESSON_FIELDS = frozenset(
    {
        'lesson_id',
        'team',
        'repo',
        'statement',
        'category',
        'status',
        'created_ts',
        'last_signal_ts',
        'muted_until',
        'closed_ts',
        'assign_prompt_sha256',
    }
)
#: The only fields :meth:`LessonRecords.update_lesson` may change.
UPDATABLE_LESSON_FIELDS = frozenset(
    {'status', 'repo', 'last_signal_ts', 'muted_until', 'closed_ts'}
)
STATE_FIELDS = frozenset({'team', 'last_assign_ts', 'draft_ts', 'last_notify_ts'})
LESSON_METHODS = (
    'put_lesson',
    'get_lesson',
    'list_lessons',
    'update_lesson',
    'delete_lessons_closed_before',
    'get_rule_learning_state',
    'put_rule_learning_state',
)

_ID_RE = re.compile(r'[0-9a-f]{32}')
_SHA256_RE = re.compile(r'[0-9a-f]{64}')
_REPO_RE = re.compile(r'[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+')
_TEAM_MAX = 64
_REPO_MAX = 300


class InvalidLessonRecordError(RecordStoreError, ValueError):
    """A lesson or a per-team learning-state record is not valid. The message names the field only."""


class DuplicateLessonError(RecordStoreError):
    """A lesson with this ``lesson_id`` is already recorded."""


class LessonStatusConflictError(RecordStoreError):
    """The lesson's status is not the one the caller expected; nothing changed."""


class LessonRecords(Protocol):
    """The optional rule-lesson capability a store may implement."""

    def put_lesson(self, namespace: str, record: dict) -> None: ...

    def get_lesson(self, namespace: str, lesson_id: str) -> dict | None: ...

    def list_lessons(
        self,
        namespace: str,
        *,
        team: str | None = None,
        statuses: Iterable[str] | None = None,
        limit: int = DEFAULT_LESSON_LIMIT,
    ) -> list[dict]: ...

    def update_lesson(
        self, namespace: str, lesson_id: str, *, expected_status: str, **changes: Any
    ) -> dict: ...

    def delete_lessons_closed_before(
        self, namespace: str, cutoff: datetime, limit: int = DEFAULT_PRUNE_LIMIT
    ) -> int: ...

    def get_rule_learning_state(self, namespace: str, team: str) -> dict: ...

    def put_rule_learning_state(self, namespace: str, team: str, state: dict) -> None: ...


def _refuse(field: str) -> None:
    raise InvalidLessonRecordError(f'lesson field {field} is invalid')


def _check_text(value: Any, field: str, minimum: int, maximum: int) -> None:
    if not isinstance(value, str) or not minimum <= len(value) <= maximum:
        _refuse(field)


def _check_iso(value: Any, field: str, *, nullable: bool) -> None:
    if value is None and nullable:
        return
    if not isinstance(value, str):
        _refuse(field)
    try:
        stamped = datetime.fromisoformat(value)
    except ValueError:
        _refuse(field)
    if stamped.utcoffset() is None:
        _refuse(field)


def validate_lesson_id(lesson_id: Any) -> None:
    """Refuse a lesson id that is not 32 lowercase hex characters."""
    if not isinstance(lesson_id, str) or _ID_RE.fullmatch(lesson_id) is None:
        _refuse('lesson_id')


def validate_team(team: Any) -> None:
    """Refuse a team name outside 1 to 64 characters."""
    _check_text(team, 'team', 1, _TEAM_MAX)


def _check_repo(value: Any) -> None:
    if value == '':
        return
    if not isinstance(value, str) or len(value) > _REPO_MAX or _REPO_RE.fullmatch(value) is None:
        _refuse('repo')


def _check_statement(value: Any) -> None:
    if not isinstance(value, str) or not 1 <= len(value) <= STATEMENT_MAX:
        _refuse('statement')
    if not value.isprintable():
        _refuse('statement')


def validate_lesson(record: object) -> None:
    """Refuse a lesson record that is not valid: a closed field set, each field bounded."""
    if not isinstance(record, dict):
        raise InvalidLessonRecordError('lesson record must be a dict')
    for field in sorted(LESSON_FIELDS):
        if field not in record:
            raise InvalidLessonRecordError(f'lesson record is missing field {field}')
    if not set(record) <= LESSON_FIELDS:
        raise InvalidLessonRecordError('lesson record has an unknown field')
    validate_lesson_id(record['lesson_id'])
    validate_team(record['team'])
    _check_repo(record['repo'])
    _check_statement(record['statement'])
    if record['category'] not in LESSON_CATEGORIES:
        _refuse('category')
    if record['status'] not in LESSON_STATUSES:
        _refuse('status')
    _check_iso(record['created_ts'], 'created_ts', nullable=False)
    _check_iso(record['last_signal_ts'], 'last_signal_ts', nullable=False)
    _check_iso(record['muted_until'], 'muted_until', nullable=True)
    _check_iso(record['closed_ts'], 'closed_ts', nullable=True)
    if not isinstance(record['assign_prompt_sha256'], str) or (
        _SHA256_RE.fullmatch(record['assign_prompt_sha256']) is None
    ):
        _refuse('assign_prompt_sha256')


def validate_list_lessons_args(
    *, team: object, statuses: object, limit: object
) -> frozenset[str] | None:
    """Refuse a list request with an unknown status or an out-of-range limit; return the statuses."""
    if team is not None:
        validate_team(team)
    selected: frozenset[str] | None = None
    if statuses is not None:
        if isinstance(statuses, str) or not isinstance(statuses, Iterable):
            raise ValueError('statuses must be a collection of lesson statuses')
        selected = frozenset(statuses)
        if not selected <= set(LESSON_STATUSES):
            raise ValueError('statuses must be known lesson statuses')
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LESSON_LIMIT:
        raise ValueError(f'limit must be an integer from 1 to {MAX_LESSON_LIMIT}')
    return selected


def validate_update_request(expected_status: Any, changes: dict) -> None:
    """Refuse an update whose expected status is unknown or that changes a field it may not."""
    if expected_status not in LESSON_STATUSES:
        _refuse('expected_status')
    for field in changes:
        if field not in UPDATABLE_LESSON_FIELDS:
            _refuse(field)


def apply_lesson_update(row: dict, expected_status: str, changes: dict) -> dict:
    """Return ``row`` with ``changes`` applied, once its status matches ``expected_status``.

    The result is validated before it is returned, so a caller writes only a valid record.
    """
    if row['status'] != expected_status:
        raise LessonStatusConflictError('lesson status is not the expected status')
    updated = copy.deepcopy(row)
    updated.update(changes)
    validate_lesson(updated)
    return updated


def select_lessons(
    rows: list[dict], *, team: str | None, statuses: frozenset[str] | None, limit: int
) -> list[dict]:
    """Return copies of the matching ``rows``, oldest first, at most ``limit`` of them."""
    matched = [
        row
        for row in rows
        if (team is None or row['team'] == team)
        and (statuses is None or row['status'] in statuses)
    ]
    matched.sort(key=lambda row: datetime.fromisoformat(row['created_ts']))
    return [copy.deepcopy(row) for row in matched[:limit]]


def split_closed_before(rows: list[dict], cutoff: datetime, limit: int) -> tuple[list[dict], int]:
    """Return the rows that survive a delete of closed lessons, and how many it removed.

    Only a closed lesson whose ``closed_ts`` is strictly before ``cutoff`` goes.
    """
    kept: list[dict] = []
    dropped = 0
    for row in rows:
        if dropped < limit and row['status'] == 'closed' and is_older_than(row['closed_ts'], cutoff):
            dropped += 1
        else:
            kept.append(row)
    return kept, dropped


def default_learning_state(team: str) -> dict:
    """Return the state a team has before any state is stored."""
    return {'team': team, 'last_assign_ts': None, 'draft_ts': [], 'last_notify_ts': None}


def validate_learning_state(team: str, state: object) -> None:
    """Refuse a per-team learning state that is not valid for ``team``."""
    validate_team(team)
    if not isinstance(state, dict):
        raise InvalidLessonRecordError('learning state must be a dict')
    for field in sorted(STATE_FIELDS):
        if field not in state:
            raise InvalidLessonRecordError(f'learning state is missing field {field}')
    if not set(state) <= STATE_FIELDS:
        raise InvalidLessonRecordError('learning state has an unknown field')
    if state['team'] != team:
        _refuse('team')
    _check_iso(state['last_assign_ts'], 'last_assign_ts', nullable=True)
    _check_iso(state['last_notify_ts'], 'last_notify_ts', nullable=True)
    drafts = state['draft_ts']
    if not isinstance(drafts, list) or len(drafts) > DRAFT_TS_MAX:
        _refuse('draft_ts')
    for stamp in drafts:
        _check_iso(stamp, 'draft_ts', nullable=False)


def _has_lesson_methods(candidate: Any) -> bool:
    return all(callable(getattr(candidate, name, None)) for name in LESSON_METHODS)


def _records_of(store: Any) -> Any:
    if not callable(getattr(store, 'records', None)):
        return None
    try:
        return store.records()
    except Exception as exc:  # noqa: BLE001 - a plugin's records() may raise anything; logged by type, feature off
        logger.warning('rule lesson records unavailable: %s', type(exc).__name__)
        return None


def lesson_records(store: Any) -> LessonRecords | None:
    """Return the rule-lesson capability of ``store``, or ``None`` when it has none.

    The store itself is tried first, then its ``records()`` view. A
    :class:`pipeline.store.FileStore` gets the file layout. Never raises.
    """
    if _has_lesson_methods(store):
        return store
    records = _records_of(store)
    if records is not None and _has_lesson_methods(records):
        return records
    # Imported here: both modules import this one, and pipeline.store sits near the line gate.
    from pipeline.store import FileStore
    from pipeline.store_file_rule_learning import FileLessonRecords

    if isinstance(store, FileStore):
        return FileLessonRecords(store)
    return None
