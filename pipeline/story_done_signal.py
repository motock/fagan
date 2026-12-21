"""Publish ``story_done`` after a queue-mode advance and wake blocked_by dependents.

A story becomes ``done`` inside a scheduler advance, through several writers.
Rather than patch each writer, this module diffs the plan's manifest once the
advance has returned: the advance worker hook calls :func:`on_plan_advanced`,
which publishes one ``story_done`` per story that just moved to ``done``. The
bus then calls :func:`wake_blocked_by`, which enqueues a reconcile for every
plan whose ``blocked_by`` names a finished story.

Both are opt-in with ``PIPELINE_SCAN_SIGNALS_AT_SOURCE``; the wiring lives in
``pipeline.advance_runtime.build_runtime``.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from contextlib import AbstractContextManager, nullcontext

from . import actor, event_wiring, manifest_source, watchers
from .events import make_event

__all__ = ["on_plan_advanced", "wake_blocked_by"]

logger = logging.getLogger(__name__)

#: Last ``{story key: status}`` seen per ``(namespace, plan)``. Pool threads call
#: :func:`on_plan_advanced` concurrently, so every read and write holds the lock.
_LAST_STATUS: dict[tuple[str, str], dict[str, str]] = {}
_LAST_STATUS_LOCK = threading.Lock()


def _bound(namespace: str | None) -> AbstractContextManager[None]:
    """Bind *namespace* for the block, or leave the default namespace unbound."""
    if namespace is None:
        return nullcontext()
    return actor.bind_namespace(namespace)


def _publish_newly_done(bus, plan: str, namespace: str | None) -> list[dict]:
    """Publish one ``story_done`` per story of *plan* that just became ``done``."""
    manifest = manifest_source.read_plan_manifest(plan, fallback_on_error=True)
    if manifest is None:
        return []
    label = actor.current_namespace()
    status_key = (label, plan)
    current = watchers._status_map(manifest)
    with _LAST_STATUS_LOCK:
        previous = _LAST_STATUS.get(status_key)
        _LAST_STATUS[status_key] = current
    stories = watchers._stories(manifest)
    events = []
    for story_key in watchers.newly_done(previous, manifest):
        story = stories.get(story_key, {})
        attempts = story.get("dispatch_attempts", 0)
        digest = hashlib.sha256(
            f"story_done:{label}:{plan}:{story_key}:{attempts}".encode()
        ).hexdigest()
        event = make_event(
            "story_done",
            plan,
            story_key=story_key,
            payload={"source": "advance"},
            event_id=digest[:64],
            namespace=namespace,
        )
        bus.publish(event)
        events.append(event)
    return events


def on_plan_advanced(bus, plan: str, namespace: str | None = None) -> list[dict]:
    """Publish ``story_done`` for each story *plan* just finished; never raises.

    The first sight of a plan in this process only records its statuses, so a
    restart does not replay every finished story. Returns the events published.
    """
    try:
        with _bound(namespace):
            return _publish_newly_done(bus, plan, namespace)
    except Exception as exc:  # noqa: BLE001 - a hook failure must not stop the worker
        logger.warning(
            "story_done publish failed",
            extra={"plan": plan, "namespace": namespace, "error": type(exc).__name__},
        )
        return []


def wake_blocked_by(event: dict) -> None:
    """Enqueue a reconcile for every plan blocked on the story *event* names.

    Subscribed to ``story_done``. Each dependent plan gets one reconcile, however
    many of its stories name the blocker. Never raises.
    """
    plan = event.get("plan")
    story_key = event.get("story_key")
    namespace = event.get("namespace")
    if not isinstance(plan, str) or not plan or not isinstance(story_key, str) or not story_key:
        return
    try:
        from . import bound_records, server

        with _bound(namespace):
            manifests = bound_records.get_manifests(server._store)
            wakes = watchers._blocked_by_wakes(manifests, {plan: [story_key]})
            bus = event_wiring.get_bus()
            for dependent_plan in wakes:
                bus.publish(
                    make_event(
                        "reconcile",
                        dependent_plan,
                        payload={"reason": "blocked_by_done"},
                        namespace=namespace,
                    )
                )
                logger.info(
                    "woke plan: blocking story finished",
                    extra={"plan": dependent_plan, "story": story_key, "namespace": namespace},
                )
    except Exception as exc:  # noqa: BLE001 - a broken wake must not break the bus
        logger.warning(
            "blocked_by wake failed",
            extra={"plan": plan, "namespace": namespace, "error": type(exc).__name__},
        )
