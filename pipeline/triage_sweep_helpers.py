"""Pure helpers for the triage sweep, split out of ``pipeline.triage``.

Every name stays importable from ``pipeline.triage``.
"""

import logging
import os
from datetime import UTC, datetime

log = logging.getLogger(__name__)


_ABSENT = object()


def _value(record: dict, field: str) -> object:
    """A field's value, or ``_ABSENT`` - so a missing field and ``None`` differ."""
    return record.get(field, _ABSENT)


def _changed_fields(before: dict, after: dict) -> set[str]:
    """Fields the sweep added, changed or removed between two copies."""
    return {field for field in before.keys() | after.keys() if _value(before, field) != _value(after, field)}


def _apply_field(target: dict, field: str, initial: dict, current: dict) -> None:
    """Write the sweep's change to *field* only while the stored value is still its starting value."""
    if _value(target, field) != _value(initial, field):
        return
    if field in current:
        target[field] = current[field]
    else:
        target.pop(field, None)


def _moved_by_another_writer(stored: dict, initial: dict, current: dict) -> bool:
    """True when the sweep changed ``status`` and another writer moved it off both values."""
    if _value(initial, "status") == _value(current, "status"):
        return False
    stored_status = _value(stored, "status")
    return stored_status != _value(initial, "status") and stored_status != _value(current, "status")


def _merge_story(disk_story: dict, initial: dict, current: dict, plan_name: str, key: str) -> None:
    """Apply one story's sweep changes onto its stored copy, keeping operator writes."""
    if _moved_by_another_writer(disk_story, initial, current):
        log.warning(
            "triage sweep kept a story another writer moved",
            extra={
                "plan": plan_name,
                "story": key,
                "stored_status": disk_story.get("status"),
                "sweep_status": current.get("status"),
            },
        )
        return
    for field in _changed_fields(initial, current):
        _apply_field(disk_story, field, initial, current)


def _merge_sweep_changes(on_disk: dict, initial: dict, current: dict, plan_name: str = "") -> dict:
    """Apply only the sweep's own mutations (initial -> current) onto *on_disk*.

    The sweep holds its snapshot across minutes-long LLM rulings, so writing
    it wholesale would revert anything written to the file meanwhile. A field
    the sweep changed or removed is written only while the stored field still
    holds the sweep's starting value (absent equals absent). A story whose
    status another writer moved is kept whole. A story absent from disk
    (dropped by a concurrent re-ingest) is not resurrected.
    """
    for field in _changed_fields(initial, current) - {"stories"}:
        _apply_field(on_disk, field, initial, current)
    disk_stories = on_disk.setdefault("stories", {})
    initial_stories = initial.get("stories", {})
    for key, story in current.get("stories", {}).items():
        if key not in initial_stories:
            disk_stories[key] = story
        elif key in disk_stories:
            _merge_story(disk_stories[key], initial_stories[key], story, plan_name, key)
    return on_disk


def _merge_hold_is_stale(story: dict) -> bool:
    """True once a merge-gate hold is older than the triage grace window.

    Fail-secure: a missing, unparseable, or future ``merge_parked_at`` is
    never stale, so a legacy park keeps today's exclusion exactly.
    """
    ts = story.get("merge_parked_at")
    if not isinstance(ts, str):
        return False
    try:
        parked_at = datetime.fromisoformat(ts)
    except ValueError:
        return False
    try:
        grace = int(os.environ.get("PIPELINE_TRIAGE_MERGE_HOLD_GRACE_SECONDS", "86400"))
    except ValueError:
        grace = 86400
    if grace < 0:
        grace = 86400
    try:
        age = (datetime.now(UTC) - parked_at).total_seconds()
    except TypeError:
        return False
    return age > grace


def _exception_type_chain(exc: BaseException) -> str:
    """Return the class names along ``exc``'s cause/context chain, outermost
    first, joined by ``" <- "`` (at most 5 links). Names only - never the
    exception message, which can carry tokens, paths or payload data."""
    names: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(names) < 5:
        seen.add(id(current))
        names.append(type(current).__name__)
        current = current.__cause__ or current.__context__
    return " <- ".join(names)
