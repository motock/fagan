"""Consecutive stale-tick abandons per plan: announce a livelock, slow its wakes.

A tick that loses its save to a newer manifest is abandoned and asks for a
wake. That is right once; when the tick's own save is what keeps going stale,
the wake retries the same failure every few seconds. This module counts the
abandons in a row for each plan (per namespace), reports the streak once when
it reaches ``PIPELINE_STALE_TICK_NOTIFY_AFTER``, and from that point requests
at most one wake per ``PIPELINE_STALE_TICK_BACKOFF_SECONDS``. A completed tick
ends the streak. Nothing here changes a story's status or skips a tick.

The state is in process memory, so a restart starts every streak again at zero.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from . import config
from .actor import current_namespace


@dataclass(frozen=True)
class AbandonDecision:
    count: int
    notify: bool
    wake: bool
    message: str


@dataclass
class _Streak:
    count: int = 0
    last_wake: float | None = None


_STREAKS: dict[tuple[str, str], _Streak] = {}
_LOCK = threading.Lock()


def record_abandon(plan_name: str, loaded_revision: int | None, stored_revision: int | None) -> AbandonDecision:
    """Count one more abandoned tick for *plan_name* and decide what to send.

    ``notify`` is true exactly once per streak, on the abandon that reaches the
    threshold. ``wake`` is false only from the threshold on, and only while a
    wake was requested less than one backoff period ago.
    """
    key = (current_namespace(), plan_name)
    now = time.monotonic()
    with _LOCK:
        streak = _STREAKS.setdefault(key, _Streak())
        streak.count += 1
        threshold = config.STALE_TICK_NOTIFY_AFTER
        throttled = (
            streak.count >= threshold
            and streak.last_wake is not None
            and now - streak.last_wake < config.STALE_TICK_BACKOFF_SECONDS
        )
        wake = not throttled
        if wake:
            streak.last_wake = now
        count = streak.count
    return AbandonDecision(
        count=count,
        notify=count == threshold,
        wake=wake,
        message=_livelock_message(plan_name, count, loaded_revision, stored_revision),
    )


def reset(plan_name: str) -> None:
    """End the streak for *plan_name*: a tick completed without a stale save."""
    with _LOCK:
        _STREAKS.pop((current_namespace(), plan_name), None)


def _livelock_message(plan_name: str, count: int, loaded_revision: int | None, stored_revision: int | None) -> str:
    return (
        f"plan {plan_name} abandoned {count} ticks in a row "
        f"(loaded revision {loaded_revision}, stored revision {stored_revision}); "
        "a save inside the tick is stale. Automatic retries are slowed until a tick completes."
    )
