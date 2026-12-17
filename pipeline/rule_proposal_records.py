"""The rule-proposal record kind (ADR 0018, decisions 7 and 12).

A proposal is one draft rule an operator may accept, produced for a lesson. Core
keeps its own record of every proposal: the weekly draft cap, the refused-by-guard
count and the audit trail read it. When a sink plugin is present, core also hands
it a copy; ``delivered`` records that hand-over, and the sink owns the lifecycle
after it.

The capability is OPTIONAL, like correction signals: it is not in
:data:`pipeline.store_records.RECORD_STORE_METHODS`, and :func:`proposal_records`
returns ``None`` for a store that does not offer it.

Refusals name the offending field, never its value: a proposal carries rule text
and rationale that must not become a second copy in an error message.
"""

from __future__ import annotations

import copy
import logging
import re
from collections.abc import Iterable
from datetime import datetime
from typing import Any, Protocol

from pipeline.rule_learning_records import DEFAULT_PRUNE_LIMIT
from pipeline.rule_lesson_records import LESSON_CATEGORIES
from pipeline.store_prune import is_older_than
from pipeline.store_records import RecordStoreError

logger = logging.getLogger(__name__)

PROPOSAL_STATUSES = ('pending', 'refused_guard', 'expired')
PROPOSAL_SCOPES = ('team', 'repo')
RULE_TEXT_MAX = 400
RATIONALE_MAX = 300
MAX_EVIDENCE = 8
DEFAULT_PROPOSAL_LIMIT = 100
MAX_PROPOSAL_LIMIT = 500

PROPOSAL_FIELDS = frozenset(
    {
        'proposal_id',
        'ts',
        'team',
        'repo',
        'lesson_id',
        'status',
        'scope',
        'target_file',
        'target_sha256',
        'category',
        'rule_text',
        'rationale',
        'evidence',
        'reason_tokens',
        'model',
        'prompt_sha256',
        'policy_misses',
        'delivered',
    }
)
PROPOSAL_METHODS = (
    'append_rule_proposal',
    'list_rule_proposals',
    'mark_rule_proposal_delivered',
    'expire_rule_proposal',
    'prune_rule_proposals',
)

_ID_RE = re.compile(r'[0-9a-f]{32}')
_SHA_RE = re.compile(r'[0-9a-f]{64}')
_REPO_RE = re.compile(r'[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+')
#: A guard reason is an identifier such as ``secret_like``, never free text.
_TOKEN_RE = re.compile(r'[a-z0-9_]{1,64}')
_TEAM_MAX = 64
_REPO_MAX = 300
_TARGET_FILE_MAX = 100
_MODEL_MAX = 200


class InvalidProposalRecordError(RecordStoreError, ValueError):
    """A rule proposal is not valid. The message names the field only."""


class DuplicateProposalError(RecordStoreError):
    """A proposal with this ``proposal_id`` is already recorded."""


class ProposalStatusConflictError(RecordStoreError):
    """The proposal is not in a state that allows the change; nothing was changed."""


class RuleProposalRecords(Protocol):
    """The optional rule-proposal capability a store may implement."""

    def append_rule_proposal(self, namespace: str, record: dict) -> None: ...

    def list_rule_proposals(
        self,
        namespace: str,
        *,
        team: str | None = None,
        statuses: Iterable[str] | None = None,
        since: datetime | None = None,
        limit: int = DEFAULT_PROPOSAL_LIMIT,
    ) -> list[dict]: ...

    def mark_rule_proposal_delivered(self, namespace: str, proposal_id: str) -> None: ...

    def expire_rule_proposal(self, namespace: str, proposal_id: str) -> None: ...

    def prune_rule_proposals(
        self, namespace: str, older_than: datetime, limit: int = DEFAULT_PRUNE_LIMIT
    ) -> int: ...


def _refuse(field: str) -> None:
    raise InvalidProposalRecordError(f'rule proposal field {field} is invalid')


def _check_text(value: Any, field: str, minimum: int, maximum: int) -> None:
    if not isinstance(value, str) or not minimum <= len(value) <= maximum:
        _refuse(field)


def _check_pattern(value: Any, field: str, pattern: re.Pattern[str]) -> None:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        _refuse(field)


def _check_count(value: Any, field: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        _refuse(field)


def _check_flag(value: Any, field: str) -> None:
    if not isinstance(value, bool):
        _refuse(field)


def _check_repo(value: Any) -> None:
    if value == '':
        return
    if not isinstance(value, str) or len(value) > _REPO_MAX or _REPO_RE.fullmatch(value) is None:
        _refuse('repo')


def _check_ts(value: Any) -> None:
    if not isinstance(value, str):
        _refuse('ts')
    try:
        stamped = datetime.fromisoformat(value)
    except ValueError:
        _refuse('ts')
    if stamped.utcoffset() is None:
        _refuse('ts')


def _check_text_fields(record: dict) -> None:
    """Check the rule text and rationale against the status: a refused draft holds neither."""
    if record['status'] == 'refused_guard':
        if record['rule_text'] is not None:
            _refuse('rule_text')
        if record['rationale'] is not None:
            _refuse('rationale')
        return
    _check_text(record['rule_text'], 'rule_text', 1, RULE_TEXT_MAX)
    if record['rationale'] is not None:
        _check_text(record['rationale'], 'rationale', 0, RATIONALE_MAX)


def _check_evidence(value: Any) -> None:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_EVIDENCE:
        _refuse('evidence')
    for signal_id in value:
        _check_pattern(signal_id, 'evidence', _ID_RE)


def _check_reason_tokens(record: dict) -> None:
    tokens = record['reason_tokens']
    if not isinstance(tokens, list):
        _refuse('reason_tokens')
    if (len(tokens) > 0) != (record['status'] == 'refused_guard'):
        _refuse('reason_tokens')
    for token in tokens:
        _check_pattern(token, 'reason_tokens', _TOKEN_RE)


def validate_proposal(record: object) -> None:
    """Refuse a rule proposal that is not a valid record of this kind."""
    if not isinstance(record, dict):
        raise InvalidProposalRecordError('rule proposal must be a dict')
    for field in sorted(PROPOSAL_FIELDS):
        if field not in record:
            raise InvalidProposalRecordError(f'rule proposal is missing field {field}')
    if not set(record) <= PROPOSAL_FIELDS:
        raise InvalidProposalRecordError('rule proposal has an unknown field')
    _check_pattern(record['proposal_id'], 'proposal_id', _ID_RE)
    _check_ts(record['ts'])
    _check_text(record['team'], 'team', 1, _TEAM_MAX)
    _check_repo(record['repo'])
    _check_pattern(record['lesson_id'], 'lesson_id', _ID_RE)
    if record['status'] not in PROPOSAL_STATUSES:
        _refuse('status')
    if record['scope'] not in PROPOSAL_SCOPES:
        _refuse('scope')
    if record['target_file'] is not None:
        _check_text(record['target_file'], 'target_file', 0, _TARGET_FILE_MAX)
    if record['target_sha256'] != '':
        _check_pattern(record['target_sha256'], 'target_sha256', _SHA_RE)
    if record['category'] not in LESSON_CATEGORIES:
        _refuse('category')
    _check_text_fields(record)
    _check_evidence(record['evidence'])
    _check_reason_tokens(record)
    _check_text(record['model'], 'model', 0, _MODEL_MAX)
    _check_pattern(record['prompt_sha256'], 'prompt_sha256', _SHA_RE)
    _check_count(record['policy_misses'], 'policy_misses')
    _check_flag(record['delivered'], 'delivered')


def validate_new_proposal(record: dict) -> None:
    """Refuse a proposal for appending: a valid record that is not yet delivered."""
    validate_proposal(record)
    if record['delivered']:
        _refuse('delivered')


def validate_list_proposals_args(
    statuses: Iterable[str] | None, since: object, limit: object
) -> None:
    """Refuse a list request whose filter, time or size bound no store may serve."""
    if statuses is not None and (
        isinstance(statuses, str) or any(s not in PROPOSAL_STATUSES for s in statuses)
    ):
        raise ValueError('statuses must name known proposal statuses')
    if since is not None and (not isinstance(since, datetime) or since.utcoffset() is None):
        raise ValueError('since must be a timezone-aware datetime')
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PROPOSAL_LIMIT:
        raise ValueError(f'limit must be an integer from 1 to {MAX_PROPOSAL_LIMIT}')


def select_proposals(
    rows: list[dict],
    *,
    team: str | None,
    statuses: frozenset[str] | None,
    since: datetime | None,
    limit: int,
) -> list[dict]:
    """Return copies of the matching ``rows``, newest first, at most ``limit`` of them.

    Among equal stamps the later append comes first.
    """
    matched = [
        row
        for row in reversed(rows)
        if (team is None or row['team'] == team)
        and (statuses is None or row['status'] in statuses)
        and (since is None or datetime.fromisoformat(row['ts']) >= since)
    ]
    matched.sort(key=lambda row: datetime.fromisoformat(row['ts']), reverse=True)
    return [copy.deepcopy(row) for row in matched[:limit]]


def is_prunable(row: dict) -> bool:
    """A proposal is pruned once delivered or no longer pending; an undelivered pending one stays."""
    return bool(row['delivered']) or row['status'] != 'pending'


def split_proposals(
    rows: list[dict], older_than: datetime, limit: int
) -> tuple[list[dict], int]:
    """Return the rows that survive a prune and how many it removed.

    A row whose stamp cannot be trusted is kept (see
    :func:`pipeline.store_prune.is_older_than`).
    """
    kept: list[dict] = []
    dropped = 0
    for row in rows:
        if dropped < limit and is_prunable(row) and is_older_than(row.get('ts'), older_than):
            dropped += 1
        else:
            kept.append(row)
    return kept, dropped


def check_expirable(row: dict) -> None:
    """Refuse an expiry unless the proposal is pending and not yet delivered."""
    if row['status'] != 'pending' or row['delivered']:
        raise ProposalStatusConflictError('rule proposal is not pending and undelivered')


def _has_proposal_methods(candidate: Any) -> bool:
    return all(callable(getattr(candidate, name, None)) for name in PROPOSAL_METHODS)


def _records_of(store: Any) -> Any:
    if not callable(getattr(store, 'records', None)):
        return None
    try:
        return store.records()
    except Exception as exc:  # noqa: BLE001 - a plugin's records() may raise anything; logged by type, feature off
        logger.warning('rule proposal records unavailable: %s', type(exc).__name__)
        return None


def proposal_records(store: Any) -> RuleProposalRecords | None:
    """Return the rule-proposal capability of ``store``, or ``None`` when it has none.

    The store itself is tried first, then its ``records()`` view. A
    :class:`pipeline.store.FileStore` gets the file layout. Never raises.
    """
    if _has_proposal_methods(store):
        return store
    records = _records_of(store)
    if records is not None and _has_proposal_methods(records):
        return records
    # Imported here: the file layout imports this module through the store chain.
    from pipeline.store import FileStore
    from pipeline.store_file_rule_learning import FileRuleProposals

    if isinstance(store, FileStore):
        return FileRuleProposals(store)
    return None

