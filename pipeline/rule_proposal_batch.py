"""The daily rule-proposal batch (ADR 0018, decisions 7, 9 and 15).

For each namespace that holds plans, each team with signals or lessons runs the
lesson lifecycle, the assign batch and the draft, in that order. A sink loaded
from ``PIPELINE_RULE_PROPOSAL_PLUGIN`` may veto a team before any model call and
receives each finished proposal; without a sink proposals stay pending in core.
A broken sink runs nothing. Undelivered pending proposals older than 30 days
expire, and proposals older than 12 months are pruned.

:func:`run_rule_proposal_batch` is synchronous. :func:`start_rule_proposal_batch`
starts it in one daemon thread, so a hung model call never stops the scheduler
tick; it is paced to one start an hour.

Logs carry identifiers, counts, reason tokens and exception types only.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from pipeline.actor import (
    SYSTEM_SCHEDULER,
    bind_correlation_id,
    bind_namespace,
    bind_principal,
    new_correlation_id,
)
from pipeline.correction_signals import SETTING_KEY
from pipeline.persistence import _notify_user
from pipeline.rule_learning_records import (
    MAX_SIGNAL_LIMIT,
    SIGNAL_RETENTION_DAYS,
    signal_records,
)
from pipeline.rule_lesson_assign import run_assign
from pipeline.rule_lesson_count import run_lifecycle
from pipeline.rule_lesson_records import MAX_LESSON_LIMIT, lesson_records
from pipeline.rule_proposal_draft import draft_for_team
from pipeline.rule_proposal_records import (
    MAX_PROPOSAL_LIMIT,
    ProposalStatusConflictError,
    proposal_records,
)
from pipeline.rule_proposal_sink import (
    allows,
    is_broken,
    load_sink,
    validated_policy_target,
)
from pipeline.settings_store import effective_setting
from pipeline.store_namespaces import namespaces_with_plans
from pipeline.store_prune import is_older_than

logger = logging.getLogger(__name__)

PACING_SECONDS = 3600
WORKER_NAME = "rule-proposal-batch"
EXPIRE_AFTER = timedelta(days=30)
NOTICE_INTERVAL = timedelta(hours=24)
PRUNE_AFTER = timedelta(days=365)
_SECONDS_PER_HOUR = 3600
_DELIVERABLE_STATUSES = ("pending", "refused_guard")

_lock = threading.Lock()
_worker: threading.Thread | None = None
_worker_started = 0.0
_stale_logged = False
_last_started: float | None = None


def _monotonic() -> float:
    return time.monotonic()


def _server_store() -> Any:
    # Imported here: pipeline.server imports this package's callers at load time.
    from pipeline import server

    return server._store


def _bump(counts: dict[str, int], key: str, amount: int = 1) -> None:
    counts[key] = counts.get(key, 0) + amount


def _rotated(names: list[str], now: float) -> list[str]:
    """Return ``names`` sorted, starting at a position that moves each hour."""
    ordered = sorted(names)
    if not ordered:
        return ordered
    start = int(now // _SECONDS_PER_HOUR) % len(ordered)
    return ordered[start:] + ordered[:start]


def _teams(namespace: str, moment: datetime, store: Any) -> list[str]:
    """The distinct teams of the namespace's recent signals and of its lessons."""
    names: set[str] = set()
    signals = signal_records(store)
    if signals is not None:
        cutoff = moment - timedelta(days=SIGNAL_RETENTION_DAYS)
        rows = signals.list_correction_signals(namespace, since=cutoff, limit=MAX_SIGNAL_LIMIT)
        names.update(row["team"] for row in rows)
    lessons = lesson_records(store)
    if lessons is not None:
        names.update(row["team"] for row in lessons.list_lessons(namespace, limit=MAX_LESSON_LIMIT))
    return sorted(names)


def _policy_text(sink: Any, namespace: str, team: str) -> str:
    if sink is None:
        return ""
    target = validated_policy_target(sink, namespace, team, None)
    if target is None:
        return ""
    return "\n".join(entry["text"] for entry in target["files"])


def _policy_hook(sink: Any) -> Callable[[str, str, str], dict | None] | None:
    if sink is None:
        return None
    return lambda namespace, team, repo: validated_policy_target(sink, namespace, team, repo)


def _run_team(
    namespace: str, team: str, moment: datetime, store: Any, sink: Any, counts: dict[str, int]
) -> bool:
    """Run one team's steps; ``False`` when the team is off or vetoed and nothing ran."""
    setting = effective_setting(SETTING_KEY, namespace=namespace, team=team, repo="")["value"]
    if setting is not True:
        _bump(counts, "teams_off")
        return False
    if sink is not None and not allows(sink, namespace, team):
        _bump(counts, "teams_vetoed")
        return False
    run_lifecycle(namespace, team, now=moment, store=store)
    run_assign(
        namespace,
        team,
        now=moment,
        policy_text=_policy_text(sink, namespace, team),
        store=store,
    )
    stored = draft_for_team(
        namespace,
        team,
        now=moment,
        policy_target=_policy_hook(sink),
        store=store,
    )
    _bump(counts, "drafted", len(stored))
    _bump(counts, "teams_run")
    return True


def _deliver(namespace: str, sink: Any, proposals: Any, counts: dict[str, int]) -> None:
    """Hand each undelivered proposal to the sink; mark it only after the sink accepts it."""
    rows = proposals.list_rule_proposals(
        namespace, statuses=_DELIVERABLE_STATUSES, limit=MAX_PROPOSAL_LIMIT
    )
    for row in rows:
        if row["delivered"]:
            continue
        try:
            sink.deliver(namespace, row)
        except Exception as exc:  # noqa: BLE001 - a failed delivery stays pending for the next run; logged by type
            _bump(counts, "delivery_failed")
            logger.warning(
                "rule proposal delivery failed; retried next run",
                extra={
                    "namespace": namespace,
                    "proposal_id": row["proposal_id"],
                    "error_type": type(exc).__name__,
                },
            )
            continue
        proposals.mark_rule_proposal_delivered(namespace, row["proposal_id"])
        _bump(counts, "delivered")


def _notice_plan(
    store: Any, namespace: str, team: str, evidence: list[str], moment: datetime
) -> str | None:
    """The plan of the newest evidence signal still stored; ``None`` when none of them is."""
    signals = signal_records(store)
    if signals is None:
        return None
    wanted = set(evidence)
    rows = signals.list_correction_signals(
        namespace,
        team=team,
        since=moment - timedelta(days=SIGNAL_RETENTION_DAYS),
        limit=MAX_SIGNAL_LIMIT,
    )
    found = [row for row in rows if row["signal_id"] in wanted]
    if not found:
        return None
    return max(found, key=lambda row: datetime.fromisoformat(row["ts"]))["plan"]


def _notify_team(
    namespace: str, team: str, moment: datetime, store: Any, proposals: Any, counts: dict[str, int]
) -> None:
    """Send the team's ``rule_proposed`` notice when it is due: at most one a day, count only."""
    lessons = lesson_records(store)
    if lessons is None:
        return
    state = lessons.get_rule_learning_state(namespace, team)
    last = None if state["last_notify_ts"] is None else datetime.fromisoformat(state["last_notify_ts"])
    if last is not None and moment - last < NOTICE_INTERVAL:
        return
    waiting = [
        row
        for row in proposals.list_rule_proposals(
            namespace, team=team, statuses=("pending",), limit=MAX_PROPOSAL_LIMIT
        )
        if last is None or datetime.fromisoformat(row["ts"]) > last
    ]
    if not waiting:
        return
    plan = _notice_plan(store, namespace, team, waiting[0]["evidence"], moment)
    if plan is None:
        _bump(counts, "notice_skipped")
        return
    state["last_notify_ts"] = moment.isoformat()
    lessons.put_rule_learning_state(namespace, team, state)
    _notify_user(
        plan,
        f"{len(waiting)} proposed rule(s) are waiting for a team leader",
        event="rule_proposed",
        dedup_key=f"rule_proposed:{team}:{moment.date().isoformat()}",
    )
    _bump(counts, "notified")


def _expire(namespace: str, proposals: Any, moment: datetime, counts: dict[str, int]) -> None:
    cutoff = moment - EXPIRE_AFTER
    rows = proposals.list_rule_proposals(
        namespace, statuses=("pending",), limit=MAX_PROPOSAL_LIMIT
    )
    for row in rows:
        if row["delivered"] or not is_older_than(row["ts"], cutoff):
            continue
        try:
            proposals.expire_rule_proposal(namespace, row["proposal_id"])
        except ProposalStatusConflictError:
            continue
        _bump(counts, "expired")


def _run_namespace(
    namespace: str, moment: datetime, now: float, store: Any, sink: Any, counts: dict[str, int]
) -> None:
    with bind_namespace(namespace):
        ran: list[str] = []
        for team in _rotated(_teams(namespace, moment, store), now):
            try:
                if _run_team(namespace, team, moment, store, sink, counts):
                    ran.append(team)
            except Exception as exc:  # noqa: BLE001 - one team's failure never stops the others; logged by type
                _bump(counts, "teams_failed")
                logger.warning(
                    "rule proposal batch failed for a team",
                    extra={
                        "namespace": namespace,
                        "team": team,
                        "error_type": type(exc).__name__,
                    },
                )
        proposals = proposal_records(store)
        if proposals is None:
            return
        if sink is not None:
            _deliver(namespace, sink, proposals, counts)
        for team in ran:
            try:
                _notify_team(namespace, team, moment, store, proposals, counts)
            except Exception as exc:  # noqa: BLE001 - a failed notice never undoes the team's proposals; logged by type
                _bump(counts, "notice_failed")
                logger.warning(
                    "rule proposed notice failed for a team",
                    extra={
                        "namespace": namespace,
                        "team": team,
                        "error_type": type(exc).__name__,
                    },
                )
        _expire(namespace, proposals, moment, counts)
        _bump(
            counts,
            "pruned",
            proposals.prune_rule_proposals(namespace, moment - PRUNE_AFTER),
        )


def run_rule_proposal_batch(now: float, *, store: Any = None) -> dict[str, int]:
    """Run the batch once against ``store`` (the server's when omitted) and return its counts.

    A broken sink returns ``{"skipped_broken_sink": 1}`` before any store or model
    work. A namespace that fails is counted and the others still run.
    """
    sink = load_sink()
    if is_broken(sink):
        return {"skipped_broken_sink": 1}
    target = _server_store() if store is None else store
    moment = datetime.fromtimestamp(now, UTC)
    counts: dict[str, int] = {}
    for namespace in _rotated(namespaces_with_plans(target), now):
        try:
            _run_namespace(namespace, moment, now, target, sink, counts)
        except Exception as exc:  # noqa: BLE001 - one namespace's failure never stops the others; logged by type
            _bump(counts, "namespaces_failed")
            logger.warning(
                "rule proposal batch failed for a namespace",
                extra={"namespace": namespace, "error_type": type(exc).__name__},
            )
    logger.info("rule proposal batch finished", extra=dict(counts))
    return counts


def _work(now: float, store: Any) -> None:
    # Context variables do not cross into this thread; bind the scheduler here so the
    # audit events the batch writes name the scheduler, as the tick's own work does.
    try:
        with bind_principal(SYSTEM_SCHEDULER), bind_correlation_id(new_correlation_id()):
            run_rule_proposal_batch(now, store=store)
    except Exception as exc:  # noqa: BLE001 - the worker never raises; logged by type
        logger.warning(
            "rule proposal batch worker failed",
            extra={"error_type": type(exc).__name__},
        )


def _warn_if_stale() -> None:
    """Log once per worker that has run past the pacing hour; its age only."""
    global _stale_logged
    age = _monotonic() - _worker_started
    if _stale_logged or age < PACING_SECONDS:
        return
    _stale_logged = True
    logger.warning(
        "rule proposal batch worker still running",
        extra={"age_seconds": int(age)},
    )


def start_rule_proposal_batch(now: float, *, store: Any = None) -> bool:
    """Start the batch in one daemon thread and return at once; ``True`` when it started.

    Nothing starts while a previous worker is alive, or within an hour of the
    last start in this process. The caller never joins the worker.
    """
    global _worker, _worker_started, _last_started, _stale_logged
    with _lock:
        if _worker is not None and _worker.is_alive():
            _warn_if_stale()
            return False
        started = _monotonic()
        if _last_started is not None and started - _last_started < PACING_SECONDS:
            return False
        worker = threading.Thread(
            target=_work, args=(now, store), name=WORKER_NAME, daemon=True
        )
        _worker = worker
        _worker_started = started
        _last_started = started
        _stale_logged = False
        worker.start()
    return True
