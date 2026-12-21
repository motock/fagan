"""Scan cadence for the scheduler tick: a light pass every tick, a full scan every 60 s.

With ``PIPELINE_SCAN_SIGNALS_AT_SOURCE=1`` the scheduler stops reading every
manifest on every tick. Each tick runs only the light pass (claiming operator
wake markers); the full scan runs on the first tick and whenever
:data:`FULL_SCAN_INTERVAL_SECONDS` has passed since the last full scan started.

The switch needs ``PIPELINE_EVENT_BUS=nats`` and ``PIPELINE_ADVANCE_MODE=queue``.
When it is set without them, one WARNING names the missing prerequisite and the
scan runs every tick as before.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Mapping
from typing import Any

from pipeline import advance_runtime, event_wiring

logger = logging.getLogger("pipeline.scan_cadence")

SIGNALS_AT_SOURCE_ENV = "PIPELINE_SCAN_SIGNALS_AT_SOURCE"
FULL_SCAN_INTERVAL_SECONDS = 60.0

_ENABLED_VALUE = "1"
_warned_missing_prerequisite = False


def _missing_prerequisite() -> str | None:
    """Return the first unmet prerequisite's name, or None when all are met."""
    try:
        bus_is_nats = event_wiring.selected_event_bus_name() == event_wiring.EVENT_BUS_NATS
    except ValueError:
        # An invalid selector is not nats; the bus module reports it on its own path.
        bus_is_nats = False
    if not bus_is_nats:
        return "event_bus"
    if not advance_runtime.queue_mode_enabled():
        return "advance_mode"
    return None


def signals_at_source_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether the scheduler should claim wakes every tick and scan in full every 60 s.

    Only the exact value ``1`` (surrounding whitespace ignored) turns the switch
    on, and only with both prerequisites met. A ``1`` with a missing prerequisite
    logs one WARNING per process naming the prerequisite; the value is never logged.
    """
    env = os.environ if environ is None else environ
    raw = env.get(SIGNALS_AT_SOURCE_ENV)
    if raw is None or raw.strip() != _ENABLED_VALUE:
        return False
    missing = _missing_prerequisite()
    if missing is None:
        return True
    global _warned_missing_prerequisite
    if not _warned_missing_prerequisite:
        _warned_missing_prerequisite = True
        logger.warning(
            f"{SIGNALS_AT_SOURCE_ENV}=1 is ignored: missing prerequisite {missing}; "
            "the full scan runs every tick",
            extra={"prerequisite": missing},
        )
    return False


def build_scan_fn(
    full_scan: Callable[[], Any],
    light_scan: Callable[[], Any],
    *,
    enabled: bool | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[], Any]:
    """Return the per-tick scan callable for the scheduler.

    When the switch is off, *full_scan* itself is returned. When it is on, the
    returned callable runs *full_scan* on the first call and whenever at least
    :data:`FULL_SCAN_INTERVAL_SECONDS` has passed since the last full scan started,
    and *light_scan* on every other call. A full-scan tick does not also run the
    light scan. A raising full scan propagates and still counts as the last start.
    """
    if enabled is None:
        enabled = signals_at_source_enabled()
    if not enabled:
        return full_scan

    last_full_start: float | None = None

    def scan() -> Any:
        nonlocal last_full_start
        now = clock()
        if last_full_start is not None and now - last_full_start < FULL_SCAN_INTERVAL_SECONDS:
            return light_scan()
        last_full_start = now
        result = full_scan()
        logger.info("full scan finished", extra={"elapsed_s": clock() - now})
        return result

    return scan
