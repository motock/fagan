"""Who may make the ``check_story_status`` tool act, and what the others get.

The check does more than read: it can stop a hung agent, and it grades and
saves the story as the scheduler's tick does. A caller who may see the plan but
may not both dispatch and interrupt on it gets the stored status and nothing
else happens. The question is asked with ``would_authorize``, which leaves no
denial record: the caller asked for a status and is given one, so nothing was
refused.
"""

from __future__ import annotations

import logging
from typing import Any

from . import bound_records, server_bindings
from .audit import record_audit
from .authorization import would_authorize

#: Both are needed to make the check act: the tick's own action, and the one
#: that guards stopping an agent.
ACTING_ACTIONS = ("plan:dispatch", "story:interrupt")

logger = logging.getLogger("pipeline")

_READ_ONLY_REASON = "read-only: this caller may not dispatch or interrupt on this plan"


def read_only_reply(plan_name: str, story_key: str) -> dict[str, Any] | None:
    """Return the stored-status reply for a caller who may not act, else ``None``.

    ``None`` also answers a plan that is not there, so the check itself reports
    it exactly as it does today.
    """
    manifest = bound_records.get_manifest(server_bindings.server()._store, plan_name)
    if manifest is None:
        return None
    if all(
        would_authorize(action, plan_name=plan_name, manifest=manifest)
        for action in ACTING_ACTIONS
    ):
        return None
    story = manifest["stories"].get(story_key)
    if not story or "pid" not in story:
        return {"ok": False, "error": "Story not dispatched"}
    return {"status": story["status"], "acted": False, "reason": _READ_ONLY_REASON}


def record_watchdog_stop(plan_name: str, story_key: str) -> None:
    """Record that the dispatch watchdog stopped a story's agent, and for whom.

    The stop is reached from the scheduler's tick and from a caller of the
    ``check_story_status`` tool; the audit record's actor is the principal
    that was acting either way. It is written once the stop is saved, so it
    states a fact and decides nothing: a failure to write it is logged and the
    stop stands.
    """
    try:
        record_audit(
            plan_name,
            action="story.watchdog_stop",
            outcome="stopped",
            target={"plan": plan_name, "story": story_key},
        )
    except Exception as exc:  # noqa: BLE001 - the agent is already stopped and the stop is saved
        logger.warning(
            "audit record of a watchdog stop failed (%s); the stop itself stands",
            type(exc).__name__,
            extra={"plan": plan_name, "story": story_key},
        )
