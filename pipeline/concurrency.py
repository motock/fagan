"""Concurrency helpers for the pipeline MCP server.

_count_in_progress_agents / _reap_zombie_in_progress_stories manage the
MAX_CONCURRENT_AGENTS slot accounting across all plans. _plan_lock is the
flock-based per-plan mutation lock. _heavy_lock serializes heavy build/test
invocations. _is_heavy classifies a command as heavy.

_count_in_progress_agents / _is_heavy are patched via p.<name> by tests;
server call sites use bare names -> re-export -> patch lands. The lock files
themselves live under the host-local root and are opened by
pipeline/host_state.py (``FileHostState.plan_lock`` / ``heavy_lock``), which
resolves that root at call time. A module-load copy of the root would freeze
the real ~/.claude/plans path into every test run, so _plan_lock flocked the
REAL plans directory even in a test that redirected the root to a tmp_path,
and any live process holding a lock there (e.g. a long-running MCP server)
made dispatch silently return skipped:"locked" and mint nothing (root cause
of the W4L-02 test_w4l_dispatch_correlation failures).
"""

import fcntl
import logging
import math
import os
import threading
import time
from contextlib import contextmanager

from . import bound_records, leases, plan_lease, process_liveness
from .host_state import build_host_state

# Same convention as the rest of the package (pipeline/advance_pool.py,
# pipeline/service.py, ...): module logger named after the module, structured
# fields via ``extra=``. Plan-lock records carry ONLY a plan name and timing
# scalars — never story keys, summaries, paths or environment values.
logger = logging.getLogger(__name__)

# Reload-stability guard: modules import _ServerRef BY VALUE at import time
# (pipeline/wedge_io.py: ``from .concurrency import _ServerRef``), and
# importlib.reload(pipeline.concurrency) re-executes the class statement
# below, which would mint a NEW class object and break the identity
# wedge_io._ServerRef is concurrency._ServerRef that
# tests/unit/test_wedge_scan.py pins. The reload tests in
# tests/unit/test_released_plan_lock.py reload this module for env
# isolation, so capture the pre-reload class here and restore it after the
# class body re-executes (reload() does not clear the module dict, so the
# name is still bound to the original object at this point).
_pre_reload_server_ref = globals().get("_ServerRef")


class _ServerRef:
    """Delegates to the *current* ``pipeline.server`` binding for a name.

    Mirrors the ``_ServerRef`` pattern already used by ``pipeline/store.py``
    and ``pipeline/service.py``: server-sourced names are read as bare module
    globals, and they must be read from the live ``pipeline.server`` value at
    call time so ``monkeypatch.setattr(pipeline.server, "_store", ...)`` lands.
    """

    def __init__(self, name: str):
        self._name = name

    def _value(self):
        from . import server as _server
        return getattr(_server, self._name)

    def __getattr__(self, attr: str):
        return getattr(self._value(), attr)

    def __call__(self, *args, **kwargs):
        return self._value()(*args, **kwargs)

    def __truediv__(self, other):
        return self._value() / other


if _pre_reload_server_ref is not None:
    # Restore the original class object so by-value importers keep their
    # identity across reloads (see the comment above the capture).
    _ServerRef = _pre_reload_server_ref  # type: ignore[misc]  # reload restores the original class object
del _pre_reload_server_ref

# Same live-binding rule as above: the record store is read from the server
# module at call time so monkeypatching the server's store lands.
_store = _ServerRef("_store")


def _host_state():
    """The host-local state that owns the lock files (see pipeline/host_state.py)."""
    return build_host_state()


def _has_live_test_author_phase(story: dict) -> bool:
    """True when ``story`` holds a detached test-author phase whose process is
    alive. Such a story still has a local model loaded, so it occupies a
    concurrency slot although its status is not ``in_progress``. Malformed
    phase values (non-dict, missing/non-int/bool/non-positive pid) are ignored.
    A phase another instance recorded counts while the lease store is shared.
    """
    phase = story.get("test_author_phase")
    pid = phase.get("pid") if isinstance(phase, dict) else None
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    instance = phase.get("instance") if isinstance(phase, dict) else None
    if process_liveness.may_signal(instance):
        return _pid_exists(pid)
    return process_liveness.owner_state(pid, instance) is not process_liveness.Owner.GONE


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _count_in_progress_agents() -> int:
    """Count *actually running* dispatched agents (status in_progress with a
    live pid) across every plan's manifest, not just one plan — the usage
    window MAX_CONCURRENT_AGENTS protects is shared across all plans running
    in this session.

    Checks each pid is still alive rather than trusting the status field: a
    story can be stuck at in_progress with a pid whose process already
    exited (e.g. a plan whose own advance_pipeline tick never ran again to
    notice, or a zombie left by a crashed agent) - left uncorrected, that
    permanently consumes a concurrency slot for every other plan forever.

    Skips dead-pid stories rather than reaping them here so this function
    remains a pure read for callers that size dispatch slots. The reap
    itself runs separately in _reap_zombie_in_progress_stories (called from
    advance_all_plans before any per-plan tick), so a dead-pid story in one
    plan doesn't get clobbered before another plan's check_story_status
    has a chance to grade it.
    """
    count = 0
    for manifest in bound_records.get_manifests(_store).values():
        for story in manifest.get("stories", {}).values():
            if _has_live_test_author_phase(story):
                count += 1
                continue
            if story.get("status") != "in_progress" or "pid" not in story:
                continue
            if _agent_is_gone(story):
                continue
            count += 1
    return count


def _agent_is_gone(story: dict) -> bool:
    """True when the story's recorded agent pid is not running on the instance that owns it."""
    state = process_liveness.owner_state(story["pid"], story.get("pid_instance"))
    return state is process_liveness.Owner.GONE


def _reap_zombie_in_progress_stories() -> int:
    """In-place reap of in_progress stories whose pid has exited, so they
    stop consuming a MAX_CONCURRENT_AGENTS slot forever.

    Sets status → todo and drops pid. Returns the number reaped. Idempotent:
    a manifest already free of zombies is rewritten only if at least one
    reap happened (avoids touching mtime on every tick).

    Called from advance_all_plans before the per-plan advance_pipeline tick,
    so a freshly crashed agent from plan X doesn't block dispatch sizing
    for plan Y on the same scheduler tick. Per-plan advance_pipeline callers
    (e.g. tests, MCP `advance` tool) don't go through here, so a zombie in
    one plan doesn't get clobbered before another plan's check_story_status
    has a chance to grade it on the same tick.

    Without this, observed 2026-06-28: two audio-bugfixes stories with dead
    pids held 2 of 3 concurrency slots for ~19h, blocking all e2e dispatch.
    """
    reaped = 0
    for plan_name in bound_records.list_plans(_store):
        with _store.transaction(plan_name) as acquired:
            if not acquired:
                # Another writer holds this plan: skip it rather than racing
                # its read-modify-write (the lost-update race this replaces).
                # The reaper runs on every scheduler tick, so the plan is
                # reaped next tick. Log the plan name only — never story
                # keys, pids, paths or counts.
                logger.debug(
                    "zombie reap skipped: plan lock busy",
                    extra={"plan": plan_name},
                )
                continue
            manifest = bound_records.get_manifest(_store, plan_name)
            if manifest is None:
                # Missing or corrupt: never write over it.
                raise FileNotFoundError("manifest not found")
            changed = False
            for story in manifest.get("stories", {}).values():
                if story.get("status") != "in_progress" or "pid" not in story:
                    continue
                # Running, or recorded by another instance: leave the story alone.
                if not _agent_is_gone(story):
                    continue
                # Agent exited but no one updated the manifest: reap so the
                # slot frees up and the story becomes dispatchable on the next
                # tick. Setting status back to todo is the correct recovery —
                # the work is unfinished and needs another agent pass; we
                # don't have signal that it's the model's fault vs a harness
                # crash, so don't penalize it with 'failed'.
                story["status"] = "todo"
                story.pop("pid", None)
                story.pop("pid_instance", None)
                changed = True
                reaped += 1
            if changed:
                bound_records.put_manifest(_store, plan_name, manifest)
    return reaped


@contextmanager
def _plan_lock(plan_name: str, wait_seconds: float = 0.0):
    """Bounded-wait wrapper around :func:`_plan_lock_once`.

    ``wait_seconds=0`` (the default, used by every scheduler-internal caller)
    is byte-identical to the historical behaviour: exactly one attempt, no
    sleeping, ``False`` on contention. With a positive budget the first
    attempt still happens immediately, then the attempt is retried every
    ``PLAN_LOCK_RETRY_INTERVAL_SECONDS`` until the deadline passes.

    Deadline and backoff live in locals: nothing survives the call, so the
    next caller never inherits an expired deadline (which would fail on a
    free lock) or a stale budget. A waiter holds no other plan lock while it
    sleeps — ``_plan_lock_once`` closes its own fd on every failed attempt.
    """
    if wait_seconds < 0 or not math.isfinite(wait_seconds):
        wait_seconds = 0.0
    deadline = time.monotonic() + wait_seconds
    while True:
        with _plan_lock_once(plan_name) as acquired:
            if acquired:
                yield True
                return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            yield False
            return
        time.sleep(min(PLAN_LOCK_RETRY_INTERVAL_SECONDS, remaining))


@contextmanager
def _plan_lock_once(plan_name: str):
    """Exclusive, non-blocking lock scoped to one plan's mutations.

    Used by every tool that mutates the manifest or the worktree
    (advance_pipeline, _set_plan_paused, dispatch_story, interrupt_story).
    The lock is `flock`-based, so it serializes across MCP server processes
    too - two Claude sessions with two MCP server PIDs calling
    dispatch_story on the same story in the same window both want to write
    to the same manifest and create the same worktree, and without this
    guard the second one treats the first's half-built worktree as
    resumable and spawns a second agent into the same directory. Multiple
    agents fighting over one worktree's git state is what produces the
    repeated zero-output agent deaths, not per-story flakiness.

    Reentrant within a single thread: advance_pipeline acquires this lock
    for its whole tick and then calls dispatch_story / interrupt_story,
    which each re-acquire it. flock locks are held per open-file-description
    (a fresh os.open makes a new description), so a nested exclusive flock
    on the same file fails with BlockingIOError *even within the same
    process* — without reentrance the nested call would return
    skipped:"locked" and advance_pipeline would falsely count it as
    dispatched/interrupted while doing nothing. The per-thread held-set
    lets the nested call proceed without re-flocking; cross-thread and
    cross-process serialization is still enforced by flock itself.

    Yields whether the lock was acquired; the caller must check it and skip
    all work if not - this never blocks waiting for the lock.
    """
    held = _held_plan_locks()
    if plan_name in held:
        # Same thread already holds the flock for this plan (nested call
        # from within an advance_pipeline tick). Don't re-flock — a second
        # exclusive flock on a new fd would fail.
        yield True
        return
    with _host_state().plan_lock(plan_name) as attempt:
        fd = attempt.fd
        acquired = attempt.acquired
        if not acquired and _contended_in_process(plan_name):
            # The flock is held by another thread of THIS process, which may
            # be about to open a _released_plan_lock window around a slow
            # phase. Retry briefly instead of failing on the first try: the
            # contender's os.open/flock can land in the window between the
            # holder starting that thread and opening the window, and a
            # first-try BlockingIOError there is a scheduling artifact, not
            # a real "the lock is busy" answer. Cross-process contention
            # never reaches this branch, so skipped:"locked" semantics for
            # other processes are unchanged.
            grace_end = time.monotonic() + _PLAN_LOCK_CONTENTION_GRACE_SECONDS
            while not acquired and time.monotonic() < grace_end:
                time.sleep(0.005)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except BlockingIOError:
                    pass
        lease: leases.Lease | None = None
        if acquired:
            acquired, lease = _take_plan_lease(plan_name)
            if not acquired:
                # No store lease, no hold: drop the flock so the else branch
                # reports contention exactly as a failed flock does.
                fcntl.flock(fd, fcntl.LOCK_UN)
        if acquired:
            held.add(plan_name)
            _held_plan_lock_fds()[plan_name] = fd
            if lease is not None:
                _held_plan_leases()[plan_name] = lease
            with _process_plan_holders_lock:
                _process_plan_holders.add(plan_name)
            # Start the hold clock only on a REAL flock (never on the
            # reentrant fast path above, and never on a failed acquire — a
            # timestamp left behind by a failure would make the next
            # successful hold report the failure's start time). A REAL flock
            # taken while this thread already has an entry for the plan (the
            # _released_plan_lock window case: advance_pipeline drops the
            # flock around dispatch_story, which then re-flocks directly via
            # _plan_lock in _dispatch_story_impl) must NOT overwrite the
            # outer hold's start or its accumulated released_seconds — it only
            # raises the depth, so the outer release still owns the record.
            _start_plan_lock_hold(plan_name)
        else:
            # Exactly one record per failed attempt; no timing entry, no
            # release record. cross_process comes from the process-wide
            # holder registry, not the thread-local held set: another thread
            # of THIS process holding the flock is not cross-process.
            logger.info(
                "plan lock contended",
                extra={
                    "plan": plan_name,
                    "cross_process": not _contended_in_process(plan_name),
                },
            )
        try:
            yield acquired
        finally:
            if acquired:
                held.discard(plan_name)
                _held_plan_lock_fds().pop(plan_name, None)
                with _process_plan_holders_lock:
                    _process_plan_holders.discard(plan_name)
                # The lease goes before the flock: no other thread may see the
                # flock free while this hold's lease is still in the store.
                lease = _held_plan_leases().pop(plan_name, None)
                if lease is not None:
                    plan_lease.release(plan_name, lease)
                fcntl.flock(fd, fcntl.LOCK_UN)
                _finish_plan_lock_hold(plan_name)


def _take_plan_lease(plan_name: str) -> tuple[bool, leases.Lease | None]:
    """Take the store lease that goes with a real flock hold.

    Returns ``(acquired, lease)``. A host-local store takes no lease and
    returns ``(True, None)``. A refused or unavailable lease returns
    ``(False, None)``: the caller must drop the flock it holds, because the
    plan is not held across hosts. Fail closed on every path.
    """
    try:
        if not plan_lease.active():
            return True, None
    except leases.LeaseError as exc:
        logger.error(
            "plan lease store unavailable", extra={"error_type": type(exc).__name__}
        )
        return False, None
    lease = plan_lease.acquire(plan_name)
    return lease is not None, lease


_plan_lock_state = threading.local()

# Process-wide registry of plans whose flock SOME thread of this process
# currently holds (or is holding a _released_plan_lock window open for).
# _plan_lock's contended path uses it to tell intra-process contention apart
# from cross-process contention: within one process the holder may be about
# to drop the flock via _released_plan_lock, so a brief retry is warranted;
# across processes another process owns the lock and failing fast
# (skipped:"locked") is the contract that keeps dispatch from hanging on a
# live MCP server (the W4L-02 root cause).
_process_plan_holders: set[str] = set()
_process_plan_holders_lock = threading.Lock()

# How long a contended _plan_lock keeps retrying when the contention is with
# a lock this process holds. Long enough to bridge the scheduler latency
# between a contender thread starting and the holder's _released_plan_lock
# window opening (observed ~1-10ms under pytest-xdist load), short enough
# that a genuinely held intra-process lock still fails fast.
_PLAN_LOCK_CONTENTION_GRACE_SECONDS = 0.05

# How long an OPERATOR command (patch_story, set_story_status, interrupt_story,
# approve_plan, reject_plan, patch_plan) keeps retrying for the plan lock
# before answering skipped:"locked". The scheduler's own ticks never wait:
# they pass wait_seconds=0 and keep today's fail-fast behaviour. Read from the
# environment on EVERY call — never cached at import time — so an operator can
# flip it between commands (and tests can vary it without a reload).
COMMAND_LOCK_WAIT_ENV_VAR = "PIPELINE_COMMAND_LOCK_WAIT_SECONDS"
DEFAULT_COMMAND_LOCK_WAIT_SECONDS = 30.0
MAX_COMMAND_LOCK_WAIT_SECONDS = 120.0
# Retry cadence while a waiter is inside its bounded wait. 30s of waiting is
# 600 attempts; each failed attempt closes its own fd on the way out.
# Each failed attempt also logs one INFO "plan lock contended" record, so a
# full 30s wait can emit a few hundred of them; logging only the first failure
# per wait is a known follow-up.
PLAN_LOCK_RETRY_INTERVAL_SECONDS = 0.05


def command_lock_wait_seconds() -> float:
    """Resolve how long an operator command should wait for the plan lock.

    ``0`` disables waiting entirely. Anything malformed, negative or
    non-finite (``float("nan")`` would make every deadline comparison False and
    hang the retry loop forever) falls back to the default; anything above the
    cap is clamped. The environment is re-read per call on purpose.
    """
    raw = os.environ.get(COMMAND_LOCK_WAIT_ENV_VAR)
    if raw is None:
        return DEFAULT_COMMAND_LOCK_WAIT_SECONDS
    try:
        wait_seconds = float(raw.strip())
    except (TypeError, ValueError):
        return DEFAULT_COMMAND_LOCK_WAIT_SECONDS
    if not math.isfinite(wait_seconds) or wait_seconds < 0:
        return DEFAULT_COMMAND_LOCK_WAIT_SECONDS
    if wait_seconds == 0:
        return 0.0
    return min(wait_seconds, MAX_COMMAND_LOCK_WAIT_SECONDS)


def _contended_in_process(plan_name: str) -> bool:
    """True iff some thread of THIS process currently holds (or is releasing
    and about to re-acquire) the plan flock — i.e. the contention is
    intra-process, not from another process."""
    with _process_plan_holders_lock:
        return plan_name in _process_plan_holders


def _held_plan_locks() -> set[str]:
    """Per-thread set of plan names whose flock this thread currently holds,
    for _plan_lock reentrance. threading.local keeps each thread's view
    independent, so thread A holding a plan does not let thread B bypass the
    flock — B's set is empty, so it hits the real flock and serializes."""
    held = getattr(_plan_lock_state, "held", None)
    if held is None:
        held = set()
        _plan_lock_state.held = held
    return held


def _held_plan_lock_fds() -> dict[str, int]:
    """Per-thread map of plan name -> the fd whose open-file-description
    carries this thread's flock, parallel to _held_plan_locks().

    _released_plan_lock needs the actual fd to drop and re-take the REAL
    flock (LOCK_UN / LOCK_EX on the same open-file-description): discarding
    only the name would leave the flock held, and opening a fresh fd here
    would target a different description, so the release would be invisible
    to other threads and processes. The fd stays owned by the _plan_lock
    call that opened it — it is recorded here at acquire and removed at that
    call's release, and _plan_lock's own finally still closes it exactly
    once, so a release/re-acquire cycle leaks no descriptor.
    """
    fds = getattr(_plan_lock_state, "fds", None)
    if fds is None:
        fds = {}
        _plan_lock_state.fds = fds
    return fds


def _held_plan_leases() -> dict[str, leases.Lease]:
    """Per-thread map of plan name -> the store lease taken with this thread's
    flock, parallel to _held_plan_lock_fds().

    A lease is recorded only when a store lease was taken (a shared store), and
    it is released by the same thread that holds the flock. Keeping it
    per-thread means a release can only ever drop this thread's own lease, never
    a lease another thread of this process holds for the same plan.
    """
    leases_by_plan = getattr(_plan_lock_state, "leases", None)
    if leases_by_plan is None:
        leases_by_plan = {}
        _plan_lock_state.leases = leases_by_plan
    return leases_by_plan


def _plan_lock_timings() -> dict[str, dict]:
    """Per-thread hold accounting for _plan_lock, keyed by plan name.

    One entry per OUTERMOST real flock this thread holds: ``started`` (a
    ``time.monotonic()`` stamp taken at acquire), ``released_seconds`` (total
    time spent inside _released_plan_lock windows for that hold),
    ``released_windows`` (how many such windows were opened) and ``depth``
    (how many real flocks this thread has live for the plan right now). Never
    created on the reentrant fast path or on a failed acquire, and popped when
    the outermost real flock is released, so a later hold cannot inherit a
    stale start.

    ``depth`` exists because a real flock can be re-taken for the same plan
    while this thread already holds the outer one: _released_plan_lock drops
    the flock around a slow phase, so a body that re-enters _plan_lock (e.g.
    advance_pipeline -> dispatch_story -> _plan_lock, taken directly in
    _dispatch_story_impl) takes a genuine second flock instead of hitting the
    reentrant fast path. That inner hold must not reset ``started`` or wipe
    ``released_seconds`` — otherwise the outer, genuinely long hold would be
    credited with only the inner span and then lose its entry entirely to the
    inner release, emitting no record at all.
    """
    timings = getattr(_plan_lock_state, "timings", None)
    if timings is None:
        timings = {}
        _plan_lock_state.timings = timings
    return timings


def _start_plan_lock_hold(plan_name: str) -> None:
    """Open (or deepen) this thread's hold accounting for ``plan_name``.

    Only the outermost real flock starts the clock: a real flock taken while
    an entry already exists (the released-window case above) just increments
    ``depth``, leaving ``started``, ``released_seconds`` and
    ``released_windows`` untouched so the outer hold keeps its full span.
    """
    timings = _plan_lock_timings()
    entry = timings.get(plan_name)
    if entry is None:
        timings[plan_name] = {
            "started": time.monotonic(),
            "released_seconds": 0.0,
            "released_windows": 0,
            "depth": 1,
        }
        return
    entry["depth"] = entry.get("depth", 1) + 1


def _finish_plan_lock_hold(plan_name: str) -> None:
    """Close this thread's hold accounting for ``plan_name``.

    An inner real flock (``depth`` > 1) only decrements the depth: it must not
    log a release record, and must not pop the entry the outer hold still
    needs. Only the outermost release logs and pops.
    """
    entry = _plan_lock_timings().get(plan_name)
    if entry is None:
        return
    depth = entry.get("depth", 1)
    if depth > 1:
        entry["depth"] = depth - 1
        return
    _log_plan_lock_release(plan_name)


def _plan_lock_slow_seconds() -> float:
    """Hold threshold above which a release is also logged at INFO.

    Read at call time (never at import) from
    PIPELINE_PLAN_LOCK_SLOW_SECONDS; default 5. A missing, malformed or
    non-positive value degrades to the default instead of raising — a broken
    env var must not take down a tick, and a zero/negative threshold would
    make every hold "slow". NaN and infinity are rejected too (both pass a
    bare ``<= 0`` test, and either would silently disable the slow record:
    every comparison against NaN is False, and nothing but an infinite hold
    reaches inf). float() so a fractional value like "0.01" is honoured.
    """
    raw = os.environ.get("PIPELINE_PLAN_LOCK_SLOW_SECONDS")
    if raw is None:
        return 5.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 5.0
    if not math.isfinite(value) or value <= 0:
        return 5.0
    return value


def _log_plan_lock_release(plan_name: str) -> None:
    """Emit the one DEBUG release record (plus INFO when the net hold is slow).

    Net hold is ``held - released``: time spent inside _released_plan_lock
    windows was not exclusivity the caller paid for, so it must not count
    toward the slow threshold. The unrounded figures are compared, and the
    entry is popped so the next hold starts from a fresh timestamp.
    """
    entry = _plan_lock_timings().pop(plan_name, None)
    if entry is None:
        return
    held = time.monotonic() - entry["started"]
    released = entry["released_seconds"]
    payload = {
        "plan": plan_name,
        "held_seconds": round(held, 3),
        "released_windows": entry["released_windows"],
        "released_seconds": round(released, 3),
    }
    logger.debug("plan lock released", extra=payload)
    if held - released >= _plan_lock_slow_seconds():
        logger.info("plan lock released", extra=payload)


class PlanLockReacquireTimeout(RuntimeError):
    """Raised when a _released_plan_lock exit cannot re-acquire the plan
    flock within PIPELINE_PLAN_LOCK_REACQUIRE_TIMEOUT_SECONDS.

    Deliberately a hard failure rather than a silent continue: the caller is
    in the middle of an advance_pipeline tick and every subsequent manifest
    mutation it makes would race whichever other thread/process took the
    flock during the released window. Failing open here would corrupt the
    plan; raising lets the tick abort with a clear cause instead.
    """


def _plan_reacquire_timeout() -> float:
    """Bounded blocking re-acquire timeout, in seconds.

    Read at call time (never at import) from
    PIPELINE_PLAN_LOCK_REACQUIRE_TIMEOUT_SECONDS; default 300. A missing or
    malformed value degrades to the default instead of raising — a broken
    env var must not take down the tick, and float() (not int()) so a
    fractional value like "0.2" is honoured rather than degrading to the
    long default.
    """
    raw = os.environ.get("PIPELINE_PLAN_LOCK_REACQUIRE_TIMEOUT_SECONDS")
    if raw is None:
        return 300.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 300.0


@contextmanager
def _released_plan_lock(plan_name: str):
    """Temporarily release this thread's plan flock, then re-acquire it.

    advance_pipeline holds the per-plan flock for its whole tick, including
    multi-minute synchronous model calls. This primitive lets a caller drop
    that lock around such a phase so another thread or process (a second MCP
    server, an operator's approve_merge) can take it, then take it back
    before the tick continues.

    Semantics:
      - If this thread does not currently hold the plan (per
        _held_plan_locks), this is a silent no-op: the body runs, nothing is
        opened, flocked, or recorded, and exit does nothing. Releasing a
        lock you do not hold must never be an error and must never mint a
        phantom held-set entry.
      - Otherwise the real flock is released (LOCK_UN on the same fd
        _plan_lock is holding — another thread AND another process can
        acquire it while the body runs) and the plan is removed from the
        held set for the duration of the body.
      - On exit the flock is re-acquired on the same fd, BLOCKING, bounded
        by _plan_reacquire_timeout(). On timeout PlanLockReacquireTimeout is
        raised and the held-set entry stays absent — the thread must not
        claim a lock it does not own, and must not continue without it.
      - A successful re-acquire restores the held-set entry so later nested
        _plan_lock calls in the same tick still see the plan as held.
      - The re-acquire lives in a finally, so an exception raised by the
        body still re-acquires the lock before propagating.

    No new fd is opened here: the release and the re-acquire both act on the
    fd recorded by the enclosing _plan_lock, which the host state closes when
    that hold exits — so a release/re-acquire cycle leaks no descriptor and the
    outer exit still releases the flock for real.
    """
    held = _held_plan_locks()
    if plan_name not in held:
        # Not ours to release: silent no-op, and the finally below must do
        # nothing (fd is None) — re-acquiring anyway would flock a lock this
        # thread never held and insert a phantom held-set entry that no
        # _plan_lock finally would ever pop.
        yield
        return
    fd = _held_plan_lock_fds().pop(plan_name, None)
    if fd is None:
        # Defensive: the name is held but no fd is recorded (should not
        # happen — _plan_lock records both together). Treat as no-op rather
        # than guessing an fd.
        yield
        return
    # Pop the held-set entry BEFORE dropping the flock: the held set must
    # never claim a lock this thread has already released (fail-open).
    held.discard(plan_name)
    # The store lease goes before the flock: while the flock is still held no
    # other thread can reach the lease store for this plan, so none can be
    # refused a lease this hold is about to give up.
    lease = _held_plan_leases().pop(plan_name, None)
    if lease is not None:
        plan_lease.release(plan_name, lease)
    fcntl.flock(fd, fcntl.LOCK_UN)
    # Credit the window to this thread's hold: the DEBUG/INFO release record
    # subtracts it, so a slow phase inside the window does not make the hold
    # look slow. Recorded in the finally so a raising body still counts.
    opened = time.monotonic()
    try:
        yield
    finally:
        delta = time.monotonic() - opened
        # Credit the window to the OUTERMOST hold of this thread, i.e. the one
        # _finish_plan_lock_hold will log for. This runs before the blocking
        # re-acquire, and before any nested real flock can start, so the entry
        # at this point is always the outer hold's. Do not create an entry
        # here: if the outer hold already popped its entry there is nothing to
        # credit and nothing may be minted.
        entry = _plan_lock_timings().get(plan_name)
        if entry is not None:
            entry["released_seconds"] += delta
            entry["released_windows"] += 1
        # Bounded blocking re-acquire on the SAME fd: the open-file
        # description is ours, so this can never conflict with our own
        # lock — no self-deadlock. monotonic(), not time(): a wall-clock
        # deadline breaks if the system clock steps backwards mid-wait.
        deadline = time.monotonic() + _plan_reacquire_timeout()
        while True:
            reacquired, lease = _reacquire_plan_flock(fd, plan_name)
            if reacquired:
                break
            if time.monotonic() >= deadline:
                # Leave the held-set entry ABSENT on timeout: the
                # thread does not own the flock, and restoring the name
                # would make the next nested _plan_lock short-circuit
                # to True while someone else owns the real lock. Nothing is
                # stored for the lease either, so the outer exit releases none.
                raise PlanLockReacquireTimeout(
                    f"timed out re-acquiring the plan flock for "
                    f"'{plan_name}' after releasing it for "
                    f"_released_plan_lock "
                    f"({_plan_reacquire_timeout():g}s)"
                ) from None
            time.sleep(0.05)
        # Success: restore the held-set entry so nested _plan_lock calls in
        # the same tick still see the plan as held (and skip re-flocking).
        held.add(plan_name)
        _held_plan_lock_fds()[plan_name] = fd
        if lease is not None:
            _held_plan_leases()[plan_name] = lease


def _reacquire_plan_flock(fd: int, plan_name: str) -> tuple[bool, leases.Lease | None]:
    """One non-blocking try at the flock and the store lease, together.

    Returns ``(True, lease)`` (``lease`` is None on a host-local store) when
    both are held, and ``(False, None)`` with neither held when either is
    refused. The flock is dropped again when only the lease fails, so a waiting
    thread or process cannot see the plan as held by a hold that does not exist.
    """
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        return False, None
    lease_ok, lease = _take_plan_lease(plan_name)
    if lease_ok:
        return True, lease
    fcntl.flock(fd, fcntl.LOCK_UN)
    return False, None


@contextmanager
def _heavy_lock():
    """Serializes heavy build/test invocations across all local-agent
    dispatch paths.

    Three concurrent cold builds can push a 24GB M4 to its knees (observed
    in the post-PR #30 e2e rerun: 33GB total pressure, CPU saturated).
    Each worktree has its own target/ (or build/), so concurrent
    invocations don't share cache — they multiply memory pressure rather
    than amortizing it.

    Blocking acquire (LOCK_EX, not LOCK_EX | LOCK_NB) is the right call
    here: callers are already prepared to wait minutes for a build, and
    skipping entirely would just give the agent a false "build failed"
    error and waste more time. The queueing cost is invisible when the
    model is doing non-build work in the meantime.

    Held by every site that runs a heavy build/test:
      - check_story_status (orchestrator's post-dispatch grading)
      - local_agent.py / local_agent_oracle.py `bash` tool (model-invoked)
      - backend.py reviewer bash (reviewer-invoked)
    Decide what counts as heavy with `_is_heavy()`.
    """
    with _host_state().heavy_lock():
        yield


# Heavy build/test executables: these typically spend GB-seconds of memory
# running (linkers, type checkers, full compilers). Lock them across
# dispatchees so we never run more than one at a time, regardless of
# language. `make` is gated on a build/test target because make is also
# used for trivial scripts — we don't want to serialize `make clean`.
HEAVY_EXECUTABLES = frozenset({
    "cargo", "npm", "yarn", "pnpm", "npx",
    "mvn", "gradle", "./gradlew",
    "sbt", "bazel", "buck",
    "go", "rustc", "swift", "swiftc",
})


def _is_heavy(cmd: list[str]) -> bool:
    """True iff a subprocess command should acquire the heavy lock.

    Matched by argv[0] against a static list of build/test executables.
    No parsing of the command body — keep the check O(1) and language-
    agnostic. `make` is special-cased to only the well-known heavy
    targets (`test`/`build`/`check`/`all`/`ci`) because make is also
    used for trivial scripts where the lock would just add latency.
    """
    if not cmd:
        return False
    exe = cmd[0]
    if exe in HEAVY_EXECUTABLES:
        return True
    return bool(exe == "make" and len(cmd) > 1 and cmd[1] in ("test", "build", "check", "all", "ci"))


__all__ = [
    "HEAVY_EXECUTABLES",
    "PlanLockReacquireTimeout",
    "_count_in_progress_agents",
    "_heavy_lock",
    "_held_plan_lock_fds",
    "_held_plan_locks",
    "_is_heavy",
    "_plan_lock",
    "_plan_lock_state",
    "_plan_reacquire_timeout",
    "_reap_zombie_in_progress_stories",
    "_released_plan_lock",
]