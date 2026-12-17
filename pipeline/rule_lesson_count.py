"""Count a lesson's correction signals against the team thresholds (ADR 0018, decisions 3, 4, 5, 10, 15).

Pure functions over the correction signals and lessons that the record kinds
hold. Nothing here calls a model. The threshold is the team's two settings,
clamped to the ADR floors; a lesson is at threshold only when enough distinct
stories and originators back it; :func:`run_lifecycle` applies the retention
and status periods a caller runs on each tick.

Logs carry identifiers, counts, setting names and exception types only.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pipeline.rule_learning_records import (
    SIGNAL_RETENTION_DAYS,
    CorrectionSignalRecords,
    signal_records,
)
from pipeline.rule_lesson_records import (
    DEFAULT_LESSON_LIMIT,
    LessonRecords,
    LessonStatusConflictError,
    lesson_records,
)
from pipeline.settings_store import effective_setting
from pipeline.store_prune import is_older_than

logger = logging.getLogger(__name__)

MIN_OCCURRENCES_SETTING = "rule_proposal_min_occurrences"
WINDOW_DAYS_SETTING = "rule_proposal_window_days"
DEFAULT_MIN_OCCURRENCES = 3
DEFAULT_WINDOW_DAYS = 30
MIN_OCCURRENCES_FLOOR = 3
WINDOW_DAYS_CEILING = SIGNAL_RETENTION_DAYS
MIN_STORIES = 3
MIN_ORIGINATORS = 2
LIFECYCLE_COUNT_KEYS = (
    "signals_pruned",
    "lessons_closed",
    "lessons_unmuted",
    "lessons_deleted",
)


@dataclass(frozen=True)
class LessonCount:
    """What one lesson's counted signals show inside the window."""

    occurrences: int
    stories: int
    originators: int
    policy_misses: int
    repos: int


def _setting_int(key: str, default: int, namespace: str, team: str, repo: str) -> int:
    try:
        value = effective_setting(key, namespace=namespace, team=team, repo=repo)["value"]
    except Exception as exc:  # noqa: BLE001 - a settings read never raises into a gate; logged by type
        logger.warning(
            "rule proposal setting read failed; using default",
            extra={"setting": key, "error_type": type(exc).__name__},
        )
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def threshold(namespace: str, team: str, repo_hint: str | None = None) -> tuple[int, int]:
    """Return ``(min_occurrences, window_days)`` for the team, clamped to the ADR bounds.

    A read error or a non-integer value gives the defaults. The floor of 3
    occurrences and the 90-day ceiling hold whatever the stored value is.
    """
    repo = repo_hint or ""
    min_occurrences = _setting_int(
        MIN_OCCURRENCES_SETTING, DEFAULT_MIN_OCCURRENCES, namespace, team, repo
    )
    window_days = _setting_int(WINDOW_DAYS_SETTING, DEFAULT_WINDOW_DAYS, namespace, team, repo)
    return (
        max(MIN_OCCURRENCES_FLOOR, min_occurrences),
        min(WINDOW_DAYS_CEILING, max(1, window_days)),
    )


def _in_window(ts: str, cutoff: datetime) -> bool:
    return datetime.fromisoformat(ts) >= cutoff


def lesson_counts(
    signals: list[dict], lesson_id: str, *, now: datetime, window_days: int
) -> LessonCount:
    """Count the signals assigned to ``lesson_id`` whose ``ts`` is inside the window.

    Several signals of one (plan, story_key) count once toward occurrences and
    stories. A ``policy_miss`` signal counts only toward ``policy_misses``.
    """
    cutoff = now - timedelta(days=window_days)
    assigned = [
        signal
        for signal in signals
        if signal["lesson_id"] == lesson_id and _in_window(signal["ts"], cutoff)
    ]
    lesson_signals = [signal for signal in assigned if signal["assignment"] == "lesson"]
    policy_signals = [signal for signal in assigned if signal["assignment"] == "policy_miss"]
    stories = {(signal["plan"], signal["story_key"]) for signal in lesson_signals}
    return LessonCount(
        occurrences=len(stories),
        stories=len(stories),
        originators=len({signal["originator"] for signal in lesson_signals}),
        policy_misses=len(policy_signals),
        repos=len({signal["repo"] for signal in lesson_signals}),
    )


def at_threshold(count: LessonCount, min_occurrences: int) -> bool:
    """Return whether a lesson's count reaches the team's threshold.

    The stories floor (3) and the originators floor (2) hold whatever the setting.
    """
    return (
        count.occurrences >= min_occurrences
        and count.stories >= MIN_STORIES
        and count.originators >= MIN_ORIGINATORS
    )


def narrowed_repo(signals: list[dict]) -> str:
    """Return the one repo every signal names, or ``""`` (team-wide) for any other mix."""
    repos = {signal["repo"] for signal in signals}
    if len(repos) == 1:
        (repo,) = repos
        return repo
    return ""


def _server_store() -> Any:
    # Imported here: pipeline.server imports this package's callers at load time.
    from pipeline import server

    return server._store


def _run_step(errors: set[str], step: Callable[..., int], *args: Any, **kwargs: Any) -> int:
    try:
        return int(step(*args, **kwargs))
    except Exception as exc:  # noqa: BLE001 - a lifecycle step never raises; its type is logged once
        errors.add(type(exc).__name__)
        return 0


def _close_stale(lessons: LessonRecords, namespace: str, team: str, *, now: datetime) -> int:
    cutoff = now - timedelta(days=SIGNAL_RETENTION_DAYS)
    closed = 0
    rows = lessons.list_lessons(
        namespace, team=team, statuses=("open", "proposed"), limit=DEFAULT_LESSON_LIMIT
    )
    for row in rows:
        if not is_older_than(row["last_signal_ts"], cutoff):
            continue
        try:
            lessons.update_lesson(
                namespace,
                row["lesson_id"],
                expected_status=row["status"],
                status="closed",
                closed_ts=now.isoformat(),
            )
        except LessonStatusConflictError:
            continue
        closed += 1
    return closed


def _unmute_expired(lessons: LessonRecords, namespace: str, team: str, *, now: datetime) -> int:
    unmuted = 0
    rows = lessons.list_lessons(
        namespace, team=team, statuses=("muted",), limit=DEFAULT_LESSON_LIMIT
    )
    for row in rows:
        if not is_older_than(row["muted_until"], now):
            continue
        try:
            lessons.update_lesson(
                namespace,
                row["lesson_id"],
                expected_status="muted",
                status="open",
                muted_until=None,
            )
        except LessonStatusConflictError:
            continue
        unmuted += 1
    return unmuted


def run_lifecycle(
    namespace: str, team: str, *, now: datetime, store: Any = None
) -> dict[str, int]:
    """Apply the signal and lesson periods once and return what each step changed.

    Pruning and deletion are namespace-wide, since their periods are the same
    for every team; closing and unmuting are scoped to ``team``. ``store`` is
    the record store to act on; when omitted, the server's store is used. ``never``
    and ``accepted`` lessons are never changed here. The step is skipped, with
    every count zero, when the store lacks either capability. Never raises: a
    failed step counts zero, and its exception types are logged once at WARNING.
    """
    counts = dict.fromkeys(LIFECYCLE_COUNT_KEYS, 0)
    try:
        target = _server_store() if store is None else store
    except Exception as exc:  # noqa: BLE001 - a missing server never raises into a tick; logged by type
        logger.warning(
            "rule lesson lifecycle skipped: store unavailable",
            extra={"error_type": type(exc).__name__},
        )
        return counts
    signals: CorrectionSignalRecords | None = signal_records(target)
    lessons: LessonRecords | None = lesson_records(target)
    if signals is None or lessons is None:
        return counts

    errors: set[str] = set()
    retention_cutoff = now - timedelta(days=SIGNAL_RETENTION_DAYS)
    counts["signals_pruned"] = _run_step(
        errors, signals.prune_correction_signals, namespace, retention_cutoff
    )
    counts["lessons_closed"] = _run_step(
        errors, _close_stale, lessons, namespace, team, now=now
    )
    counts["lessons_unmuted"] = _run_step(
        errors, _unmute_expired, lessons, namespace, team, now=now
    )
    counts["lessons_deleted"] = _run_step(
        errors, lessons.delete_lessons_closed_before, namespace, retention_cutoff
    )
    if errors:
        logger.warning(
            "rule lesson lifecycle step failed",
            extra={
                "namespace": namespace,
                "team": team,
                "error_types": sorted(errors),
            },
        )
    return counts
