"""Instance heartbeat lease, and the judgement that another instance has died.

Every process of one pipeline instance runs a heartbeat on the shared lease
store. One of them holds ``instance/<id>`` at any time, and the others keep
trying, so the instance stays visible while any of its processes is alive.

``InstanceWatch.is_dead`` is the other side. It answers True only once the
lease has been absent for ``GRACE_FACTOR`` times the TTL. The grace covers the
hand-over gap between two processes of one instance and a slow renew. Every
doubt answers False, because a wrong True would let another instance take over
work that is still running.

``pipeline/process_liveness.py`` reads the judgement, so a recorded pid of a
dead instance counts as gone. Resuming that instance's work is a separate step.
"""

from __future__ import annotations

import logging
import os
import re
import socket
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from typing import TypeGuard

from pipeline import instance as instance_identity
from pipeline import leases

logger = logging.getLogger(__name__)

ENV_VAR = "PIPELINE_INSTANCE_HEARTBEAT_TTL_S"
DEFAULT_TTL_S = 30
MIN_TTL_S = 10
MAX_TTL_S = 300
GRACE_FACTOR = 3
MAX_TRACKED_ABSENCES = 1024

_LEASE_PREFIX = "instance/"
_INSTANCE_RE = re.compile(r"[a-z0-9][a-z0-9-]{7,63}")
# Up to three digits, so the value can never overflow int() before the bounds check.
_TTL_RE = re.compile(r"[0-9]{1,3}")

_cache_lock = threading.Lock()
_cached: tuple[InstanceHeartbeat | None, InstanceWatch] | None = None
_start_lock = threading.Lock()
_start_attempted = False
_started_stop: threading.Event | None = None


def lease_name(instance: str) -> str:
    """Return the lease name for ``instance``, or raise ValueError naming the parameter."""
    if not isinstance(instance, str) or _INSTANCE_RE.fullmatch(instance) is None:
        raise ValueError(
            "instance must be 8 to 64 lowercase letters, digits or hyphens, "
            "starting with a letter or digit"
        )
    return _LEASE_PREFIX + instance


def ttl_from_env() -> int:
    """Return the heartbeat TTL in seconds, or raise ValueError naming the setting.

    Unset means the default. Anything that is not a plain run of digits within
    ``MIN_TTL_S`` to ``MAX_TTL_S`` is refused, never rounded or clamped.
    """
    raw = os.environ.get(ENV_VAR)
    if raw is None:
        return DEFAULT_TTL_S
    if _TTL_RE.fullmatch(raw) is None or not MIN_TTL_S <= int(raw) <= MAX_TTL_S:
        raise ValueError(f"{ENV_VAR} must be an integer from {MIN_TTL_S} to {MAX_TTL_S}")
    return int(raw)


class InstanceHeartbeat:
    """Holds ``instance/<id>`` for this process while the store lets it.

    ``beat()`` never raises. A store failure returns False, so the holder is
    only ever believed while the store has just confirmed it.
    """

    def __init__(
        self,
        store: leases.LeaseStore,
        instance: str,
        owner: str,
        ttl_s: int,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._name = lease_name(instance)
        self._owner = owner
        self._ttl_s = ttl_s
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._lease: leases.Lease | None = None

    def beat(self) -> bool:
        """Renew the held lease, or try to acquire it. True when this process holds it after the call."""
        with self._lock:
            if self._lease is not None:
                try:
                    renewed = self._store.renew(self._lease, self._ttl_s)
                except Exception as exc:  # noqa: BLE001 - a store failure must not stop the heartbeat loop
                    _log_failure("renew", exc)
                    return False
                if renewed is not None:
                    self._lease = renewed
                    return True
                self._lease = None
            try:
                self._lease = self._store.acquire(self._name, self._owner, self._ttl_s)
            except Exception as exc:  # noqa: BLE001 - a store failure must not stop the heartbeat loop
                _log_failure("acquire", exc)
                return False
            return self._lease is not None

    @property
    def ttl_s(self) -> int:
        return self._ttl_s

    def start(self, stop_event: threading.Event) -> threading.Thread:
        """Beat now, then every ``ttl_s / 3`` on a daemon thread until ``stop_event`` is set.

        There is no release on stop: sibling processes of this instance may still
        run, so the lease is left to expire.
        """
        interval = self._ttl_s / 3
        self.beat()

        def _beat_until_stopped() -> None:
            while not stop_event.wait(interval):
                self.beat()

        thread = threading.Thread(
            target=_beat_until_stopped, name="instance-heartbeat", daemon=True
        )
        thread.start()
        return thread


class InstanceWatch:
    """Judges another instance dead only after its lease has been absent for the whole grace.

    The grace is ``GRACE_FACTOR * ttl_s`` seconds of this process's monotonic
    clock, counted from the first None read in an unbroken run. A lease read
    clears the mark. A failed read also clears it, so the run must be unbroken.

    The first True for an instance logs one WARNING. It is not logged again
    while the instance stays dead, and it is logged again only after the lease
    has been read again and judged dead a second time.
    """

    def __init__(
        self,
        store: leases.LeaseStore,
        ttl_s: int,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._grace_s = GRACE_FACTOR * ttl_s
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._absent_since: OrderedDict[str, float] = OrderedDict()
        self._judged_dead: OrderedDict[str, None] = OrderedDict()

    @property
    def grace_s(self) -> int:
        """The grace this watch applies before judging an instance dead, in seconds."""
        return self._grace_s

    def is_dead(self, instance: object) -> bool:
        """True only when ``instance`` is another instance whose lease has been absent for the grace."""
        try:
            return self._judge(instance)
        except Exception as exc:  # noqa: BLE001 - the judgement must never raise; a doubt answers False
            _log_failure("judge", exc)
            return False

    def _judge(self, instance: object) -> bool:
        if self._store.shared is not True:
            return False
        if not _is_another_instance(instance):
            return False
        with self._lock:
            return self._read_and_judge(instance, lease_name(instance))

    def _read_and_judge(self, instance: str, name: str) -> bool:
        try:
            lease = self._store.read(name)
        except Exception as exc:  # noqa: BLE001 - a failed read is a doubt, so the absent run restarts
            _log_failure("read", exc)
            self._absent_since.pop(instance, None)
            return False
        now = self._monotonic()
        if lease is not None:
            self._absent_since.pop(instance, None)
            self._judged_dead.pop(instance, None)
            return False
        since = self._absent_since.get(instance)
        if since is None:
            self._remember_absence(instance, now)
            return False
        if now - since < self._grace_s:
            return False
        self._remember_dead(instance)
        return True

    def _remember_absence(self, instance: str, now: float) -> None:
        self._absent_since[instance] = now
        if len(self._absent_since) > MAX_TRACKED_ABSENCES:
            self._absent_since.popitem(last=False)

    def _remember_dead(self, instance: str) -> None:
        if instance in self._judged_dead:
            return
        self._judged_dead[instance] = None
        if len(self._judged_dead) > MAX_TRACKED_ABSENCES:
            self._judged_dead.popitem(last=False)
        # The instance id is the only field: owners and store detail never reach a log.
        logger.warning(
            "instance judged dead; its recorded processes are treated as gone",
            extra={"instance": instance},
        )


def _is_another_instance(instance: object) -> TypeGuard[str]:
    return (
        isinstance(instance, str)
        and _INSTANCE_RE.fullmatch(instance) is not None
        and not instance_identity.is_this_instance(instance)
    )


def _owner_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:12]}"


def _log_failure(operation: str, exc: BaseException) -> None:
    # Operation and error type only: owners and store messages never reach a log.
    logger.warning(
        "instance lease store call failed",
        extra={"operation": operation, "exception_type": type(exc).__name__},
    )


def heartbeat() -> InstanceHeartbeat | None:
    """This process's heartbeat, or None when the lease store is not shared."""
    return _built()[0]


def watch() -> InstanceWatch:
    """This process's watch on the other instances."""
    return _built()[1]


def grace_seconds() -> int:
    """The grace the current watch applies, in seconds; never raises.

    A caller that is refused because another instance may still run an agent
    tells its own caller to wait this long. When the watch cannot be built the
    answer is the grace of the default TTL.
    """
    try:
        return watch().grace_s
    except Exception as exc:  # noqa: BLE001 - a retry hint must never break the refusal it accompanies
        _log_failure("grace", exc)
        return GRACE_FACTOR * DEFAULT_TTL_S


def start_for_process() -> threading.Event | None:
    """Start this process's heartbeat once, and return the event that stops it.

    None means nothing runs: the store is not shared, or the heartbeat could
    not be built. A later call returns the same answer and starts nothing new,
    so a failure logs one WARNING. The process starts either way.
    """
    global _start_attempted, _started_stop
    with _start_lock:
        if _start_attempted:
            return _started_stop
        _start_attempted = True
        try:
            beat = heartbeat()
            if beat is None:
                return None
            stop = threading.Event()
            beat.start(stop)
        except Exception as exc:  # noqa: BLE001 - a process must still start when the heartbeat cannot
            logger.warning(
                "instance heartbeat not started; this instance may be judged dead by a peer",
                extra={"exception_type": type(exc).__name__},
            )
            return None
        _started_stop = stop
        logger.info("instance heartbeat started", extra={"ttl_s": beat.ttl_s})
        return stop


def _built() -> tuple[InstanceHeartbeat | None, InstanceWatch]:
    global _cached
    with _cache_lock:
        if _cached is None:
            _cached = _build()
        return _cached


def _build() -> tuple[InstanceHeartbeat | None, InstanceWatch]:
    store = leases.lease_store()
    ttl_s = ttl_from_env()
    beat = None
    if store.shared is True:
        beat = InstanceHeartbeat(store, instance_identity.instance_id(), _owner_id(), ttl_s)
    return beat, InstanceWatch(store, ttl_s)


def reset_for_tests() -> None:
    global _cached, _start_attempted, _started_stop
    with _cache_lock:
        _cached = None
    with _start_lock:
        _start_attempted = False
        _started_stop = None
