"""The JSONL file layout of the correction-signal capability (ADR 0018, decision 7).

Every signal is one JSON line in ``correction-signals.jsonl`` in the plans
directory, in append order. Appends are flushed and fsynced. Assign and prune
rewrite the whole file through a temp file and ``os.replace``, under one
process-wide lock, so a reader sees the old file or the new one, never a
half-written one.

A line that is not a valid record is skipped on read and logged by line number
only. It is left in place on every rewrite, so a corrupt line is never silently
dropped by a later write.

Only the default namespace is served, as :class:`pipeline.store.FileRecords`
does. The file store is the host of this view and supplies ``_plans_dir``.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
import threading
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from pipeline.rule_learning_records import (
    DEFAULT_PRUNE_LIMIT,
    DEFAULT_SIGNAL_LIMIT,
    DuplicateSignalError,
    apply_assignment,
    select_signals,
    validate_assignment_request,
    validate_list_args,
    validate_new_signal,
    validate_prune_args,
    validate_signal,
)
from pipeline.rule_lesson_records import (
    DEFAULT_LESSON_LIMIT,
    DuplicateLessonError,
    apply_lesson_update,
    default_learning_state,
    select_lessons,
    split_closed_before,
    validate_learning_state,
    validate_lesson,
    validate_lesson_id,
    validate_list_lessons_args,
    validate_team,
    validate_update_request,
)
from pipeline.rule_proposal_records import (
    DEFAULT_PROPOSAL_LIMIT,
    DuplicateProposalError,
    check_expirable,
    select_proposals,
    split_proposals,
    validate_list_proposals_args,
    validate_new_proposal,
)
from pipeline.store import FileRecords
from pipeline.store_prune import is_older_than
from pipeline.store_records import RecordStoreError, validate_namespace

logger = logging.getLogger(__name__)

SIGNAL_FILE_NAME = 'correction-signals.jsonl'

#: Serialises every access to the signal file within this process.
_FILE_LOCK = threading.Lock()


def _decode(line: str) -> dict | None:
    """Return the record ``line`` holds, or ``None`` when it is not a valid signal."""
    try:
        record = json.loads(line)
        validate_signal(record)
    except ValueError:
        return None
    return record


class FileCorrectionSignals:
    """The correction-signal capability over one :class:`pipeline.store.FileStore`."""

    def __init__(self, store: Any, plans_dir: Path | None = None) -> None:
        self._store = store
        # ``None`` reads the store's plans directory live; a directory binds this view to one place.
        self._plans_dir = plans_dir

    def _refuse_other_namespace(self, namespace: str) -> None:
        validate_namespace(namespace)
        # The default-only rule of the file layout lives in FileRecords; reuse it rather than restate it.
        FileRecords(self._store)._refuse_other_namespace(namespace)

    def _directory(self) -> Path:
        return self._plans_dir if self._plans_dir is not None else self._store._plans_dir()

    def _path(self) -> Path:
        return self._directory() / SIGNAL_FILE_NAME

    def _read_text(self) -> str:
        try:
            return self._path().read_text(encoding='utf-8')
        except FileNotFoundError:
            return ''

    def _write_lines(self, lines: list[str]) -> None:
        """Replace the signal file with ``lines`` atomically."""
        plans = self._directory()
        fd, tmp_name = tempfile.mkstemp(dir=str(plans), prefix='.correction-signals-', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(''.join(line + '\n' for line in lines))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self._path())
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def append_correction_signal(self, namespace: str, record: dict) -> None:
        """Append one correction signal; a repeated id is refused and nothing is written."""
        self._refuse_other_namespace(namespace)
        validate_new_signal(record)
        line = json.dumps(record, sort_keys=True)
        with _FILE_LOCK:
            text = self._read_text()
            if any(
                decoded is not None and decoded['signal_id'] == record['signal_id']
                for decoded in map(_decode, text.splitlines())
            ):
                raise DuplicateSignalError('correction signal id already recorded')
            # A last line without its newline (a crash mid-write) must not absorb this one.
            prefix = '' if not text or text.endswith('\n') else '\n'
            with self._path().open('a', encoding='utf-8') as handle:
                handle.write(prefix + line + '\n')
                handle.flush()
                os.fsync(handle.fileno())

    def list_correction_signals(
        self,
        namespace: str,
        *,
        team: str | None = None,
        since: datetime | None = None,
        unassigned_only: bool = False,
        limit: int = DEFAULT_SIGNAL_LIMIT,
    ) -> list[dict]:
        """Return the matching signals, oldest first; corrupt lines are skipped and logged."""
        self._refuse_other_namespace(namespace)
        validate_list_args(since, limit)
        with _FILE_LOCK:
            lines = self._read_text().splitlines()
        rows = []
        for number, line in enumerate(lines, start=1):
            decoded = _decode(line)
            if decoded is None:
                logger.warning('correction signal line %d is not a valid record; skipped', number)
                continue
            rows.append(decoded)
        return select_signals(
            rows, team=team, since=since, unassigned_only=unassigned_only, limit=limit
        )

    def assign_correction_signal(
        self,
        namespace: str,
        signal_id: str,
        *,
        assignment: str,
        lesson_id: str | None = None,
    ) -> None:
        """Assign a recorded signal once; an unknown id raises ``KeyError``."""
        self._refuse_other_namespace(namespace)
        validate_assignment_request(assignment, lesson_id)
        with _FILE_LOCK:
            lines = self._read_text().splitlines()
            for index, line in enumerate(lines):
                decoded = _decode(line)
                if decoded is not None and decoded['signal_id'] == signal_id:
                    apply_assignment(decoded, assignment, lesson_id)
                    lines[index] = json.dumps(decoded, sort_keys=True)
                    self._write_lines(lines)
                    return
        raise KeyError('unknown correction signal')

    def prune_correction_signals(
        self, namespace: str, older_than: datetime, limit: int = DEFAULT_PRUNE_LIMIT
    ) -> int:
        """Delete up to ``limit`` signals strictly older than ``older_than``; return the count."""
        self._refuse_other_namespace(namespace)
        validate_prune_args(namespace, older_than, limit)
        with _FILE_LOCK:
            kept: list[str] = []
            dropped = 0
            for line in self._read_text().splitlines():
                decoded = _decode(line)
                if (
                    decoded is not None
                    and dropped < limit
                    and is_older_than(decoded['ts'], older_than)
                ):
                    dropped += 1
                else:
                    kept.append(line)
            if dropped:
                self._write_lines(kept)
            return dropped


LESSON_FILE_NAME = 'rule-lessons.json'
STATE_FILE_NAME = 'rule-learning-state.json'


def _replace_text(path: Path, text: str) -> None:
    """Replace the file at ``path`` with ``text`` atomically; a failure leaves the old file."""
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f'.{path.name}-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class FileLessonRecords:
    """The rule-lesson capability over one :class:`pipeline.store.FileStore`.

    Lessons are one JSON list in ``rule-lessons.json`` and learning state one JSON
    object keyed by team in ``rule-learning-state.json``. Every write rewrites its
    whole file through :func:`_replace_text`, under the process-wide lock.

    A file that is not valid JSON is refused, not repaired: a read or a write
    raises :class:`RecordStoreError` and leaves the file as it was.
    """

    def __init__(self, store: Any, plans_dir: Path | None = None) -> None:
        self._store = store
        # ``None`` reads the store's plans directory live; a directory binds this view to one place.
        self._plans_dir = plans_dir

    def _refuse_other_namespace(self, namespace: str) -> None:
        validate_namespace(namespace)
        FileRecords(self._store)._refuse_other_namespace(namespace)

    def _directory(self) -> Path:
        return self._plans_dir if self._plans_dir is not None else self._store._plans_dir()

    def _read_document(self, name: str, empty: Any) -> Any:
        try:
            text = (self._directory() / name).read_text(encoding='utf-8')
        except FileNotFoundError:
            return empty()
        try:
            return json.loads(text)
        except ValueError:
            raise RecordStoreError(f'{name} is not valid JSON') from None

    def _write_document(self, name: str, document: Any) -> None:
        directory = self._directory()
        directory.mkdir(parents=True, exist_ok=True)
        _replace_text(directory / name, json.dumps(document, sort_keys=True, indent=2) + '\n')

    def _read_lessons(self) -> list[dict]:
        return self._read_document(LESSON_FILE_NAME, list)

    def _read_states(self) -> dict[str, dict]:
        return self._read_document(STATE_FILE_NAME, dict)

    def put_lesson(self, namespace: str, record: dict) -> None:
        """Record one lesson; a repeated id is refused and nothing is written."""
        self._refuse_other_namespace(namespace)
        validate_lesson(record)
        with _FILE_LOCK:
            rows = self._read_lessons()
            if any(row['lesson_id'] == record['lesson_id'] for row in rows):
                raise DuplicateLessonError('lesson id already recorded')
            rows.append(record)
            self._write_document(LESSON_FILE_NAME, rows)

    def get_lesson(self, namespace: str, lesson_id: str) -> dict | None:
        """Return a copy of the lesson with ``lesson_id``, or ``None`` when there is none."""
        self._refuse_other_namespace(namespace)
        validate_lesson_id(lesson_id)
        with _FILE_LOCK:
            rows = self._read_lessons()
        for row in rows:
            if row['lesson_id'] == lesson_id:
                return row
        return None

    def list_lessons(
        self,
        namespace: str,
        *,
        team: str | None = None,
        statuses: Iterable[str] | None = None,
        limit: int = DEFAULT_LESSON_LIMIT,
    ) -> list[dict]:
        """Return the matching lessons, oldest first."""
        self._refuse_other_namespace(namespace)
        selected = validate_list_lessons_args(team=team, statuses=statuses, limit=limit)
        with _FILE_LOCK:
            rows = self._read_lessons()
        return select_lessons(rows, team=team, statuses=selected, limit=limit)

    def update_lesson(
        self, namespace: str, lesson_id: str, *, expected_status: str, **changes: Any
    ) -> dict:
        """Change a lesson's allowed fields if its status is ``expected_status``; return the result."""
        self._refuse_other_namespace(namespace)
        validate_lesson_id(lesson_id)
        validate_update_request(expected_status, changes)
        with _FILE_LOCK:
            rows = self._read_lessons()
            for index, row in enumerate(rows):
                if row['lesson_id'] == lesson_id:
                    updated = apply_lesson_update(row, expected_status, changes)
                    rows[index] = updated
                    self._write_document(LESSON_FILE_NAME, rows)
                    return copy.deepcopy(updated)
        raise KeyError('unknown lesson')

    def delete_lessons_closed_before(
        self, namespace: str, cutoff: datetime, limit: int = DEFAULT_PRUNE_LIMIT
    ) -> int:
        """Delete up to ``limit`` closed lessons closed strictly before ``cutoff``; return the count."""
        self._refuse_other_namespace(namespace)
        validate_prune_args(namespace, cutoff, limit)
        with _FILE_LOCK:
            kept, dropped = split_closed_before(self._read_lessons(), cutoff, limit)
            if dropped:
                self._write_document(LESSON_FILE_NAME, kept)
            return dropped

    def get_rule_learning_state(self, namespace: str, team: str) -> dict:
        """Return a copy of ``team``'s learning state, or the default when none is stored."""
        self._refuse_other_namespace(namespace)
        validate_team(team)
        with _FILE_LOCK:
            state = self._read_states().get(team)
        return default_learning_state(team) if state is None else copy.deepcopy(state)

    def put_rule_learning_state(self, namespace: str, team: str, state: dict) -> None:
        """Store ``team``'s learning state, replacing any earlier one."""
        self._refuse_other_namespace(namespace)
        validate_learning_state(team, state)
        with _FILE_LOCK:
            states = self._read_states()
            states[team] = state
            self._write_document(STATE_FILE_NAME, states)


PROPOSAL_FILE_NAME = 'rule-proposals.json'


def _find_proposal(rows: list[dict], proposal_id: str) -> dict:
    for row in rows:
        if row['proposal_id'] == proposal_id:
            return row
    raise KeyError('unknown rule proposal')


class FileRuleProposals:
    """The rule-proposal capability over one :class:`pipeline.store.FileStore`.

    Proposals are one JSON list in ``rule-proposals.json``, in append order. Every
    write rewrites the whole file through :func:`_replace_text`, under the
    process-wide lock. A file that is not valid JSON is refused, not repaired.
    """

    def __init__(self, store: Any, plans_dir: Path | None = None) -> None:
        self._store = store
        # ``None`` reads the store's plans directory live; a directory binds this view to one place.
        self._plans_dir = plans_dir

    def _refuse_other_namespace(self, namespace: str) -> None:
        validate_namespace(namespace)
        FileRecords(self._store)._refuse_other_namespace(namespace)

    def _directory(self) -> Path:
        return self._plans_dir if self._plans_dir is not None else self._store._plans_dir()

    def _read_rows(self) -> list[dict]:
        try:
            text = (self._directory() / PROPOSAL_FILE_NAME).read_text(encoding='utf-8')
        except FileNotFoundError:
            return []
        try:
            rows = json.loads(text)
        except ValueError:
            raise RecordStoreError(f'{PROPOSAL_FILE_NAME} is not valid JSON') from None
        if not isinstance(rows, list):
            raise RecordStoreError(f'{PROPOSAL_FILE_NAME} is not a JSON list')
        return rows

    def _write_rows(self, rows: list[dict]) -> None:
        directory = self._directory()
        directory.mkdir(parents=True, exist_ok=True)
        _replace_text(
            directory / PROPOSAL_FILE_NAME, json.dumps(rows, sort_keys=True, indent=2) + '\n'
        )

    def append_rule_proposal(self, namespace: str, record: dict) -> None:
        """Record one proposal; a repeated id is refused and nothing is written."""
        self._refuse_other_namespace(namespace)
        validate_new_proposal(record)
        with _FILE_LOCK:
            rows = self._read_rows()
            if any(row['proposal_id'] == record['proposal_id'] for row in rows):
                raise DuplicateProposalError('rule proposal id already recorded')
            rows.append(record)
            self._write_rows(rows)

    def list_rule_proposals(
        self,
        namespace: str,
        *,
        team: str | None = None,
        statuses: Iterable[str] | None = None,
        since: datetime | None = None,
        limit: int = DEFAULT_PROPOSAL_LIMIT,
    ) -> list[dict]:
        """Return the matching proposals, newest first."""
        self._refuse_other_namespace(namespace)
        wanted = None if statuses is None else tuple(statuses)
        validate_list_proposals_args(wanted, since, limit)
        selected = None if wanted is None else frozenset(wanted)
        with _FILE_LOCK:
            rows = self._read_rows()
        return select_proposals(rows, team=team, statuses=selected, since=since, limit=limit)

    def mark_rule_proposal_delivered(self, namespace: str, proposal_id: str) -> None:
        """Record that the sink has a copy; repeating it changes nothing. An unknown id raises ``KeyError``."""
        self._refuse_other_namespace(namespace)
        with _FILE_LOCK:
            rows = self._read_rows()
            _find_proposal(rows, proposal_id)['delivered'] = True
            self._write_rows(rows)

    def expire_rule_proposal(self, namespace: str, proposal_id: str) -> None:
        """Expire a pending, undelivered proposal; any other state is refused and nothing is written."""
        self._refuse_other_namespace(namespace)
        with _FILE_LOCK:
            rows = self._read_rows()
            row = _find_proposal(rows, proposal_id)
            check_expirable(row)
            row['status'] = 'expired'
            self._write_rows(rows)

    def prune_rule_proposals(
        self, namespace: str, older_than: datetime, limit: int = DEFAULT_PRUNE_LIMIT
    ) -> int:
        """Delete up to ``limit`` prunable proposals strictly older than ``older_than``; return the count."""
        self._refuse_other_namespace(namespace)
        validate_prune_args(namespace, older_than, limit)
        with _FILE_LOCK:
            kept, dropped = split_proposals(self._read_rows(), older_than, limit)
            if dropped:
                self._write_rows(kept)
            return dropped
