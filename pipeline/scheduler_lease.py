"""Deployment-wide scheduler lease: one active scheduler, the rest stand by.

A scheduler process may only do scheduler work (scan, reconcile, drain, intake,
plan advancement, notifications) while it holds the ``scheduler`` lease in the
shared lease store. A process that cannot prove it holds the lease stands by.

This does NOT make a second instance safe for writes. Operator commands on
another instance still take the host-local plan flock. Liveness is judged by
instance and pid: a record from another instance is assumed running while the
lease store is shared, and nothing yet detects that such an instance has died,
so a second instance is still not safe to run. Both are later stories.
"""

from __future__ import annotations

import datetime as _dt
import logging
import os
import re
import socket
import threading
import time
import uuid
from collections.abc import Callable

from pipeline import leases
from pipeline.host_state import HostState

logger = logging.getLogger(__name__)

LEASE_NAME = "scheduler"
TTL_ENV = "PIPELINE_SCHEDULER_LEASE_TTL_SECONDS"
DEFAULT_TTL_SECONDS = 30
MIN_TTL_SECONDS = 10
MAX_TTL_SECONDS = 300

_TTL_RE = re.compile(r"[0-9]+")
_owner: str | None = None
_owner_lock = threading.Lock()


def ttl_from_env() -> int:
    """Return the lease TTL in seconds, or raise ValueError naming the setting.

    Unset means the default. Anything that is not a plain run of digits from
    ``MIN_TTL_SECONDS`` to ``MAX_TTL_SECONDS`` (empty, signed, fractional,
    non-numeric) is refused, never rounded or clamped.
    """
    raw = os.environ.get(TTL_ENV)
    if raw is None:
        return DEFAULT_TTL_SECONDS
    if (
        _TTL_RE.fullmatch(raw) is None
        or not MIN_TTL_SECONDS <= int(raw) <= MAX_TTL_SECONDS
    ):
        raise ValueError(
            f"{TTL_ENV} must be an integer from {MIN_TTL_SECONDS} to {MAX_TTL_SECONDS}"
        )
    return int(raw)


def owner_id() -> str:
    """Return this process's lease owner, built once and stable for its lifetime."""
    global _owner
    with _owner_lock:
        if _owner is None:
            _owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:12]}"
        return _owner


class SchedulerLease:
    """Holds the ``scheduler`` lease for this process, fail-closed on every path.

    ``held()`` is local: it reads only the monotonic deadline set by the last
    successful acquire or renew. The deadline is taken from before that call
    began and shortened by a safety margin, so this process stops believing it
    holds the lease before the store lets another owner take it.
    """

    def __init__(
        self,
        store: leases.LeaseStore,
        owner: str,
        ttl_s: float,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._owner = owner
        self._ttl_s = ttl_s
        self._monotonic = monotonic
        self._margin_s = ttl_s / 5
        self._lock = threading.Lock()
        self._lease: leases.Lease | None = None
        self._deadline: float | None = None

    @property
    def ttl_s(self) -> float:
        return self._ttl_s

    def try_acquire(self) -> bool:
        """Take the lease if it is free. A store failure counts as not acquired."""
        with self._lock:
            started = self._monotonic()
            try:
                lease = self._store.acquire(LEASE_NAME, self._owner, self._ttl_s)
            except Exception as exc:  # noqa: BLE001 - any store failure fails closed
                _log_failure("acquire", exc)
                return False
            if lease is None:
                return False
            self._lease = lease
            self._deadline = started + self._ttl_s - self._margin_s
            return True

    def renew(self) -> bool:
        """Extend the held lease. A failed renew never extends the deadline."""
        with self._lock:
            if self._lease is None:
                return False
            started = self._monotonic()
            try:
                renewed = self._store.renew(self._lease, self._ttl_s)
            except Exception as exc:  # noqa: BLE001 - any store failure fails closed
                _log_failure("renew", exc)
                return False
            if renewed is None:
                return False
            self._lease = renewed
            self._deadline = started + self._ttl_s - self._margin_s
            return True

    def held(self) -> bool:
        """True only while this process is inside its locally-known lease window."""
        deadline = self._deadline
        return deadline is not None and self._monotonic() < deadline

    def release(self) -> None:
        """Give the lease back. Stops believing it held even when the store fails."""
        with self._lock:
            lease = self._lease
            self._lease = None
            self._deadline = None
            if lease is None:
                return
            try:
                self._store.release(lease)
            except Exception as exc:  # noqa: BLE001 - release is best effort
                _log_failure("release", exc)

    def start_renewing(self, stop_event: threading.Event) -> threading.Thread:
        """Renew every ``ttl_s / 3`` on a daemon thread until ``stop_event`` is set."""
        interval = self._ttl_s / 3

        def _renew_until_stopped() -> None:
            while not stop_event.wait(interval):
                self.renew()

        thread = threading.Thread(
            target=_renew_until_stopped, name="scheduler-lease-renewer", daemon=True
        )
        thread.start()
        return thread


def _log_failure(operation: str, exc: BaseException) -> None:
    # Error type only: store messages and owner strings never reach a log.
    logger.warning("scheduler lease %s failed (%s)", operation, type(exc).__name__)


def _heartbeat_payload() -> dict[str, object]:
    return {
        "alive": True,
        "role": "standby",
        "heartbeat_ts": _dt.datetime.now(_dt.UTC).isoformat(),
    }


def stand_by(
    lease: SchedulerLease,
    host_state: HostState,
    stop_event: threading.Event,
    sleep: Callable[[float], object],
) -> bool:
    """Try to take the lease every ``ttl_s / 3`` until it is taken or ``stop_event`` is set.

    While waiting, the health file is rewritten with a fresh heartbeat and
    ``role: standby`` so the health probes stay green on a standby. Returns True
    once the lease is acquired and False when stopped first. Does no scheduler
    work itself.
    """
    interval = lease.ttl_s / 3
    logger.info("scheduler: standing by")
    while not stop_event.is_set():
        if lease.try_acquire():
            logger.info("scheduler: active")
            return True
        try:
            host_state.write_scheduler_health(_heartbeat_payload())
        except OSError as exc:
            logger.warning("standby health write failed (%s)", type(exc).__name__)
        sleep(interval)
    return False
