"""Announce usage-gate pause/resume transitions to the operator.

The spend gate in :mod:`pipeline.usage` already computes a ``paused`` flag on
every probe, but a transition used to be silent: on 2026-10-24 the Claude
session cap (100%) paused dispatch and interrupted running agents and nobody
was told. :func:`announce` closes that gap by emitting exactly one
notification per transition.

The last announced value is persisted in ``usage_announced.json`` next to
``USAGE_STATE_PATH`` so a poller restart does not re-announce a state the
operator already knows about. A missing or corrupt announced-file reads as
"not paused", so the first pause is always announced and a garbled file can
never suppress it.

The sidecar path is resolved lazily from :mod:`pipeline.usage`, so patching
``pipeline.usage.USAGE_STATE_PATH`` (as the suite's autouse
``_isolate_usage_state`` fixture does) isolates both files and no test ever
touches the developer's live ``~/.claude`` directory.
"""

import json
import logging
from datetime import UTC, datetime

from .config import SESSION_PAUSE_THRESHOLD, WEEK_PAUSE_THRESHOLD
from .parsers import _atomic_write_json

logger = logging.getLogger(__name__)

ANNOUNCED_FILENAME = "usage_announced.json"


def _announced_path(credential: str | None = None):
    """Path of the announced-state sidecar for `credential`, next to the usage state file.

    None is the default credential's sidecar. Resolved lazily from
    :mod:`pipeline.usage` (which imports this module, so a module-level import
    would be circular) rather than binding ``USAGE_STATE_PATH`` at import time:
    the suite's autouse ``_isolate_usage_state`` fixture patches
    ``pipeline.usage.USAGE_STATE_PATH``, and a module-level copy would keep
    pointing at the developer's real ``~/.claude`` directory, making
    announcements order- and machine-dependent.
    """
    from . import usage as _usage

    default = _usage.USAGE_STATE_PATH.parent / ANNOUNCED_FILENAME
    if credential is None:
        return default
    return _usage.keyed_sidecar_path(default, credential)


def _read_announced(credential: str | None = None) -> bool:
    """Return the last announced paused value; unreadable means "not paused".

    A missing file, invalid JSON, a non-object payload, or a non-boolean
    ``paused`` field all read as ``False`` so the first pause is announced
    rather than silently suppressed by a corrupt sidecar.
    """
    try:
        data = json.loads(_announced_path(credential).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    return data.get("paused") is True


def _pct(value) -> int:
    """Coerce a state percentage to int, treating missing/garbage as 0."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _reset_clause(state: dict, key: str) -> str:
    """Render " (resets <text>)" for a window, or "" when no reset text."""
    text = state.get(key)
    if not isinstance(text, str) or not text.strip():
        return ""
    return f" (resets {text.strip()})"


def _tripped_windows(state: dict) -> str | None:
    """Name the window(s) at or over their pause threshold, or None."""
    session_pct = _pct(state.get("session_pct"))
    week_pct = _pct(state.get("week_pct"))
    tripped = []
    if session_pct >= SESSION_PAUSE_THRESHOLD:
        tripped.append("session")
    if week_pct >= WEEK_PAUSE_THRESHOLD:
        tripped.append("week")
    if not tripped:
        # Paused without a window over threshold: hysteresis, or the
        # fail-closed blind branch. Name the gate rather than a window.
        return None
    if len(tripped) == 2:
        return "session and week windows"
    return f"{tripped[0]} window"


def _paused_message(state: dict, reason: str) -> str:
    tripped = _tripped_windows(state)
    headline = (
        f"Usage gate PAUSED ({tripped} over threshold)"
        if tripped
        else "Usage gate PAUSED (gate held paused by hysteresis)"
    )
    message = (
        f"{headline}: "
        f"session {_pct(state.get('session_pct'))}%"
        f"{_reset_clause(state, 'session_reset')}, "
        f"week {_pct(state.get('week_pct'))}%"
        f"{_reset_clause(state, 'week_reset')}. "
        "Dispatch is paused until usage falls below the resume thresholds."
    )
    if reason:
        message = f"{message} Reason: {reason}."
    return message


def _resumed_message(state: dict, reason: str) -> str:
    message = (
        f"Usage gate RESUMED: session {_pct(state.get('session_pct'))}%, "
        f"week {_pct(state.get('week_pct'))}%. Dispatch is running again."
    )
    if reason:
        message = f"{message} Reason: {reason}."
    return message


def announce(
    paused: bool, state: dict, *, reason: str = "", credential: str | None = None
) -> str | None:
    """Announce a usage-gate transition, returning the event name or None.

    Emits ``usage_paused`` when the gate transitions to paused and
    ``usage_resumed`` when it transitions back, and nothing when the value is
    unchanged from the last announcement. Never raises: a notification or
    persistence failure is logged at WARNING by exception type only, so the
    usage poller's tick is never taken down by this side channel. A malformed
    credential key is a caller bug and raises ValueError before anything runs.
    """
    sidecar = _announced_path(credential)
    try:
        paused = paused is True
        if _read_announced(credential) == paused:
            return None

        event = "usage_paused" if paused else "usage_resumed"
        message = (
            _paused_message(state, reason)
            if paused
            else _resumed_message(state, reason)
        )

        # Lazy import: server imports this module's siblings, and tests patch
        # pipeline.persistence._notify_user (the pattern used in pipeline/merge.py).
        from .persistence import _notify_user

        # Notify before persisting so a failed notification is retried on the
        # next poll instead of being recorded as already announced.
        # "usage_gate" is a pseudo plan name (no real plan is called that): it
        # only names the notification history the record store keeps for the
        # "usage_gate" pseudo plan (one entry per usage transition).
        _notify_user("usage_gate", message, event=event, severity="warning")
        _atomic_write_json(
            sidecar,
            {"paused": paused, "announced_at": datetime.now(UTC).isoformat()},
        )
        return event
    except Exception as exc:  # noqa: BLE001 - must never break the poller
        logger.warning(
            "usage transition announcement failed (%s)", type(exc).__name__
        )
        return None
