"""
Watcher utilities for the event‑driven pipeline.

This module implements ``scan_done_markers`` which scans a manifest for
``.agent_done`` marker files written by dispatched agents and publishes an
``agent_done`` event on the supplied EventBus.  The function is intentionally
lightweight: it never runs tests, grades stories, mutates the manifest or
touches any external processes. The only network-touching work in this module
is the rollup refresh in ``scan_all_plans`` (one ``gh`` query per repository
per ``PIPELINE_CI_ROLLUP_INTERVAL_SECONDS``), which is wrapped so it can never
break the sweep.
"""

import json
import logging
import math
import os
import stat
import time
from datetime import UTC, datetime

from app.credentials import is_default_namespace
from app.plugin_loader import PluginError

from . import (
    audit_anchor,
    checkpoint_drop,
    ci_rollup,
    forge_github,
    job_watch,
    manifest_source,
    security_audit,
    usage_drop,
    wake,
    worktree_files,
)
from . import forge as forge_registry
from .actor import current_namespace
from .ci import CANCELLED, FAIL, PASS, PENDING, _aggregate_ci_states
from .events import make_event
from .forge import CIStatusUnreadable
from .live_ref import LiveRef
from .persistence import _notify_user
from .telemetry import CAPACITY_IN_USE_STATUS, update_manifest_snapshot

logger = logging.getLogger(__name__)


def _event_namespace() -> str | None:
    """Return the namespace to stamp on a scan event, or None for the default.

    The default namespace leaves the event shape unchanged, so a deployment with
    only the default namespace publishes exactly the events it always did.
    """
    namespace = current_namespace()
    return None if is_default_namespace(namespace) else namespace


def scan_done_markers(manifest: dict, plan: str, bus) -> list[dict]:
    """Scan ``manifest`` for agent completion markers.

    Parameters
    ----------
    manifest:
        The pipeline manifest dictionary.  It must contain a top‑level
        ``stories`` mapping of story keys to story dictionaries.
    plan:
        Identifier of the current plan; passed straight through to
        :func:`pipeline.events.make_event`.
    bus:
        An object with a ``publish(event: dict)`` method.  The tests use a
        lightweight fake bus that records published events.

    Returns
    -------
    list[dict]
        A list of the event dictionaries that were published during this scan.

    Notes
    -----
    * Only stories with ``status == 'in_progress'`` are considered.
    * Stories without a ``worktree`` key are ignored.
    * If the worktree directory does not exist on disk, the story is silently
      skipped.
    * A marker file named ``.agent_done`` in the worktree triggers an event.
      The file contents must be valid JSON; otherwise a warning is logged and
      the marker is left untouched for debugging.
    * The marker file is renamed to ``.agent_done.consumed`` with
      :func:`os.replace` BEFORE the event is published.  The rename is the
      claim: two concurrent scan passes can be in flight at once (the
      scheduler watchdog abandons a slow worker thread without killing it),
      and only the pass that wins the rename ever publishes the marker, so a
      story can never be double‑dispatched.
    * ``FileNotFoundError`` from the rename means another pass already claimed
      the marker; that pass logs at DEBUG and publishes nothing.  Any other
      ``OSError`` is logged as an ERROR and the marker is left on disk
      unrenamed, so a later scan can claim and publish it once the problem is
      fixed.
    * If ``bus.publish`` raises after a successful claim, the marker is
      already consumed and that completion is NOT re‑published.  This is
      deliberate: ``advance_all_plans``' reconcile sweep independently reaps
      ``in_progress`` stories whose pid is dead, so a dropped marker costs one
      reconcile cycle, whereas a double‑publish costs a plan‑lock pile‑up.
    """

    events: list[dict] = []

    stories = manifest.get("stories", {}) or {}
    for story_key, story in stories.items():
        # Skip non‑in_progress stories.
        if story.get("status") != "in_progress":
            continue

        worktree = story.get("worktree")
        if not worktree:
            continue

        # Ensure the directory exists; skip silently otherwise.
        if not os.path.isdir(worktree):
            continue

        marker_path = os.path.join(worktree, ".agent_done")
        if not os.path.lexists(marker_path):
            continue

        try:
            with worktree_files.open_read(worktree, ".agent_done") as fh:
                payload = json.loads(fh.read().decode("utf-8"))
            # Validate payload is a dict
            if not isinstance(payload, dict):
                logger.warning(
                    "Non-dict .agent_done marker in %s – skipping; file left for debugging",
                    marker_path,
                )
                continue
        except worktree_files.WorktreeFileRefused:
            continue  # already logged by the primitive; marker left untouched
        except json.JSONDecodeError:
            logger.warning(
                "Malformed .agent_done marker in %s – skipping; file left for debugging",
                marker_path,
            )
            continue
        except Exception:
            logger.exception("Unexpected error reading %s", marker_path)
            continue

        # Claim the marker BEFORE publishing.  The bus is in-process and
        # synchronous and publish can run for minutes while holding the plan
        # lock, so renaming first is the only way to guarantee that exactly
        # one concurrent scan pass publishes a given marker.
        try:
            os.replace(marker_path, os.path.join(worktree, ".agent_done.consumed"))
        except FileNotFoundError:
            # Another scan pass already claimed this marker.  Expected and
            # benign when two passes race; log quietly and publish nothing.
            logger.debug(
                "Marker %s already claimed by another scan pass", marker_path
            )
            continue
        except OSError:
            # The marker could not be claimed; leave it on disk unrenamed so
            # a later scan can retry.  Never publish a marker we could not
            # claim.
            logger.exception("Failed to rename %s", marker_path)
            continue

        event = make_event(
            "agent_done",
            plan,
            story_key=story_key,
            payload=payload,
            namespace=_event_namespace(),
        )
        bus.publish(event)
        events.append(event)

    return events

_SECURITY_DUE_COOLDOWN_SECONDS = 24 * 3600
_SECURITY_DUE_LAST_EMIT: dict[str, float] = {}
_store = LiveRef("_store")


def _scan_security_audits(repo_plans: dict[str, str]) -> None:
    every_commits, every_days = security_audit.audit_thresholds(os.environ)
    if every_commits == 0 and every_days == 0:
        return
    for repo_root, plan_name in repo_plans.items():
        state = security_audit.read_audit_state(_store.records(), repo_root)
        commits = (
            security_audit.commits_since(repo_root, state["last_audited_sha"])
            if state
            else None
        )
        reason = security_audit.audit_due_reason(
            state, commits, datetime.now(UTC), every_commits, every_days
        )
        if reason is None:
            continue
        last_sha = state["last_audited_sha"] if state else None
        dedup_key = f"security_audit_due:{repo_root}:{last_sha or 'none'}"
        last_emit = _SECURITY_DUE_LAST_EMIT.get(dedup_key)
        now_mono = time.monotonic()
        if last_emit is not None and now_mono - last_emit < _SECURITY_DUE_COOLDOWN_SECONDS:
            continue
        _notify_user(
            plan_name,
            f"security audit due for {repo_root}: {reason}. Review it, then call record_security_audit to reset.",
            event="security_audit_due",
            dedup_key=dedup_key,
        )
        _SECURITY_DUE_LAST_EMIT[dedup_key] = now_mono


def _manifest_status_counts(manifest: dict) -> dict[str, int]:
    """Count one loaded manifest's stories by status (pure).

    Used by the scan tick to publish the gauge snapshot: the counts come from
    the manifest the scan already parsed, so collection never touches disk.
    """
    counts: dict[str, int] = {}
    stories = manifest.get("stories") or {}
    if not isinstance(stories, dict):
        return counts
    for story in stories.values():
        if not isinstance(story, dict):
            continue
        status = story.get("status")
        if isinstance(status, str):
            counts[status] = counts.get(status, 0) + 1
    return counts


#: Story-field paths that point at a detached job's result file, in lookup
#: order. Each entry is the path of keys inside one story dict, so
#: ``("merge_reverify", "result_path")`` means ``story["merge_reverify"]
#: ["result_path"]``. Cumulative: a new detached job appends its own path here.
#: The scan wakes a story as soon as *any* of these files exists.
JOB_RESULT_FIELDS: tuple[tuple[str, ...], ...] = (
    ("grading_result_path",),
    ("merge_reverify", "result_path"),
    ("review_job", "result_path"),
)

#: Result stamps already announced to the bus this process:
#: ``(plan, story key, result path, st_mtime_ns)``. A rewritten result file has
#: a new ``st_mtime_ns`` and therefore wakes the plan again; re-reading the
#: same file on the next scan (about once a second) does not. Entries for
#: stories a manifest no longer lists are dropped, so the set stays bounded by
#: the number of live detached jobs.
_PUBLISHED_JOB_RESULTS: set[tuple[str, str, str, int]] = set()

#: Last observed ``{story key: status}`` map per ``(namespace, plan)``, from the
#: previous pass. The manifest cache in :mod:`pipeline.cross_plan` holds only the
#: latest parse, so a transition can only be seen by keeping it here. Plan names
#: are unique only inside a namespace, so the namespace is part of the key.
_PREVIOUS_STATUS: dict[tuple[str, str], dict[str, str]] = {}

#: Env var holding the per-repository rollup refresh interval, in seconds.
CI_ROLLUP_INTERVAL_ENV = "PIPELINE_CI_ROLLUP_INTERVAL_SECONDS"
#: Interval between two rollup refreshes of one repository when unset.
DEFAULT_CI_ROLLUP_INTERVAL_SECONDS = 30.0

#: Last rollup refresh per repository root, in process: the interval is a
#: budget over ``gh api graphql`` calls, so it must survive across scans.
_LAST_ROLLUP_REFRESH: dict[str, float] = {}

#: ``(plan, story key) -> (sha, aggregate state)`` from the previous refresh.
#: Only a transition *out of* pending (or a first sighting, whose previous
#: state is absent) wakes the plan: the scan runs about once a second and must
#: not re-wake a story whose CI has long finished.
_PREVIOUS_CI_STATE: dict[tuple[str, str], tuple[str, str]] = {}

#: Aggregate states that mean "CI is no longer running". ``UNREADABLE`` - the
#: rollup of an empty snapshot, i.e. checks that have not registered yet - is
#: deliberately excluded: it is pending in every way that matters, and a wake
#: on it would be a wake per scan forever.
_TERMINAL_CI_STATES = frozenset({PASS, FAIL, CANCELLED})


def _ci_rollup_now() -> float:
    """Clock seam for the rollup interval, read per scan."""
    return time.time()


def _ci_rollup_interval_seconds() -> float:
    """The configured per-repository refresh interval, in seconds.

    A malformed, non-finite or negative value logs a WARNING and falls back to
    :data:`DEFAULT_CI_ROLLUP_INTERVAL_SECONDS`; ``0`` refreshes on every scan.
    """
    raw = os.environ.get(CI_ROLLUP_INTERVAL_ENV)
    if raw is None:
        return DEFAULT_CI_ROLLUP_INTERVAL_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = None
    if value is None or not math.isfinite(value) or value < 0:
        logger.warning(
            "invalid CI rollup interval setting; using the default",
            extra={
                "setting": CI_ROLLUP_INTERVAL_ENV,
                "default_seconds": DEFAULT_CI_ROLLUP_INTERVAL_SECONDS,
            },
        )
        return DEFAULT_CI_ROLLUP_INTERVAL_SECONDS
    return value


def _pending_ci_stories(manifests: dict[str, dict]) -> dict[str, list[tuple[str, str, str]]]:
    """``repo_root -> [(plan, story key, ci_pending_sha)]`` for pending CI.

    ``ci_pending_sha`` is what :mod:`pipeline.advance_merge` records while a
    pushed sha's checks are still running, so a ``pr_open`` story carrying it
    is exactly the work one rollup refresh can unblock.
    """
    pending: dict[str, list[tuple[str, str, str]]] = {}
    for plan_name, manifest in manifests.items():
        if not isinstance(manifest, dict):
            continue
        repo_root = manifest.get("repo_root")
        if not isinstance(repo_root, str) or not repo_root:
            continue
        for story_key, story in _stories(manifest).items():
            if not isinstance(story, dict) or story.get("status") != "pr_open":
                continue
            sha = story.get("ci_pending_sha")
            if not isinstance(sha, str) or not sha:
                continue
            pending.setdefault(repo_root, []).append(
                (plan_name, str(story_key), sha)
            )
    return pending


def _has_github_rollup(repo_root: str) -> bool:
    """Whether ``repo_root``'s CI is read by the GitHub GraphQL rollup.

    ADR 0016 decision 13: there is no GitLab CI cache in v1, so any other
    forge - GitLab, a plugin adapter, or one that does not resolve - is skipped
    here rather than fetched and failed every interval. Only the exception type
    is logged; a resolution failure must not stop the scan for other repos.
    """
    try:
        adapter = forge_registry.get_forge(repo_root)
    except (ValueError, PluginError) as exc:
        logger.debug(
            "CI rollup skipped: forge did not resolve: %s", type(exc).__name__
        )
        return False
    return isinstance(adapter, forge_github.GitHubForge)


def _refresh_ci_rollups(
    manifests: dict[str, dict], bus, events: list[dict]
) -> None:
    """Refresh one rollup per repository and wake plans whose CI finished.

    For each repository with a pending-CI story, at most one ``fetch_rollup``
    per :data:`CI_ROLLUP_INTERVAL_ENV` interval (default 30s) - one GraphQL
    query per repository per interval, so 120 per hour per repository at the
    default. The result is stored for ``checks_snapshot`` to serve.

    After a refresh, one ``reconcile`` event with ``{"reason": "ci_complete"}``
    is published per story whose sha's aggregate state is terminal (see
    :data:`_TERMINAL_CI_STATES`) and was pending or unknown at the previous
    refresh. A sha the rollup does not list (beyond its page window, or
    unclassifiable) keeps its last known state and is left to the REST path;
    the merge gate re-reads the manifest and decides everything itself.
    """
    pending = _pending_ci_stories(manifests)
    now = _ci_rollup_now()
    interval = _ci_rollup_interval_seconds()
    refreshed: dict[str, dict] = {}

    for repo_root, stories in pending.items():
        if not _has_github_rollup(repo_root):
            continue
        last = _LAST_ROLLUP_REFRESH.get(repo_root)
        if last is not None and now - last < interval:
            continue
        # Stamped BEFORE the fetch: a failing ``gh`` must not be retried by
        # every ~1s scan, and the interval bounds the call budget either way.
        _LAST_ROLLUP_REFRESH[repo_root] = now
        try:
            rollup = ci_rollup.fetch_rollup(repo_root)
        except CIStatusUnreadable as exc:
            logger.warning(
                "CI rollup refresh failed: %s",
                type(exc).__name__,
                extra={"plans": len({plan for plan, _, _ in stories})},
            )
            continue
        try:
            ci_rollup.store_rollup(
                repo_root, rollup, forge_github.ci_rollup_state_root()
            )
        except OSError as exc:
            # The wake below uses the payload in hand; only the cache misses
            # out, and the next interval stores it again.
            logger.warning(
                "CI rollup store failed: %s",
                type(exc).__name__,
                extra={"plans": len({plan for plan, _, _ in stories})},
            )
        refreshed[repo_root] = rollup

    for repo_root, rollup in refreshed.items():
        for plan_name, story_key, sha in pending[repo_root]:
            snapshot = rollup.get(sha)
            if snapshot is None:
                # Absent from the rollup: REST decides for this sha, so keep
                # the last known state for a later refresh to compare against.
                continue
            state = _aggregate_ci_states(snapshot)
            key = (plan_name, story_key)
            previous = _PREVIOUS_CI_STATE.get(key)
            _PREVIOUS_CI_STATE[key] = (sha, state)
            if state not in _TERMINAL_CI_STATES:
                continue
            if previous is not None and previous[0] == sha and previous[1] != PENDING:
                continue
            event = make_event(
                "reconcile", plan_name, payload={"reason": "ci_complete"}
            )
            bus.publish(event)
            events.append(event)
            logger.info(
                "woke plan: CI finished",
                extra={"plan": plan_name, "story": story_key},
            )

    # Bound the maps by the live pending stories: a story that left ``pr_open``
    # (or a repository with none left) starts from "unknown" next time.
    live_stories = {
        (plan, story)
        for stories in pending.values()
        for plan, story, _ in stories
    }
    for key in [key for key in _PREVIOUS_CI_STATE if key not in live_stories]:
        del _PREVIOUS_CI_STATE[key]
    for repo_root in [root for root in _LAST_ROLLUP_REFRESH if root not in pending]:
        del _LAST_ROLLUP_REFRESH[repo_root]



def _stories(manifest: dict) -> dict:
    """Return the manifest's ``stories`` mapping, or an empty one.

    Defensive on purpose: this runs inside the scheduler's scan loop, where a
    malformed neighbour manifest must never stop the sweep.
    """
    if not isinstance(manifest, dict):
        return {}
    stories = manifest.get("stories")
    return stories if isinstance(stories, dict) else {}


def _field_value(story: object, field_path: tuple[str, ...]):
    """Return the value at *field_path* inside *story*, or ``None``.

    A missing key or a non-dict value part-way down the path (a hand-edited
    ``merge_reverify: "pending"``) yields ``None`` instead of raising.
    """
    value = story
    for name in field_path:
        if not isinstance(value, dict):
            return None
        value = value.get(name)
    return value


def _status_map(manifest: dict) -> dict[str, str]:
    """Return ``{story key: status}`` for every well-formed story in *manifest*."""
    return {
        str(story_key): story["status"]
        for story_key, story in _stories(manifest).items()
        if isinstance(story, dict) and isinstance(story.get("status"), str)
    }


def job_results_ready(plan: str, manifest: dict) -> list[str]:
    """Return the story keys whose detached job has a brand-new result file.

    A story is ready when any path in :data:`JOB_RESULT_FIELDS` resolves to an
    existing regular file. Only the first sighting of a
    ``(plan, story, result path, st_mtime_ns)`` stamp is reported: the scan
    runs about once a second and must not re-wake the same finished job. A
    rewritten result file carries a new stamp and is reported again.

    This is a hint, not a decision: the caller publishes a ``reconcile`` event
    and the advance re-reads the manifest, including the result file, itself.
    """
    ready: list[str] = []
    listed: set[str] = set()
    for story_key, story in _stories(manifest).items():
        key = str(story_key)
        listed.add(key)
        for field_path in JOB_RESULT_FIELDS:
            result = _field_value(story, field_path)
            if not isinstance(result, str) or not result:
                continue
            try:
                info = os.stat(result)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            stamp = (plan, key, result, info.st_mtime_ns)
            if stamp in _PUBLISHED_JOB_RESULTS:
                continue
            _PUBLISHED_JOB_RESULTS.add(stamp)
            ready.append(key)
            # One wake per story even if two of its result files appear at
            # once: the advance re-reads the manifest and sees them both.
            break
    _PUBLISHED_JOB_RESULTS.difference_update(
        {
            stamp
            for stamp in _PUBLISHED_JOB_RESULTS
            if stamp[0] == plan and stamp[1] not in listed
        }
    )
    return ready


def newly_done(previous: dict[str, str] | None, current: dict) -> list[str]:
    """Return the story keys that just became ``done``, in manifest order.

    Parameters
    ----------
    previous:
        ``{story key: status}`` from the previous scan of the same plan. ``None``
        means this process has never scanned that plan (first sight, e.g. right
        after a daemon restart): nothing is newly done, so a restart does not
        wake every plan that depends on long-finished stories.
    current:
        The manifest as just read.
    """
    if previous is None:
        return []
    return [
        str(story_key)
        for story_key, story in _stories(current).items()
        if isinstance(story, dict)
        and story.get("status") == "done"
        and previous.get(str(story_key)) != "done"
    ]


#: The lifecycle event published when a story moves into each of these statuses.
#: The GitHub Issues and Jira syncs subscribe to these types; ``done`` is the
#: one status whose event name differs.
_LIFECYCLE_EVENT_BY_STATUS = {"pr_open": "pr_open", "done": "story_done", "parked": "parked"}


def lifecycle_events(plan: str, previous: dict[str, str] | None, manifest: dict) -> list[dict]:
    """Return one lifecycle event per story that just moved into a lifecycle status.

    Parameters
    ----------
    plan:
        The plan name the events are published for.
    previous:
        ``{story key: status}`` from the previous scan of the same plan. ``None``
        means first sight in this process: nothing is published, as with
        :func:`newly_done`, so a restart does not replay every story.
    manifest:
        The manifest as just read.

    A story whose status is ``pr_open``, ``done`` or ``parked`` now, and was
    something else (or absent) on the previous pass, gets one event carrying
    the status it held before. A story that passed through two statuses between
    passes is reported for the one it holds now only.
    """
    if previous is None:
        return []
    events = []
    for story_key, story in _stories(manifest).items():
        if not isinstance(story, dict) or not isinstance(story.get("status"), str):
            continue
        status = story["status"]
        event_type = _LIFECYCLE_EVENT_BY_STATUS.get(status)
        key = str(story_key)
        if event_type is None or previous.get(key) == status:
            continue
        events.append(
            make_event(
                event_type,
                plan,
                story_key=key,
                payload={"previous_status": previous.get(key)},
                namespace=_event_namespace(),
            )
        )
    return events


def _lifecycle_pass(plan: str, previous: dict[str, str] | None, manifest: dict, bus) -> list[dict]:
    """Publish the lifecycle events of one plan's pass and return them. Never raises."""
    try:
        events = lifecycle_events(plan, previous, manifest)
    except Exception as exc:  # noqa: BLE001 - one broken detection must not stop the sweep
        logger.warning(
            "lifecycle event pass failed: %s",
            type(exc).__name__,
            extra={"plan": plan},
        )
        return []
    for event in events:
        bus.publish(event)
    return events


def _blocked_by_wakes(
    manifests: dict[str, dict], transitions: dict[str, list[str]]
) -> dict[str, list[str]]:
    """Map each dependent plan to the ``"<plan>:<story>"`` blockers it waits on.

    *manifests* is every manifest this pass read and *transitions* maps a plan
    to the story keys that just became ``done`` in it. A dependent plan is
    reported once however many of its blockers finished, so one pass wakes it
    once.
    """
    finished = {
        f"{plan}:{story_key}"
        for plan, story_keys in transitions.items()
        for story_key in story_keys
    }
    wakes: dict[str, list[str]] = {}
    for dependent_plan, manifest in manifests.items():
        for story in _stories(manifest).values():
            if not isinstance(story, dict):
                continue
            blocked_by = story.get("blocked_by")
            if not isinstance(blocked_by, list):
                continue
            hits = [
                blocker
                for blocker in blocked_by
                if isinstance(blocker, str) and blocker in finished
            ]
            if hits:
                wakes.setdefault(dependent_plan, []).extend(hits)
    return wakes


def _scan_drops(manifest, plan_name):
    """Ingest the checkpoint and usage drops a sandboxed run left in its worktree."""
    checkpoint_drop.scan(manifest, plan_name)
    usage_drop.scan(manifest, plan_name)


def publish_requested_wakes(bus) -> list[dict]:
    """Publish one ``requested`` reconcile event per claimed operator wake marker.

    Returns the events published. A failing claim is logged by exception class
    at WARNING and yields the events published before it failed (none, when the
    claim itself raises).
    """
    events: list[dict] = []
    try:
        for woken_plan in wake.claim_wakes():
            event = make_event(
                "reconcile",
                woken_plan,
                payload={"reason": "requested"},
                namespace=_event_namespace(),
            )
            bus.publish(event)
            events.append(event)
            logger.info("woke plan: operator requested", extra={"plan": woken_plan})
    except Exception as exc:  # noqa: BLE001 - one broken wake must not stop the sweep
        logger.warning("requested wake pass failed: %s", type(exc).__name__)
    return events


def light_pass(bus) -> list[dict]:
    """Run the per-tick pass that does not read manifests: claim operator wakes.

    The job watch list is host-wide, so it is polled only on the default
    namespace's pass; light_pass runs once per namespace and each tick polls once.
    """
    events = publish_requested_wakes(bus)
    if is_default_namespace(current_namespace()):
        events += job_watch.poll(bus)
    return events


def scan_all_plans(bus):
    """Scan all plan manifests and publish events.

    The function iterates over every plan that
    :func:`pipeline.manifest_source.read_plan_names` lists, in sorted order.
    For each manifest it:

    * Reads it through :func:`pipeline.manifest_source.read_plan_manifest`, so
      the record store is the primary source and this host's plan directory
      the fallback; a missing or malformed manifest is skipped.

    * Skips any manifest that has a truthy ``paused`` key.
    * Delegates to :func:`scan_done_markers` for the ``agent_done`` publishing.
    * Wakes detached-job and blocked-plan work as a ``reconcile`` event:
      ``{"reason": "job_result", "stories": [...]}`` for a plan with a
      finished detached job (see :func:`job_results_ready`), and
      ``{"reason": "blocked_by_done"}`` for a plan whose ``blocked_by`` names
      a story that just became ``done`` (see :func:`newly_done`).

    After the manifest loop it also drains the cross-process wake markers
    (see :func:`pipeline.wake.claim_wakes`), publishing one
    ``{"reason": "requested"}`` ``reconcile`` event per claimed plan. That is
    how an operator action taken in the MCP server or the dashboard -- on a bus
    this scheduler never sees -- reaches the scan.

    A wake only enqueues the plan: the advance re-reads the manifest and
    decides everything from it. A wake pass that raises is logged at WARNING
    and changes neither the sweep nor this function's return value.

    The returned list contains all events produced across every plan, flattened
    into a single list.
    """
    events: list[dict] = []
    repo_plans: dict[str, str] = {}
    status_counts: dict[str, int] = {}
    capacity_in_use = 0
    # Every manifest this pass read, plus the story keys that just became done
    # in each: a dependent plan may sort before or after its blocker, so the
    # blocked_by resolution runs after the loop over these two maps.
    manifests: dict[str, dict] = {}
    transitions: dict[str, list[str]] = {}
    for plan_name in manifest_source.read_plan_names(fallback_on_error=True):
        manifest = manifest_source.read_plan_manifest(plan_name, fallback_on_error=True)
        if manifest is None:
            logger.warning(
                "Skipping unreadable manifest for plan %s", plan_name, extra={"plan": plan_name}
            )
            continue
        if manifest.get("paused"):
            continue
        manifests[plan_name] = manifest
        counts = _manifest_status_counts(manifest)
        capacity_in_use += counts.get(CAPACITY_IN_USE_STATUS, 0)
        for status, count in counts.items():
            status_counts[status] = status_counts.get(status, 0) + count
        # A checkpoint dropped just before the done marker is journalled first.
        _scan_drops(manifest, plan_name)
        events.extend(scan_done_markers(manifest, plan_name, bus))
        # A finished detached job is visible in this manifest alone. The wake
        # is a hint: the advance re-reads the manifest and the result file.
        try:
            ready = job_results_ready(plan_name, manifest)
        except Exception as exc:  # noqa: BLE001 - one broken wake must not stop the sweep
            logger.warning(
                "job_result wake pass failed: %s",
                type(exc).__name__,
                extra={"plan": plan_name},
            )
        else:
            if ready:
                event = make_event(
                    "reconcile",
                    plan_name,
                    payload={"reason": "job_result", "stories": ready},
                    namespace=_event_namespace(),
                )
                bus.publish(event)
                events.append(event)
        # Compare with the previous pass's statuses, then remember this pass's.
        status_key = (current_namespace(), plan_name)
        previous_statuses = _PREVIOUS_STATUS.get(status_key)
        try:
            just_done = newly_done(previous_statuses, manifest)
        except Exception as exc:  # noqa: BLE001 - one broken wake must not stop the sweep
            logger.warning(
                "blocked_by wake pass failed: %s",
                type(exc).__name__,
                extra={"plan": plan_name},
            )
        else:
            if just_done:
                transitions[plan_name] = just_done
        events.extend(_lifecycle_pass(plan_name, previous_statuses, manifest, bus))
        _PREVIOUS_STATUS[status_key] = _status_map(manifest)
        repo_root = manifest.get("repo_root")
        if repo_root and os.path.isdir(repo_root):
            repo_plans.setdefault(repo_root, plan_name)
    # Serve CI from the per-repository rollup: refresh it at most once per
    # repository per interval and wake each plan once when its pending sha
    # stops running. Wrapped: a broken fetch must never break the sweep.
    try:
        _refresh_ci_rollups(manifests, bus, events)
    except Exception as exc:  # noqa: BLE001 - one broken CI pass must not stop the sweep
        logger.warning(
            "CI rollup refresh pass failed: %s",
            type(exc).__name__,
        )
    # Cross-process operator wakes (approve, resume, ingest, set status, patch,
    # mark done) arrive as one marker file per plan written by the MCP server or
    # dashboard; nothing in-process crosses to this scheduler on the default bus.
    # The claim is a rename, so a wake is delivered once even with a concurrent
    # pass. Wrapped: a broken wake must not stop the sweep or change its result.
    events.extend(publish_requested_wakes(bus))
    if transitions:
        try:
            wakes = _blocked_by_wakes(manifests, transitions)
        except Exception as exc:  # noqa: BLE001 - one broken wake must not stop the sweep
            logger.warning("blocked_by resolution failed: %s", type(exc).__name__)
        else:
            for dependent_plan, blockers in wakes.items():
                event = make_event(
                    "reconcile",
                    dependent_plan,
                    payload={"reason": "blocked_by_done"},
                    namespace=_event_namespace(),
                )
                bus.publish(event)
                events.append(event)
                logger.info(
                    "woke plan %s: blocking stories finished (%d)",
                    dependent_plan,
                    len(blockers),
                    extra={"plan": dependent_plan, "stories": len(blockers)},
                )
    # Advisory check must never break the sweep or change its return value.
    try:
        _scan_security_audits(repo_plans)
    except Exception:
        logger.exception("security audit due check failed")
    # Ship each chain's head to the external anchor. A broken sink is a
    # WARNING, never a reason to skip the sweep: tamper evidence must not be
    # able to stop dispatch, and the scan's return value is unchanged either way.
    try:
        audit_anchor.anchor_heads()
    except Exception as exc:  # noqa: BLE001 - the sweep must survive a broken sink
        logger.warning("audit anchor pass failed: %s", type(exc).__name__)
    # Last statement of a successful tick: publish the gauge snapshot built
    # from the manifests above. A tick that raised never reaches this line, so
    # the previous complete snapshot stays published instead of being zeroed.
    update_manifest_snapshot(status_counts, capacity_in_use)
    return events