"""Host-local watch list for detached job results.

A detached job (review, merge re-verify, detached grade) registers its result
path when it starts. Each scheduler tick then stats only those paths and wakes
the owning plan when a result file appears, instead of reading every manifest.
The detached grade runs ``python -c`` in the story worktree and cannot import
the pipeline, so the registration happens at start time in this process.

Entries live under ``<host root>/job_watch`` (mode 0o700), one JSON file per
result path. An entry is dropped once its result is published, when it is
malformed or oversized, or when it is older than :data:`_MAX_AGE`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.credentials import is_default_namespace
from pipeline import scan_cadence
from pipeline.actor import current_namespace
from pipeline.events import make_event
from pipeline.host_state import build_host_state
from pipeline.parsers import _validate_key

logger = logging.getLogger(__name__)

_DIR_NAME = "job_watch"
_MAX_ENTRY_BYTES = 4096
_MAX_AGE = timedelta(hours=24)


def _now() -> datetime:
    """Current time as an aware UTC datetime (patched in tests)."""
    return datetime.now(UTC)


def _validate(entry: dict) -> datetime:
    """Return the entry's registration time; raise ValueError if the entry is invalid."""
    for field in ("namespace", "plan", "story", "result_path", "registered_at"):
        if not isinstance(entry.get(field), str) or not entry[field]:
            raise ValueError(f"job watch entry field {field} must be a non-empty string")
    _validate_key(entry["plan"])
    _validate_key(entry["story"])
    if not os.path.isabs(entry["result_path"]):
        raise ValueError("job watch result path must be absolute")
    registered = datetime.fromisoformat(entry["registered_at"])
    if registered.tzinfo is None:
        raise ValueError("job watch registration time must be timezone-aware")
    return registered


def register(plan_name: str, story_key: str, result_path: str) -> None:
    """Record that a detached job will write *result_path*. Never raises."""
    if not scan_cadence.signals_at_source_enabled():
        return
    try:
        entry = {
            "namespace": current_namespace(),
            "plan": plan_name,
            "story": story_key,
            "result_path": result_path,
            "registered_at": _now().isoformat(),
        }
        _validate(entry)
        directory = build_host_state().root() / _DIR_NAME
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
        target = directory / f"{hashlib.sha256(result_path.encode()).hexdigest()}.json"
        fd, tmp_name = tempfile.mkstemp(dir=directory, prefix=".", suffix=".tmp")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(entry, handle)
            tmp.chmod(0o600)
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001 - a failed registration must not fail the job start
        logger.warning("job watch registration skipped", extra={"error": type(exc).__name__})


def _handle(bus, path: Path, now: datetime) -> dict | None:
    """Publish the wake for one entry and drop it; return the event, or None."""
    try:
        if path.stat().st_size > _MAX_ENTRY_BYTES:
            raise ValueError("job watch entry exceeds the size limit")
        entry = json.loads(path.read_bytes())
        if not isinstance(entry, dict):
            raise TypeError("job watch entry is not an object")
        registered = _validate(entry)
    except (TypeError, ValueError) as exc:
        logger.warning("discarded malformed job watch entry", extra={"error": type(exc).__name__})
        path.unlink(missing_ok=True)
        return None
    if now - registered > _MAX_AGE:
        path.unlink(missing_ok=True)
        return None
    try:
        mode = os.stat(entry["result_path"]).st_mode
    except OSError:
        return None
    if not stat.S_ISREG(mode):
        return None
    namespace = entry["namespace"]
    event = make_event(
        "reconcile",
        entry["plan"],
        payload={"reason": "job_result", "stories": [entry["story"]]},
        namespace=None if is_default_namespace(namespace) else namespace,
    )
    bus.publish(event)
    path.unlink(missing_ok=True)
    return event


def poll(bus) -> list[dict]:
    """Wake the plan of every registered job whose result file has appeared.

    Returns the events published. One broken entry is logged and skipped; it
    never stops the others.
    """
    directory = build_host_state().root() / _DIR_NAME
    if not directory.is_dir():
        return []
    now = _now()
    events: list[dict] = []
    for path in sorted(directory.iterdir()):
        if path.name.startswith("."):
            continue
        try:
            event = _handle(bus, path, now)
        except Exception as exc:  # noqa: BLE001 - one broken entry must not stop the others
            logger.warning("job watch entry skipped", extra={"error": type(exc).__name__})
            continue
        if event is not None:
            events.append(event)
    return events
