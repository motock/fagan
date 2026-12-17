"""Draft one rule proposal for each lesson at threshold (ADR 0018, decisions 8, 9, 12, 13).

For a team's open lessons at threshold, one ``rule_proposer`` call per lesson
answers with strict JSON: a draft rule, or ``{"no_rule": ...}``. Code checks
the answer's shape before anything is written. The guard then runs on the
drafted text: a refused draft is stored as ``refused_guard`` with reason
tokens and no text. A draft that passes is stored as ``pending``.

At most three draft calls per team in any seven days. Each call's time is
recorded before the call, so a failed call still uses its place in the week.

Store the proposal first, then move the lesson from ``open`` to ``proposed``.
A refused draft also moves its lesson to ``proposed``, so the same lesson is
not redrafted every week; the lifecycle closes it after the signal retention
period when no new signal arrives.

Logs and the audit event carry identifiers, counts and reason tokens only:
never a rule text, a rationale, a statement, an excerpt, a prompt or a model
answer.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pipeline import audit, rule_guard, rule_proposal_model
from pipeline.actor import bind_namespace
from pipeline.correction_signals import SETTING_KEY
from pipeline.rule_learning_records import EXCERPT_MAX, MAX_SIGNAL_LIMIT, signal_records
from pipeline.rule_lesson_assign import _parse_object
from pipeline.rule_lesson_count import at_threshold, lesson_counts, threshold
from pipeline.rule_lesson_records import (
    DEFAULT_LESSON_LIMIT,
    LESSON_CATEGORIES,
    LessonStatusConflictError,
    lesson_records,
)
from pipeline.rule_proposal_prompts import DATA_PREAMBLE, DRAFT_SYSTEM, prompt_sha256
from pipeline.rule_proposal_records import MAX_EVIDENCE, RATIONALE_MAX, proposal_records
from pipeline.settings_store import effective_setting

logger = logging.getLogger(__name__)

DRAFT_CALLS_PER_WEEK = 3
DRAFT_WINDOW = timedelta(days=7)
POLICY_CHAR_LIMIT = 8000
AUDIT_DRAFTED = "rule_proposal.drafted"
AUDIT_REFUSED = "rule_proposal.refused_guard"
DRAFT_KEYS = frozenset(
    {"rule_text", "target_file", "category", "rationale", "evidence"}
)
# A new policy file: the same name rule the policy files and the store use.
_NEW_FILE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,60}\.md")
_WEEK_SECONDS = int(DRAFT_WINDOW.total_seconds())
# Candidates start from a position that moves three places each week, not from
# the oldest. A lesson whose answer is no_rule or discarded stays open, so an
# oldest-first order would spend the weekly calls on the same three lessons
# every week and leave the rest waiting for good.
_ROTATION_STEP = 3


class _Discarded(Exception):
    """An answer outside the documented shape. ``reason`` is a fixed token, never the answer."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class _NoRule:
    pass


@dataclass(frozen=True)
class _Draft:
    rule_text: str
    target_file: str
    target_sha256: str
    category: str
    rationale: str
    evidence: list[str]


@dataclass
class _Run:
    """What one team's drafting run holds: the store handles, the window and the week's draft times."""

    namespace: str
    team: str
    now: datetime
    window_days: int
    min_occurrences: int
    signals: Any
    lessons: Any
    proposals: Any
    policy_target: Callable[[str, str, str], dict | None] | None
    state: dict
    drafts: list[str]


def draft_for_team(
    namespace: str,
    team: str,
    *,
    now: datetime,
    policy_target: Callable[[str, str, str], dict | None] | None = None,
    store: Any = None,
) -> list[str]:
    """Draft a proposal for the team's lessons at threshold; return the stored proposal ids.

    Nothing happens unless the team's ``rule_proposals_enabled`` is ``True`` and
    the store offers the lesson, signal and proposal capabilities. ``policy_target``
    returns the current policy files of a team or repo scope, or ``None``. The
    store is the server's unless ``store`` is given. A lesson that fails is logged
    by exception type and the next lesson is tried; a failure reading the team's
    lessons or signals is not caught here.
    """
    if (
        effective_setting(SETTING_KEY, namespace=namespace, team=team, repo="")["value"]
        is not True
    ):
        return []
    target = _server_store() if store is None else store
    signals = signal_records(target)
    lessons = lesson_records(target)
    proposals = proposal_records(target)
    if signals is None or lessons is None or proposals is None:
        return []
    min_occurrences, window_days = threshold(namespace, team)
    state = lessons.get_rule_learning_state(namespace, team)
    run = _Run(
        namespace=namespace,
        team=team,
        now=now,
        window_days=window_days,
        min_occurrences=min_occurrences,
        signals=signals,
        lessons=lessons,
        proposals=proposals,
        policy_target=policy_target,
        state=state,
        drafts=[stamp for stamp in state["draft_ts"] if _within_week(stamp, now)],
    )
    candidates = _candidates(run)
    stored: list[str] = []
    for lesson in _rotated(candidates, now):
        if _calls_left(run) <= 0:
            break
        try:
            proposal_id = _draft_lesson(run, lesson["lesson_id"])
        except Exception as exc:  # noqa: BLE001 - one lesson's failure never stops the run; logged by type
            logger.warning(
                "rule proposal draft failed for a lesson",
                extra={
                    "namespace": namespace,
                    "team": team,
                    "lesson_id": lesson["lesson_id"],
                    "reason": "lesson_error",
                    "error_type": type(exc).__name__,
                },
            )
            continue
        if proposal_id is not None:
            stored.append(proposal_id)
    logger.info(
        "rule proposal draft run finished",
        extra={
            "namespace": namespace,
            "team": team,
            "candidates": len(candidates),
            "proposals": len(stored),
        },
    )
    return stored


def _server_store() -> Any:
    # Imported here: pipeline.server imports this package's callers at load time.
    from pipeline import server

    return server._store


def _within_week(stamp: str, now: datetime) -> bool:
    return datetime.fromisoformat(stamp) > now - DRAFT_WINDOW


def _calls_left(run: _Run) -> int:
    return DRAFT_CALLS_PER_WEEK - len(run.drafts)


def _window_signals(run: _Run) -> list[dict]:
    return run.signals.list_correction_signals(
        run.namespace,
        team=run.team,
        since=run.now - timedelta(days=run.window_days),
        limit=MAX_SIGNAL_LIMIT,
    )


def _candidates(run: _Run) -> list[dict]:
    """The team's open lessons at threshold, oldest first by creation."""
    rows = run.lessons.list_lessons(
        run.namespace, team=run.team, statuses=("open",), limit=DEFAULT_LESSON_LIMIT
    )
    signal_rows = _window_signals(run)
    at = [
        row
        for row in rows
        if at_threshold(
            lesson_counts(
                signal_rows, row["lesson_id"], now=run.now, window_days=run.window_days
            ),
            run.min_occurrences,
        )
    ]
    return sorted(at, key=lambda row: datetime.fromisoformat(row["created_ts"]))


def _rotated(candidates: list[dict], now: datetime) -> list[dict]:
    """Every candidate once, starting from a position chosen by the clock.

    The start moves by ``_ROTATION_STEP`` for each week of the epoch, so the
    lessons first in line change from week to week. No state is stored.
    """
    if not candidates:
        return []
    start = (int(now.timestamp() // _WEEK_SECONDS) * _ROTATION_STEP) % len(candidates)
    return [
        candidates[(start + offset) % len(candidates)]
        for offset in range(len(candidates))
    ]


def _draft_lesson(run: _Run, lesson_id: str) -> str | None:
    """Draft one lesson if it is still open and at threshold; return the stored proposal id or ``None``."""
    lesson = run.lessons.get_lesson(run.namespace, lesson_id)
    if lesson is None or lesson["status"] != "open":
        return None
    signal_rows = _window_signals(run)
    counts = lesson_counts(
        signal_rows, lesson_id, now=run.now, window_days=run.window_days
    )
    if not at_threshold(counts, run.min_occurrences):
        return None
    evidence_rows = _newest_counted(signal_rows, lesson_id, run)[:MAX_EVIDENCE]
    scope, files = _policy(run, lesson["repo"])
    prompt = _draft_prompt(lesson, scope, files, evidence_rows)
    _record_draft_call(run)
    newest = evidence_rows[0]
    try:
        answer, model = rule_proposal_model.call_rule_proposer(
            system=DRAFT_SYSTEM,
            prompt=prompt,
            plan_name=newest["plan"],
            story_key=newest["story_key"],
        )
    except Exception as exc:  # noqa: BLE001 - fail closed on any model failure; logged by type only
        logger.warning(
            "rule proposal model call failed",
            extra={
                "namespace": run.namespace,
                "team": run.team,
                "lesson_id": lesson_id,
                "reason": "model_error",
                "error_type": type(exc).__name__,
            },
        )
        return None
    try:
        parsed = _read_answer(
            answer,
            sent_ids={row["signal_id"] for row in evidence_rows},
            files={item["name"]: item["sha256"] for item in files},
        )
    except _Discarded as exc:
        logger.warning(
            "rule proposal answer discarded",
            extra={
                "namespace": run.namespace,
                "team": run.team,
                "lesson_id": lesson_id,
                "reason": exc.reason,
            },
        )
        return None
    if isinstance(parsed, _NoRule):
        logger.info(
            "rule proposal declined by the model",
            extra={
                "namespace": run.namespace,
                "team": run.team,
                "lesson_id": lesson_id,
            },
        )
        return None
    return _store_draft(run, lesson, parsed, counts.policy_misses, model, scope)


def _newest_counted(signal_rows: list[dict], lesson_id: str, run: _Run) -> list[dict]:
    """The lesson's counted signals inside the window, newest first."""
    cutoff = run.now - timedelta(days=run.window_days)
    counted = [
        row
        for row in signal_rows
        if row["lesson_id"] == lesson_id
        and row["assignment"] == "lesson"
        and datetime.fromisoformat(row["ts"]) >= cutoff
    ]
    return sorted(
        counted, key=lambda row: datetime.fromisoformat(row["ts"]), reverse=True
    )


def _policy(run: _Run, repo: str) -> tuple[str, list[dict]]:
    """Return the scope and the policy files the prompt shows for a lesson.

    A missing or failing ``policy_target`` gives scope ``repo`` for a narrowed
    lesson and ``team`` otherwise, with no files. The sink's ``remaining_chars``
    is the room left for new rule text, not a limit on what the model reads:
    the prompt shows the existing rules up to ``POLICY_CHAR_LIMIT`` alone.
    """
    fallback_scope = "repo" if repo else "team"
    if run.policy_target is None:
        return fallback_scope, []
    try:
        current = run.policy_target(run.namespace, run.team, repo)
    except Exception as exc:  # noqa: BLE001 - a sink read never stops a draft; logged by type
        logger.warning(
            "rule proposal policy read failed",
            extra={
                "namespace": run.namespace,
                "team": run.team,
                "error_type": type(exc).__name__,
            },
        )
        return fallback_scope, []
    if current is None:
        return fallback_scope, []
    return current["scope"], current["files"]


def _draft_prompt(
    lesson: dict, scope: str, files: list[dict], evidence_rows: list[dict]
) -> str:
    """The prompt: the lesson, the scope, the policy files and the evidence, all as reference data."""
    lines = [
        DATA_PREAMBLE,
        "LESSON (one JSON object):",
        json.dumps({"statement": lesson["statement"], "category": lesson["category"]}),
        f"SCOPE: {scope}",
        "CATEGORIES: " + json.dumps(list(LESSON_CATEGORIES)),
        "POLICY FILES (one JSON object per file):",
        *_policy_lines(files),
        "EVIDENCE (one JSON object per line):",
        *(
            json.dumps(
                {
                    "signal_id": row["signal_id"],
                    "source": row["source"],
                    "excerpt": row["excerpt"][:EXCERPT_MAX],
                }
            )
            for row in evidence_rows
        ),
    ]
    return "\n".join(lines)


def _policy_lines(files: list[dict]) -> list[str]:
    """One JSON line per policy file; the text of all files together is cut at ``POLICY_CHAR_LIMIT``."""
    lines: list[str] = []
    budget = POLICY_CHAR_LIMIT
    for item in files:
        if budget <= 0:
            break
        text = item["text"][:budget]
        budget -= len(text)
        lines.append(json.dumps({"name": item["name"], "text": text}))
    return lines


def _record_draft_call(run: _Run) -> None:
    """Record this call's time in the team's learning state before the model is called."""
    stamps = [*run.drafts, run.now.isoformat()]
    run.lessons.put_rule_learning_state(
        run.namespace, run.team, {**run.state, "draft_ts": stamps}
    )
    run.drafts = stamps


def _read_answer(
    answer: str, *, sent_ids: set[str], files: dict[str, str]
) -> _NoRule | _Draft:
    """Return the answer as a no-rule or a draft, or raise :class:`_Discarded` for anything else."""
    parsed = _parse_object(answer)
    if parsed is None:
        raise _Discarded("invalid_answer")
    if set(parsed) == {"no_rule"}:
        if not isinstance(parsed["no_rule"], str):
            raise _Discarded("invalid_answer")
        return _NoRule()
    if set(parsed) != DRAFT_KEYS:
        raise _Discarded("invalid_answer")
    rule_text, target_file = parsed["rule_text"], parsed["target_file"]
    if not isinstance(rule_text, str) or not isinstance(target_file, str):
        raise _Discarded("invalid_answer")
    if target_file in files:
        target_sha256 = files[target_file]
    elif _NEW_FILE_RE.fullmatch(target_file) is not None:
        target_sha256 = ""
    else:
        raise _Discarded("bad_target_file")
    category, rationale = parsed["category"], parsed["rationale"]
    if category not in LESSON_CATEGORIES:
        raise _Discarded("bad_category")
    if not isinstance(rationale, str) or len(rationale) > RATIONALE_MAX:
        raise _Discarded("bad_rationale")
    evidence = parsed["evidence"]
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= MAX_EVIDENCE:
        raise _Discarded("bad_evidence")
    if not all(isinstance(signal_id, str) for signal_id in evidence):
        raise _Discarded("bad_evidence")
    if not set(evidence) <= sent_ids:
        raise _Discarded("evidence_not_sent")
    return _Draft(rule_text, target_file, target_sha256, category, rationale, evidence)


def _store_draft(
    run: _Run,
    lesson: dict,
    parsed: _Draft,
    policy_misses: int,
    model: str,
    scope: str,
) -> str:
    """Guard the drafted text, store the proposal, then move the lesson to ``proposed``."""
    reasons = rule_guard.check(parsed.rule_text)
    refused = bool(reasons)
    record = {
        "proposal_id": uuid.uuid4().hex,
        "ts": run.now.isoformat(),
        "team": run.team,
        "repo": lesson["repo"],
        "lesson_id": lesson["lesson_id"],
        "status": "refused_guard" if refused else "pending",
        "scope": scope,
        "target_file": parsed.target_file,
        "target_sha256": parsed.target_sha256,
        "category": parsed.category,
        "rule_text": None if refused else parsed.rule_text,
        "rationale": None if refused else parsed.rationale,
        "evidence": parsed.evidence,
        "reason_tokens": reasons,
        "model": model,
        "prompt_sha256": prompt_sha256(DRAFT_SYSTEM),
        "policy_misses": policy_misses,
        "delivered": False,
    }
    run.proposals.append_rule_proposal(run.namespace, record)
    _mark_proposed(run, lesson["lesson_id"])
    _audit(run, record, AUDIT_REFUSED if refused else AUDIT_DRAFTED)
    return record["proposal_id"]


def _mark_proposed(run: _Run, lesson_id: str) -> None:
    """Move the lesson from ``open`` to ``proposed``; a lesson that moved meanwhile keeps its own status."""
    try:
        run.lessons.update_lesson(
            run.namespace, lesson_id, expected_status="open", status="proposed"
        )
    except (KeyError, LessonStatusConflictError):
        logger.info(
            "rule proposal stored; lesson status moved meanwhile",
            extra={
                "namespace": run.namespace,
                "team": run.team,
                "lesson_id": lesson_id,
            },
        )


def _audit(run: _Run, record: dict, action: str) -> None:
    with bind_namespace(run.namespace):
        audit.append_host_audit(
            action=action,
            outcome="succeeded",
            target={"namespace": run.namespace, "team": run.team},
            detail={
                "lesson_id": record["lesson_id"],
                "proposal_id": record["proposal_id"],
                "model": record["model"],
                "prompt_sha256": record["prompt_sha256"],
                "evidence_count": len(record["evidence"]),
                "reason_tokens": record["reason_tokens"],
            },
        )
