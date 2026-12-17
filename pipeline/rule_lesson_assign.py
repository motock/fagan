"""The daily assign batch (ADR 0018, decisions 4 and 9).

For a team with new correction signals, one ``rule_proposer`` call receives up
to 50 of the oldest unassigned signals and the team's lesson catalog, and
answers, per signal, an existing lesson, a new lesson, ``none`` or ``covered``
(a policy miss). Code validates every answer before anything is written: a
lesson id must be in the catalog sent, a signal id must be in the batch, and
anything else is dropped. A signal the answer omits stays unassigned for the
next day.

The team's call is capped at one per 24 hours. The cap is recorded before the
model is called, so a failure cannot cause a second call that day.

Logs and the audit event carry identifiers, counts and reason tokens only: never
a statement, an excerpt, the answer text or a prompt.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pipeline import audit, rule_proposal_model
from pipeline.actor import bind_namespace
from pipeline.correction_signals import SETTING_KEY
from pipeline.rule_learning_records import (
    MAX_SIGNAL_LIMIT,
    SignalAlreadyAssignedError,
    signal_records,
)
from pipeline.rule_lesson_count import narrowed_repo, threshold
from pipeline.rule_lesson_records import (
    DEFAULT_LESSON_LIMIT,
    LESSON_CATEGORIES,
    InvalidLessonRecordError,
    LessonStatusConflictError,
    lesson_records,
    validate_lesson,
)
from pipeline.rule_proposal_prompts import ASSIGN_SYSTEM, DATA_PREAMBLE, prompt_sha256
from pipeline.settings_store import effective_setting

logger = logging.getLogger(__name__)

ASSIGN_BATCH_LIMIT = 50
ASSIGN_INTERVAL = timedelta(hours=24)
ASSIGN_CATALOG_STATUSES = ("open", "proposed", "muted")
POLICY_CHAR_LIMIT = 8000
MAX_NEW_LESSONS_PER_CALL = 20
# Catalog room kept while signals are added, so a large batch cannot crowd out the catalog.
CATALOG_RESERVE_CHARS = 15000
AUDIT_ACTION = "rule_lesson.assigned"
FAILED_REASONS = ("model_error", "invalid_answer")


@dataclass
class AssignResult:
    """What one assign call did; ``reason`` names why nothing was assigned, when it was not."""

    called: bool
    assigned: int = 0
    new_lessons: int = 0
    none: int = 0
    policy_misses: int = 0
    dropped: int = 0
    reason: str | None = None


@dataclass
class _Tally:
    assigned: int = 0
    new_lessons: int = 0
    none: int = 0
    policy_misses: int = 0
    dropped: int = 0


@dataclass(frozen=True)
class _Decision:
    """One validated answer item: the signal, its assignment, and the lesson it names."""

    signal: dict
    assignment: str
    lesson_id: str | None
    new_lesson: dict | None


def _server_store() -> Any:
    # Imported here: pipeline.server imports this package's callers at load time.
    from pipeline import server

    return server._store


def run_assign(
    namespace: str, team: str, *, now: datetime, policy_text: str = "", store: Any = None
) -> AssignResult:
    """Assign the team's oldest unassigned signals in one model call, at most once a day.

    ``store`` is the record store to act on; when omitted, the server's store is used.
    """
    if (
        effective_setting(SETTING_KEY, namespace=namespace, team=team, repo="")["value"]
        is not True
    ):
        return AssignResult(called=False, reason="disabled")
    store = _server_store() if store is None else store
    signals = signal_records(store)
    lessons = lesson_records(store)
    if signals is None or lessons is None:
        return AssignResult(called=False, reason="no_capability")
    state = lessons.get_rule_learning_state(namespace, team)
    if _within_interval(state["last_assign_ts"], now):
        return AssignResult(called=False, reason="cap")
    batch = signals.list_correction_signals(
        namespace, team=team, unassigned_only=True, limit=ASSIGN_BATCH_LIMIT
    )
    if not batch:
        return AssignResult(called=False, reason="no_signals")
    lessons.put_rule_learning_state(
        namespace, team, {**state, "last_assign_ts": now.isoformat()}
    )
    catalog = lessons.list_lessons(
        namespace,
        team=team,
        statuses=ASSIGN_CATALOG_STATUSES,
        limit=DEFAULT_LESSON_LIMIT,
    )
    prompt, sent_batch, sent_catalog = _fit_input(policy_text, catalog, batch)
    newest = sent_batch[-1]
    try:
        answer, model = rule_proposal_model.call_rule_proposer(
            system=ASSIGN_SYSTEM,
            prompt=prompt,
            plan_name=newest["plan"],
            story_key=newest["story_key"],
        )
    except Exception as exc:  # noqa: BLE001 - fail closed on any model failure; logged by type only
        logger.warning(
            "rule lesson assign model call failed",
            extra={
                "namespace": namespace,
                "team": team,
                "reason": "model_error",
                "error_type": type(exc).__name__,
            },
        )
        return _finish(
            namespace,
            team,
            batch_size=len(sent_batch),
            model=None,
            tally=_Tally(),
            reason="model_error",
        )
    items = _answer_items(answer)
    if items is None:
        logger.warning(
            "rule lesson assign answer is not the expected shape",
            extra={"namespace": namespace, "team": team, "reason": "invalid_answer"},
        )
        return _finish(
            namespace,
            team,
            batch_size=len(sent_batch),
            model=model,
            tally=_Tally(),
            reason="invalid_answer",
        )
    applier = _Applier(namespace, team, now, signals, lessons, sent_batch, sent_catalog)
    tally = applier.apply(items)
    return _finish(
        namespace,
        team,
        batch_size=len(sent_batch),
        model=model,
        tally=tally,
        reason=None,
    )


def _within_interval(last_assign_ts: str | None, now: datetime) -> bool:
    return (
        last_assign_ts is not None
        and datetime.fromisoformat(last_assign_ts) > now - ASSIGN_INTERVAL
    )


def _fit_input(
    policy_text: str, catalog: list[dict], batch: list[dict]
) -> tuple[str, list[dict], list[dict]]:
    """Return the prompt and the signals and lessons it carries, sized to the model's input limit.

    Signals go in oldest first and the first one is always sent. While signals
    are added, room for the catalog is held back: the smaller of its full size
    and CATALOG_RESERVE_CHARS. The catalog then fills the remaining room newest
    first. Signals and lessons that do not fit stay out of the prompt, and the
    caller records only what was sent.
    """
    newest_first = sorted(
        catalog,
        key=lambda row: datetime.fromisoformat(row["last_signal_ts"]),
        reverse=True,
    )
    catalog_lines = [_catalog_line(row) for row in newest_first]
    signal_lines = [_signal_line(row) for row in batch]
    room = (
        rule_proposal_model.INPUT_CHAR_LIMIT
        - len(ASSIGN_SYSTEM)
        - len(_render(policy_text, [], []))
    )
    reserve = min(_section_length(catalog_lines), CATALOG_RESERVE_CHARS)
    signal_chars = 0
    sent_signals = 0
    for line in signal_lines:
        cost = _line_cost(line)
        if sent_signals and signal_chars + cost + reserve > room:
            break
        signal_chars += cost
        sent_signals += 1
    catalog_budget = room - signal_chars
    catalog_chars = 0
    sent_catalog: list[dict] = []
    for row, line in zip(newest_first, catalog_lines):
        cost = _line_cost(line)
        if catalog_chars + cost > catalog_budget:
            break
        catalog_chars += cost
        sent_catalog.append(row)
    prompt = _render(
        policy_text,
        [_catalog_line(row) for row in sent_catalog],
        signal_lines[:sent_signals],
    )
    return prompt, batch[:sent_signals], sent_catalog


def _render(policy_text: str, catalog_lines: list[str], signal_lines: list[str]) -> str:
    lines = [
        DATA_PREAMBLE,
        "POLICY TEXT:",
        policy_text[:POLICY_CHAR_LIMIT],
        "CATEGORIES: " + json.dumps(list(LESSON_CATEGORIES)),
        "LESSON CATALOG (one JSON object per line):",
        *catalog_lines,
        "SIGNALS (one JSON object per line):",
        *signal_lines,
    ]
    return "\n".join(lines)


def _catalog_line(row: dict) -> str:
    return json.dumps(
        {
            "lesson_id": row["lesson_id"],
            "statement": row["statement"],
            "category": row["category"],
        }
    )


def _signal_line(row: dict) -> str:
    return json.dumps(
        {
            "signal_id": row["signal_id"],
            "source": row["source"],
            "files": row["files"],
            "excerpt": row["excerpt"],
        }
    )


def _line_cost(line: str) -> int:
    """A line costs its length plus the newline that joins it to the line before."""
    return len(line) + 1


def _section_length(lines: list[str]) -> int:
    return sum(_line_cost(line) for line in lines)


def _answer_items(answer: str) -> list[Any] | None:
    parsed = _parse_object(answer)
    items = None if parsed is None else parsed.get("assignments")
    return items if isinstance(items, list) else None


def _parse_object(answer: str) -> dict | None:
    """Return the whole answer as one JSON object, or its outermost ``{...}`` when prose or a fence wraps it."""
    for text in (answer, _outermost_braces(answer)):
        if text is None:
            continue
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            continue
        return parsed if isinstance(parsed, dict) else None
    return None


def _outermost_braces(answer: str) -> str | None:
    start, end = answer.find("{"), answer.rfind("}")
    return answer[start : end + 1] if 0 <= start < end else None


class _Applier:
    """Validates each answer item against the batch and catalog, then writes the accepted ones."""

    def __init__(
        self,
        namespace: str,
        team: str,
        now: datetime,
        signals: Any,
        lessons: Any,
        batch: list[dict],
        catalog: list[dict],
    ) -> None:
        self.namespace = namespace
        self.team = team
        self.now = now
        self.signals = signals
        self.lessons = lessons
        self.by_id = {row["signal_id"]: row for row in batch}
        self.catalog_ids = {row["lesson_id"] for row in catalog}
        self.handled: set[str] = set()
        self.touched: set[str] = set()
        self.created = 0
        self.tally = _Tally()

    def apply(self, items: list[Any]) -> _Tally:
        for item in items:
            decision = self._decide(item)
            if decision is None or not self._write(decision):
                self.tally.dropped += 1
        self._narrow_repos()
        return self.tally

    def _decide(self, item: Any) -> _Decision | None:
        if not isinstance(item, dict):
            return None
        signal = self._claim(item.get("signal_id"))
        if signal is None:
            return None
        shape = set(item) - {"signal_id"}
        if len(shape) != 1:
            return None
        (key,) = shape
        value = item[key]
        if key == "none":
            return _Decision(signal, "none", None, None) if value is True else None
        if key == "lesson_id":
            return self._existing(signal, "lesson", value)
        if key == "covered":
            if isinstance(value, dict):
                return self._new(signal, "policy_miss", value)
            return self._existing(signal, "policy_miss", value)
        if key == "new_lesson":
            return self._new(signal, "lesson", value)
        return None

    def _claim(self, signal_id: Any) -> dict | None:
        """Return the batch signal for ``signal_id``; the first item naming it decides, later ones are dropped."""
        if (
            not isinstance(signal_id, str)
            or signal_id not in self.by_id
            or signal_id in self.handled
        ):
            return None
        self.handled.add(signal_id)
        return self.by_id[signal_id]

    def _existing(
        self, signal: dict, assignment: str, lesson_id: Any
    ) -> _Decision | None:
        if not isinstance(lesson_id, str) or lesson_id not in self.catalog_ids:
            return None
        return _Decision(signal, assignment, lesson_id, None)

    def _new(self, signal: dict, assignment: str, value: Any) -> _Decision | None:
        if not isinstance(value, dict) or set(value) != {"statement", "category"}:
            return None
        record = {
            "lesson_id": uuid.uuid4().hex,
            "team": self.team,
            "repo": "",
            "statement": value["statement"],
            "category": value["category"],
            "status": "open",
            "created_ts": self.now.isoformat(),
            "last_signal_ts": signal["ts"],
            "muted_until": None,
            "closed_ts": None,
            "assign_prompt_sha256": prompt_sha256(ASSIGN_SYSTEM),
        }
        try:
            validate_lesson(record)
        except InvalidLessonRecordError:
            return None
        return _Decision(signal, assignment, record["lesson_id"], record)

    def _write(self, decision: _Decision) -> bool:
        """Save the item's new lesson, then assign its signal; a refused item writes nothing to the signal."""
        if decision.new_lesson is not None and (
            self.created >= MAX_NEW_LESSONS_PER_CALL
            or not self._save_lesson(decision.new_lesson)
        ):
            return False
        try:
            self.signals.assign_correction_signal(
                self.namespace,
                decision.signal["signal_id"],
                assignment=decision.assignment,
                lesson_id=decision.lesson_id,
            )
        except (SignalAlreadyAssignedError, KeyError):
            # A lesson saved for this item stays unused. It has no signal, closes
            # after 90 days, and still counts toward the per-call cap.
            # KeyError: the signal was pruned after the batch was read.
            return False
        self._count(decision)
        if decision.new_lesson is not None:
            self.tally.new_lessons += 1
        if decision.lesson_id is not None:
            self.touched.add(decision.lesson_id)
            self._bump_last_signal(decision.lesson_id, decision.signal["ts"])
        return True

    def _save_lesson(self, record: dict) -> bool:
        try:
            self.lessons.put_lesson(self.namespace, record)
        except Exception as exc:  # noqa: BLE001 - a failed save drops this item only; logged by type
            logger.warning(
                "rule lesson assign could not save a new lesson",
                extra={
                    "namespace": self.namespace,
                    "team": self.team,
                    "reason": "store_error",
                    "error_type": type(exc).__name__,
                },
            )
            return False
        self.created += 1
        return True

    def _count(self, decision: _Decision) -> None:
        if decision.assignment == "lesson":
            self.tally.assigned += 1
        elif decision.assignment == "policy_miss":
            self.tally.policy_misses += 1
        else:
            self.tally.none += 1

    def _bump_last_signal(self, lesson_id: str, ts: str) -> None:
        row = self.lessons.get_lesson(self.namespace, lesson_id)
        if row is None or datetime.fromisoformat(ts) <= datetime.fromisoformat(
            row["last_signal_ts"]
        ):
            return
        self._update_lesson(lesson_id, last_signal_ts=ts)

    def _narrow_repos(self) -> None:
        if not self.touched:
            return
        _, window_days = threshold(self.namespace, self.team)
        team_signals = self.signals.list_correction_signals(
            self.namespace,
            team=self.team,
            since=self.now - timedelta(days=window_days),
            limit=MAX_SIGNAL_LIMIT,
        )
        for lesson_id in sorted(self.touched):
            counted = [
                row
                for row in team_signals
                if row["lesson_id"] == lesson_id and row["assignment"] == "lesson"
            ]
            repo = narrowed_repo(counted)
            row = self.lessons.get_lesson(self.namespace, lesson_id)
            if row is not None and row["repo"] != repo:
                self._update_lesson(lesson_id, repo=repo)

    def _update_lesson(self, lesson_id: str, **changes: Any) -> None:
        row = self.lessons.get_lesson(self.namespace, lesson_id)
        if row is None:
            return
        try:
            self.lessons.update_lesson(
                self.namespace, lesson_id, expected_status=row["status"], **changes
            )
        except LessonStatusConflictError:
            # A status change landed first; the signal's assignment is already recorded.
            return


def _finish(
    namespace: str,
    team: str,
    *,
    batch_size: int,
    model: str | None,
    tally: _Tally,
    reason: str | None,
) -> AssignResult:
    """Write the one audit event for a call and return its result."""
    outcome = "failed" if reason in FAILED_REASONS else "succeeded"
    detail = {
        "prompt_sha256": prompt_sha256(ASSIGN_SYSTEM),
        "model": model,
        "signals": batch_size,
        "assigned": tally.assigned,
        "new_lessons": tally.new_lessons,
        "policy_misses": tally.policy_misses,
        "dropped": tally.dropped,
        "reason": reason,
    }
    with bind_namespace(namespace):
        audit.append_host_audit(
            action=AUDIT_ACTION,
            outcome=outcome,
            target={"namespace": namespace, "team": team},
            detail=detail,
        )
    return AssignResult(
        called=True,
        assigned=tally.assigned,
        new_lessons=tally.new_lessons,
        none=tally.none,
        policy_misses=tally.policy_misses,
        dropped=tally.dropped,
        reason=reason,
    )
