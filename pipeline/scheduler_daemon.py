"""In-process scheduler daemon that owns the pipeline's cadence.

Historically an external clock (a launchd plist) fired ``advance_all_plans``
on a fixed interval. ``SchedulerDaemon`` takes ownership of that cadence so
the pipeline no longer depends on an external scheduler.

Any use of ``advance_all_plans`` for a ``__main__`` entrypoint must import it
lazily, inside a function: tests patch ``pipeline.server.advance_all_plans``,
and a module-level binding would not see the patch.
"""
import datetime as _dt
import json
import logging
import os
import signal as _signal_module
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from pipeline import config_provenance, manifest_source, scan_cadence, watchers  # noqa: F401 - re-exported
from pipeline.actor import SYSTEM_SCHEDULER, bind_principal  # noqa: F401 - re-exported
from pipeline.dispatch_fence import mark_worker_abandoned  # noqa: F401 - re-exported
from pipeline.event_wiring import build_bus
from pipeline.events import EventBus
from pipeline.events_nats_consumer import start_consumers, stop_consumers
from pipeline.host_state import HostState, build_host_state
from pipeline.scheduler_daemon_health import (
    STALE_CHECKOUT_NOTIFIED as _STALE_CHECKOUT_NOTIFIED,  # noqa: F401 - re-exported
)
from pipeline.scheduler_daemon_health import (
    join_with_heartbeat,
    notify_if_checkout_stale,
    run_with_watchdog,
)
from pipeline.scheduler_scan_namespaces import scan_all_namespaces
from pipeline.tick_checks import run_tick_checks
from pipeline.watchers import scan_all_plans

logger = logging.getLogger(__name__)


def _checkout_git_state() -> dict:
    """Report the revision of the checkout THIS process imported ``pipeline``
    from, and how far that checkout trails its configured upstream.

    A merged change is invisible to a running scheduler until its checkout is
    pulled AND the process is restarted: the daemon imports ``pipeline.*`` from
    the checkout it was started in, so the running code is that working tree's
    revision, never the remote's.  Both values are recorded so a stale
    scheduler is distinguishable from a current one.

    ``REPO_ROOT`` is deliberately not consulted: it is a configured value (the
    installed scheduler sets it to a per-plan sentinel), not necessarily the
    tree this code was imported from.  The code's own location is the only
    reliable answer, so it is what is used.

    Never raises: missing git, a checkout that is not a repository, an
    unconfigured upstream, or a timeout leaves the value ``None``.
    """
    from pipeline import paths

    checkout = os.path.dirname(os.path.dirname(os.path.abspath(paths.__file__)))
    state: dict = {"sha": None, "behind_origin": None}
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=checkout, check=False, capture_output=True, text=True, timeout=10,
        )
        if head.returncode == 0:
            state["sha"] = head.stdout.strip() or None
        behind = subprocess.run(
            ["git", "rev-list", "--count", "HEAD..@{upstream}"],
            cwd=checkout, check=False, capture_output=True, text=True, timeout=10,
        )
        if behind.returncode == 0:
            state["behind_origin"] = int(behind.stdout.strip() or "0")
    except Exception as exc:  # noqa: BLE001 - a probe must never raise
        # Missing git, a checkout that is not a repository, an unconfigured
        # upstream, a timeout, or unparsable output: all of them leave the
        # corresponding field None rather than taking the daemon's health
        # surface (or the preflight check reading it) down. The error class is
        # logged (never the values) so a permanently blind probe is visible.
        logger.debug("checkout revision probe failed (%s)", type(exc).__name__)
    return state


# Exposed as a bare callable (rather than the module) so tests can patch it
# in isolation with a fake handler-recorder without losing access to the
# SIGTERM/SIGINT constants, which are read from ``_signal_module`` directly.
signal = _signal_module.signal

# Re-exported: callers and tests reach these names through this module.
from pipeline.scheduler_timeouts import (  # noqa: F401
    _ABANDON_RESTART_THRESHOLD_ENV,
    _ABANDON_WORKER_GRACE_ENV,
    _DEFAULT_ABANDON_RESTART_THRESHOLD,
    _DEFAULT_ABANDON_WORKER_GRACE_S,
    _DEFAULT_HEARTBEAT_INTERVAL_S,
    _DEFAULT_RECONCILE_JOIN_TIMEOUT_S,
    _DEFAULT_SCAN_JOIN_TIMEOUT_S,
    _DRAIN_JOIN_TIMEOUT_ENV,
    _DRAIN_JOIN_TIMEOUT_SECONDS,
    _HEARTBEAT_INTERVAL_ENV,
    _RECONCILE_JOIN_TIMEOUT_ENV,
    _SCAN_JOIN_TIMEOUT_ENV,
    _abandon_restart_threshold,
    _abandon_worker_grace_seconds,
    _apply_scheduler_role_call_clamp,
    _drain_join_timeout_seconds,
    _heartbeat_interval_seconds,
    _reconcile_join_timeout_seconds,
    _scan_join_timeout_seconds,
)

# cops-03: minimum seconds between two "still alive ... waiting out the grace
# window" WARNINGs for the same abandoned worker. The warning used to fire on
# every loop iteration (once per second for the 300s default grace window);
# the first emission and the final grace-exit ERROR are unchanged.
_ABANDON_WARNING_INTERVAL_S = 30.0


class SchedulerDaemon:
    """Drives the event-driven pipeline's scan + reconcile cadence.

    Collaborators are dependency-injected so the daemon is fully testable
    without real time, real processes, or real plans.
    """

    def __init__(
        self,
        reconcile_fn,
        scan_fn,
        bus: EventBus,
        interval_s: float = 60,
        sleep_fn=time.sleep,
        clock=time.monotonic,
        health_path=None,
        lease=None,
    ) -> None:
        self._reconcile_fn = reconcile_fn
        self._scan_fn = scan_fn
        self._bus = bus
        self._interval_s = interval_s
        self._sleep_fn = sleep_fn
        self._clock = clock
        # Interval gating: last time we reconciled.
        self._last_reconcile = clock()
        # Health surface state
        self._health_path = health_path
        # Liveness heartbeat (story SCHED-HEARTBEAT): set only while a watchdog
        # join is mid-phase, so ``write_health`` can surface ``phase`` and
        # ``heartbeat_ts`` in the FILE payload while the phase runs and omit
        # both on a clean tick (existing tests pin the file payload to
        # ``{**health(), "config": ...}``). ``health()`` never reads these.
        self._heartbeat_phase = None
        self._heartbeat_ts = None
        self._last_reconcile_ts: str | None = None
        self._last_scan_ts: str | None = None
        self._last_error: str | None = None
        self._reconcile_count = 0
        self._scan_count = 0
        # Additive scan-watchdog state (story sh-02). Kept off the ``health()``
        # dict until a timeout actually happens because existing tests pin the
        # exact clean-tick key set.
        self._scan_timed_out = 0
        self._last_scan_timeout_ts: float | None = None
        # Reconcile-phase watchdog state (story LOCKSTARVE-C1). Unlike the
        # scan fields above, ``reconcile_timed_out`` is always present in
        # ``health()`` (0 on a clean tick) — the pinned exact-equality key
        # tests were reconciled to admit it.
        self._reconcile_timed_out = 0
        self._last_reconcile_timeout_ts: float | None = None
        # Per-attempt flag backing health()'s additive
        # ``last_reconcile_timeout_ts``: True only while the MOST RECENT
        # reconcile attempt timed out. Reset at the start of every attempt so
        # a later clean tick's health() returns exactly the seven pinned keys
        # again (no stale timestamp leaking in) while the cumulative
        # ``reconcile_timed_out`` counter keeps reflecting the earlier
        # timeout.
        self._last_reconcile_attempt_timed_out = False
        # Abandon-restart escape hatch state (story LOCKSTARVE-C2): the
        # CONSECUTIVE watchdog-worker abandonment streak. Incremented only in
        # ``_run_with_watchdog``'s abandonment branch (one point covers both
        # the scan and reconcile phases) and reset to 0 by ``run_once`` on
        # any tick whose phases all completed normally — consecutive, never
        # cumulative, so abandonments spread across a healthy day never
        # trigger a restart. Surfaced in ``health()`` only while non-zero
        # (the gated ``scan_timed_out`` pattern) so a clean tick's key set
        # stays byte-for-byte unchanged.
        self._consecutive_abandons = 0
        # Abandoned-worker ledger (story SRR-2): every watchdog worker that
        # was abandoned, as ``(thread, monotonic timestamp)`` pairs stamped at
        # the abandonment. A worker still alive long after its abandonment is
        # a blocked call that has not returned — the plan ``_plan_lock`` it
        # holds is leaked on a horizon the daemon cannot influence, and
        # process death is the only release. ``run_once`` prunes dead workers
        # each tick and raises SystemExit(1) once a survivor outlives the
        # grace window (``_abandon_worker_grace_seconds``).
        self._abandoned_workers: list[tuple[threading.Thread, float]] = []
        # cops-03: last loop time each abandoned worker's "still alive ...
        # waiting out the grace window" WARNING was emitted, keyed by the
        # worker thread. The warning used to fire on EVERY tick (one line per
        # second for the whole 300s grace window); it is now throttled to at
        # most one per worker per ``_ABANDON_WARNING_INTERVAL_S``. Entries are
        # pruned with the ledger so a dead worker leaves no state behind.
        self._abandoned_worker_warned_at: dict[threading.Thread, float] = {}
        # The most recent drain worker (story SWH-03): kept across ticks so a
        # worker abandoned by the join timeout below can be recognized as
        # still alive on the next tick, which must skip its drain rather than
        # start a second drainer that would race the outbox merge and drop a
        # spooled notification. Overwritten only when a new worker is started.
        self._drain_worker: threading.Thread | None = None
        # Shared scheduler lease (see pipeline/scheduler_lease.py). None means a
        # host-local store: no lease check and no "role" in the health file.
        self._lease = lease

    def start(self) -> None:
        """Perform an immediate reconcile sweep on startup.

        This method is idempotent for the caller: it calls ``_reconcile_fn``
        exactly once, updates health metrics and interval gating state.
        The sweep runs through the same bounded watchdog path
        :meth:`run_once` uses, so a wedged call is abandoned at
        ``PIPELINE_RECONCILE_JOIN_TIMEOUT_SECONDS`` instead of stalling
        startup forever; a timeout records the same timeout metrics
        ``run_once`` records.
        It does not swallow exceptions; any error propagates to the caller.
        """
        # Replace the previous process's health file BEFORE the startup
        # reconcile runs. Health used to be written only inside run_once,
        # after the scan phase, so a freshly started scheduler left the dead
        # process's file on disk for up to a full interval - a reader
        # (dashboard, preflight, a model) would see a foreign config.pid and
        # a stale last_error such as "reconcile_fn stalled past the join
        # deadline" and diagnose a wedge that does not exist. Guarded exactly
        # like the post-scan write: a failing health write must never kill
        # the loop.
        if self._health_path is not None:
            try:
                self.write_health(self._health_path)
            except Exception:
                logger.exception("write_health failed at startup")
        # Perform reconcile immediately, through the SAME bounded watchdog
        # path run_once uses. Calling _reconcile_fn() bare here left a stall
        # unbounded: no join deadline, so the call never reached the
        # abandonment ledger, never engaged the grace/restart hatch, and -
        # because health is written only inside run_once - left the process
        # alive reporting alive=True while the loop had not started.
        timeout_s = _reconcile_join_timeout_seconds()
        self._last_reconcile_attempt_timed_out = False
        completed, outcome = self._run_with_watchdog(
            self._reconcile_fn,
            timeout_s=timeout_s,
            label="reconcile",
        )
        if not completed:
            logger.error(
                "startup reconcile_fn stalled past the %.1fs join deadline "
                "(PIPELINE_RECONCILE_JOIN_TIMEOUT_SECONDS); abandoning the "
                "worker after %.1fs and entering the loop",
                timeout_s,
                outcome,
            )
            self._reconcile_timed_out += 1
            self._last_reconcile_timeout_ts = time.time()
            self._last_reconcile_attempt_timed_out = True
            self._last_error = (
                f"reconcile_fn stalled past the join deadline "
                f"({outcome:.1f}s elapsed); worker abandoned"
            )
        now_ts = _dt.datetime.now(_dt.UTC).isoformat()
        self._last_reconcile_ts = now_ts
        self._reconcile_count += 1
        # Update interval gating clock so run_once does not reconcile again
        # until the configured interval has elapsed.
        self._last_reconcile = self._clock()

    def health(self) -> dict:
        """Return a snapshot of the daemon's health state."""
        snapshot: dict[str, Any] = {
            "alive": True,
            "last_reconcile_ts": self._last_reconcile_ts,
            "last_scan_ts": self._last_scan_ts,
            "last_error": self._last_error,
            "reconcile_count": self._reconcile_count,
            "scan_count": self._scan_count,
            "reconcile_timed_out": self._reconcile_timed_out,
        }
        # The watchdog timestamp fields stay additive-only: each appears only
        # on a tick whose phase actually timed out, so the clean-tick
        # health() key set stays exactly the seven pinned keys
        # (reconcile_timed_out is always present; the scan counter is
        # surfaced additively alongside its timestamp, mirroring it).
        if self._scan_timed_out:
            snapshot["scan_timed_out"] = self._scan_timed_out
            snapshot["last_scan_timeout_ts"] = self._last_scan_timeout_ts
        if self._last_reconcile_attempt_timed_out:
            snapshot["last_reconcile_timeout_ts"] = (
                self._last_reconcile_timeout_ts
            )
        if self._consecutive_abandons:
            # Abandon-restart streak (story LOCKSTARVE-C2), gated exactly
            # like ``scan_timed_out``: present only once it is non-zero so
            # the clean-tick key set stays byte-for-byte unchanged.
            snapshot["consecutive_abandonments"] = self._consecutive_abandons
        abandoned_workers_alive = sum(
            1 for worker, _ts in self._abandoned_workers if worker.is_alive()
        )
        if abandoned_workers_alive:
            # Abandoned-worker leak detector (story SRR-2), gated exactly
            # like ``scan_timed_out``: present only while the count is
            # non-zero so the clean-tick key set stays byte-for-byte
            # unchanged. Read-only: health() never prunes the ledger, so a
            # health poll cannot change the streak gate on the next tick.
            snapshot["abandoned_workers_alive"] = abandoned_workers_alive
        return snapshot

    def config_fingerprint(self) -> dict:
        """Return the config THIS process actually resolved (story CFG-B1).

        Additive surface only: this deliberately lives OUTSIDE ``health()``
        because existing tests pin health()'s exact key set. Every value is
        read at call time (module-attribute access, nothing cached on self)
        so a rebound plan dir is visible immediately and the fingerprint
        always describes the current process. The plan directory is the
        host-local root the host state resolves (the live
        ``pipeline.server.PLAN_DIR`` binding), the same root the dashboard
        reports, so the two fingerprints stay comparable.

        ``dispatch_backend`` is ``None`` when ``PIPELINE_BACKEND_DISPATCH``
        is unset or empty — never a ``KeyError`` and never an empty string.
        """
        # Imported lazily (not at module scope) so the values are read live
        # on every call; ``from pipeline.paths import PLAN_DIR`` at the top
        # of this module is an import-time snapshot and must not be used.
        from pipeline import config, paths

        checkout = _checkout_git_state()
        return {
            "plan_dir": str(build_host_state().root()),
            "worktree_root": str(paths.WORKTREE_ROOT),
            "autonomy": config.PIPELINE_AUTONOMY,
            "dispatch_backend": os.environ.get("PIPELINE_BACKEND_DISPATCH")
            or None,
            "checkout_sha": checkout["sha"],
            "checkout_behind_origin": checkout["behind_origin"],
            "pid": os.getpid(),
        }

    def _notify_if_checkout_stale(self, health: dict) -> None:
        notify_if_checkout_stale(health)

    def write_health(self, path: str) -> None:
        """Atomically write the health JSON to *path*.

        The file is written to ``<path>.tmp`` first and then moved into place
        with :func:`os.replace` for atomicity.

        The file payload is ``{**health(), "config": config_fingerprint()}``:
        the seven pinned health keys (the six originally pinned keys plus the
        always-present ``reconcile_timed_out`` counter) plus the config
        fingerprint this process resolved, so the dashboard's
        ``/api/health`` (and the preflight divergence check) can compare it
        against their own resolution. ``health()`` itself returns exactly
        that pinned seven-key set on a clean tick — the ``config`` key
        exists only in the file. On a timeout tick the watchdog fields
        (``scan_timed_out``/``last_scan_timeout_ts`` when the scan timed
        out, ``last_reconcile_timeout_ts`` when the reconcile timed out)
        are additive extras in both the dict and the file.
        """
        tmp_path = f"{path}.tmp"
        health = self.health()
        # Computed once: the staleness check needs the fingerprint's
        # ``checkout_behind_origin`` (health()'s key set is pinned).
        config = self.config_fingerprint()
        payload = {**health, "config": config}
        if self._lease is not None:
            payload["role"] = "active"
        # Liveness heartbeat (story SCHED-HEARTBEAT): present in the FILE only
        # while a watchdog join is mid-phase, so a busy-but-alive daemon's file
        # keeps advancing and a reader can distinguish it from a dead or wedged
        # one. Omitted on a clean tick, which keeps the file payload exactly
        # ``{**health(), "config": ...}`` for existing readers and tests.
        if self._heartbeat_phase is not None:
            payload["heartbeat_ts"] = self._heartbeat_ts
            payload["phase"] = self._heartbeat_phase
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp_path, path)
        # Advisory: a merged orchestration change stays inert until restart,
        # and a stalled consumer stops the pipeline silently. Neither check
        # may break the health write above; both are fail-soft inside.
        run_tick_checks(self, config)

    def _join_with_heartbeat(self, worker, timeout_s, label):
        join_with_heartbeat(self, worker, timeout_s, label)

    def _run_with_watchdog(self, fn, *, timeout_s, label):
        """Run ``fn`` under the bounded-join watchdog (see scheduler_daemon_health).

        KNOWN LIMITATION (do not fix here): abandoning the worker leaves any
        plan ``_plan_lock`` held by the wedged call locked until the process
        dies; the watchdog converts a total freeze into a degraded-but-alive
        scheduler. The LOCKSTARVE-C2 escape hatch
        (``PIPELINE_SCAN_ABANDON_RESTART_THRESHOLD``) bounds that damage.
        """
        return run_with_watchdog(self, fn, timeout_s=timeout_s, label=label)

    def _scan_with_watchdog(self, scan_fn):
        """Run ``scan_fn`` in one worker daemon-thread with a bounded join.

        Thin delegating wrapper around :meth:`_run_with_watchdog` (the
        rename-and-delegate shape used elsewhere in this codebase, e.g.
        ``_advance_pipeline_locked`` / ``_advance_pipeline_locked_impl``),
        kept so existing callers and tests are untouched.

        KNOWN LIMITATION (inherited from ``_run_with_watchdog``): abandoning
        the worker leaves any plan ``_plan_lock`` held by the wedged call
        locked until the process dies. Escape hatch (story LOCKSTARVE-C2):
        after ``PIPELINE_SCAN_ABANDON_RESTART_THRESHOLD`` (default 3)
        CONSECUTIVE abandonments the daemon writes health, logs an ERROR, and
        raises ``SystemExit(1)`` so launchd (KeepAlive=true) restarts the
        process — process death is the only thing that releases the leaked
        flock; values <= 0 disable the hatch.
        """
        return self._run_with_watchdog(
            scan_fn, timeout_s=_scan_join_timeout_seconds(), label="scan"
        )

    def _require_lease_held(self) -> None:
        """Exit before the next phase when the shared lease is lost.

        A phase already running is not interrupted; only the start of each phase
        is gated. The supervisor restarts the process, which then stands by.
        """
        if self._lease is None or self._lease.held():
            return
        logger.error("scheduler: lease lost, stopping")
        if self._health_path is not None:
            try:
                self.write_health(self._health_path)
            except Exception:
                logger.exception("write_health failed after lease loss")
        raise SystemExit(1)

    def run_once(self) -> dict:
        """Perform one iteration: scan first, then reconcile if due.

        ``scan_fn`` is the cheap, event-driven path and runs every call.
        ``reconcile_fn`` (the watchdog/recovery sweep) only runs once
        ``interval_s`` has elapsed on the injected clock since the last
        reconcile. Exceptions from either are logged and swallowed so a single
        bad plan cannot kill the loop.

        If the consecutive watchdog-abandonment streak has reached
        ``PIPELINE_SCAN_ABANDON_RESTART_THRESHOLD`` (story LOCKSTARVE-C2),
        the health file is written first and THEN ``SystemExit(1)`` is
        raised, so launchd restarts the process and releases any leaked plan
        flock.

        With a shared scheduler lease, each phase starts only while the lease is
        held; otherwise ``SystemExit(1)`` is raised before that phase runs.
        """
        from pipeline import scheduler_tick

        # Streak snapshot for this tick (story LOCKSTARVE-C2): if no phase
        # abandons a worker below, every phase completed normally and the
        # streak ends — finish_tick resets it after the phases.
        streak_at_start = self._consecutive_abandons
        self._require_lease_held()
        scanned = scheduler_tick.run_scan_phase(self)
        now = self._clock()
        reconciled = False
        if scheduler_tick.reconcile_is_due(self, now):
            self._require_lease_held()
            reconciled = scheduler_tick.run_reconcile_phase(self, now)
        self._require_lease_held()
        scheduler_tick.run_drain_phase(self)
        self._require_lease_held()
        scheduler_tick.run_intake_phases()
        scheduler_tick.check_abandoned_workers(self)
        scheduler_tick.finish_tick(self, streak_at_start)
        return {"scanned": scanned, "reconciled": reconciled}

    def run_forever(self, stop_event) -> None:
        """Run until ``stop_event`` is set.

        Registers SIGTERM/SIGINT handlers that set ``stop_event`` so the daemon
        shuts down gracefully. The handlers never call :func:`sys.exit`.
        """

        def _handler(signum, frame):  # pragma: no cover - exercised via tests
            stop_event.set()

        signal(_signal_module.SIGTERM, _handler)
        signal(_signal_module.SIGINT, _handler)

        # Perform an initial reconcile sweep before entering the loop.
        self.start()

        while True:
            self.run_once()
            self._sleep_fn(1)
            if stop_event.is_set():
                break

# One-sided diffs that are known-benign and must NOT warn. Each entry needs a
# written justification: a key present in only one layer normally means the two
# code paths run with different behaviour, which is exactly what this guard
# exists to surface. Only add a name here when the divergence is provably
# harmless. Currently empty: every one-sided diff observed in the live config
# (PIPELINE_AUTO_TRIAGE, PIPELINE_TDD_SPLIT, PIPELINE_DECOMPOSE) is a real
# divergence, so none may be silenced.
_BENIGN_ONE_SIDED_DIFFS: frozenset[str] = frozenset()


def _report_env_conflicts() -> None:
    """Warn about env var conflicts between launchd plist and MCP server.

    The report itself lives in :mod:`pipeline.config_provenance` so the
    effective-config view can reuse it; this delegate keeps the daemon's
    benign-diff policy local.
    """
    config_provenance.report_env_conflicts(_BENIGN_ONE_SIDED_DIFFS)


def run_daemon(
    *,
    host_state: HostState | None = None,
    advance_fn: Callable[[], Any] | None = None,
) -> int:
    """Production composition root: build real collaborators and run.

    Acquires an exclusive, non-blocking single-instance lock at
    ``PLAN_DIR / ".scheduler_daemon.lock"`` before doing any work, so
    two daemons can never run two clocks. If another instance already holds
    the lock, this returns 1 immediately without calling ``scan_fn``,
    ``reconcile_fn``, or ``run_forever``.

    ``host_state`` and ``advance_fn`` default to the live host state and
    ``pipeline.server.advance_all_plans``; tests pass their own instead of
    patching the server module.
    """
    from pipeline import instance_heartbeat, leases, scheduler_lease

    from .authorization import activate_authorizer
    from .log_format import configure_logging_from_env
    from .settings_env_guard import refuse_retired_env

    # Exit before the lock so nothing is claimed under a stale configuration.
    refuse_retired_env()
    configure_logging_from_env()
    activate_authorizer()

    raw_interval = os.environ.get("PIPELINE_SCHEDULER_INTERVAL_S", "60")
    try:
        interval_s = int(raw_interval)
    except ValueError:
        print(
            f"scheduler_daemon: PIPELINE_SCHEDULER_INTERVAL_S must be an "
            f"integer, got {raw_interval!r}",
            file=sys.stderr,
        )
        return 1
    if interval_s <= 0:
        print(
            f"scheduler_daemon: PIPELINE_SCHEDULER_INTERVAL_S must be a "
            f"positive integer, got {interval_s}",
            file=sys.stderr,
        )
        return 1

    if host_state is None:
        host_state = build_host_state()
    # Held for the process lifetime: the lock object owns the fd, so it must
    # stay referenced until run_forever() returns or the flock releases early.
    lock = host_state.scheduler_pid_lock()
    if not lock.acquire():
        print(
            "scheduler_daemon: another instance already holds the lock at "
            f"{lock.path}, exiting",
            file=sys.stderr,
        )
        return 1

    _report_env_conflicts()

    # Fail loudly if this process is running from a deleted interpreter tree
    # (e.g. Homebrew replaced python@3.14.9 with 3.14.10). Already-imported
    # modules keep working, so the failure would otherwise surface later as a
    # silent per-import ModuleNotFoundError. Exiting is the point: launchd's
    # KeepAlive restarts the daemon on the current interpreter.
    from pipeline.runtime_check import interpreter_problem

    problem = interpreter_problem()
    if problem is not None:
        print(f"scheduler_daemon: ERROR {problem}", file=sys.stderr)
        return 1

    health_path = os.environ.get("PIPELINE_SCHEDULER_HEALTH_PATH") or str(
        host_state.scheduler_health_path()
    )

    stop_event = threading.Event()
    renewer_stop = threading.Event()
    lease = None
    try:
        store = leases.lease_store()
    except leases.LeaseError as exc:
        print(f"scheduler_daemon: lease store unavailable: {exc}", file=sys.stderr)
        return 1
    # Before standing by, so a standby instance beats too.
    heartbeat_stop = instance_heartbeat.start_for_process()
    if store.shared:
        try:
            ttl_s = scheduler_lease.ttl_from_env()
        except ValueError as exc:
            print(f"scheduler_daemon: {exc}", file=sys.stderr)
            return 1
        lease = scheduler_lease.SchedulerLease(store, scheduler_lease.owner_id(), ttl_s)
        # Signals must stop a standby too, so the handlers go in before it waits.
        signal(_signal_module.SIGTERM, lambda _signum, _frame: stop_event.set())
        signal(_signal_module.SIGINT, lambda _signum, _frame: stop_event.set())
        if not scheduler_lease.stand_by(lease, host_state, stop_event, stop_event.wait):
            _set_if_started(heartbeat_stop)
            return 0
        lease.start_renewing(renewer_stop)

    bus = build_bus()
    start_consumers(bus)

    def full_scan():
        scan_all_namespaces(lambda: scan_all_plans(bus), bus)

    def light_scan():
        scan_all_namespaces(
            lambda: watchers.light_pass(bus), bus, scan_other=watchers.light_pass
        )

    scan_fn = scan_cadence.build_scan_fn(full_scan, light_scan)

    # Clamp the scheduler process's per-call model budget BEFORE the lazy
    # import below: once advance_all_plans is in scope the first tick's
    # stacked model calls can run, and the clamp must already be in effect
    # (fail-closed semantics unchanged - a clamped-out call raises exactly
    # the RuntimeError complete() raises today).
    _apply_scheduler_role_call_clamp()

    # Resolved at call time (not at module load) so tests patching
    # ``pipeline.server.advance_all_plans`` land on this call site.
    from .server import advance_all_plans  # type: ignore[attr-defined]  # noqa: I001  -- injected into server globals; must stay first
    from .advance_runtime import build_runtime
    from .scheduler_namespaces import advance_all_namespaces
    advance = advance_all_plans if advance_fn is None else advance_fn
    tick_fn, stop_runtime = build_runtime(
        bus, lambda: advance_all_namespaces(advance)
    )

    daemon = SchedulerDaemon(
        reconcile_fn=tick_fn,
        scan_fn=scan_fn,
        bus=bus,
        interval_s=interval_s,
        health_path=health_path,
        lease=lease,
    )
    daemon.run_forever(stop_event)
    if lease is not None:
        renewer_stop.set()
        lease.release()
    _set_if_started(heartbeat_stop)
    stop_runtime()
    stop_consumers()
    return 0


def _set_if_started(stop: threading.Event | None) -> None:
    # The lease is left to expire, not released: a sibling process may still run.
    if stop is not None:
        stop.set()


if __name__ == "__main__":
    sys.exit(run_daemon())
