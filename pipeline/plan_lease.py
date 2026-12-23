"""Store lease taken together with the per-plan flock (``pipeline/concurrency.py``).

The plan flock is a file on the host. It excludes nothing on another host, so
an operator command served by a second instance could mutate a plan while the
active scheduler on the first host does the same. When the configured lease
store is shared (``leases.lease_store().shared``), the plan lock also takes a
store lease named after the plan. When the store is host-local, this module is
not consulted for leases and nothing here runs.

Fail-closed: ``acquire`` returns True only when the store returned a lease. Any
store error, or a refusal, returns False and the caller drops the flock.

A refused acquire is remembered for ``REFUSAL_MEMO_SECONDS``, so the plan-lock
retry loop (every 50 ms) costs at most four store calls a second per plan.

One daemon thread, ``plan-lease-renewer``, renews every held lease every third
of the TTL. A renewal the store refuses means the lease was taken over: the
entry is dropped and an ERROR is logged. The thread never exits on an error.

HONEST LIMIT: a holder whose lease is lost keeps running the operation it is
in. Store writes do not check the lease token. The lease prevents overlap while
the holder can reach the store. It does not fence a holder cut off from the
store for longer than the TTL. After a crash, a plan stays locked for up to one
TTL. Liveness is judged by instance and pid: a record from another instance is
assumed running while the lease store is shared, and nothing yet detects that
such an instance has died, so a second instance is still not safe to run.

Owner strings are never logged. Store exceptions are logged by type only.
"""

import hashlib
import logging
import os
import re
import threading
import time

from pipeline import leases, scheduler_lease

logger = logging.getLogger(__name__)

TTL_ENV = "PIPELINE_PLAN_LEASE_TTL_SECONDS"
DEFAULT_TTL_SECONDS = 60
MIN_TTL_SECONDS = 15
MAX_TTL_SECONDS = 600
REFUSAL_MEMO_SECONDS = 0.25
RENEWER_THREAD_NAME = "plan-lease-renewer"

_TTL_RE = re.compile(r"[0-9]+")

_registry_lock = threading.Lock()
_held: dict[str, leases.Lease] = {}
_refused_at: dict[str, float] = {}
_renewer: threading.Thread | None = None


def ttl_seconds() -> int:
    """Return the lease TTL, read from the environment at call time.

    A missing value means the default. A value that is not an integer from
    ``MIN_TTL_SECONDS`` to ``MAX_TTL_SECONDS`` logs one WARNING naming the
    setting (never the value) and uses the default: a bad setting must not
    stop plan work.
    """
    raw = os.environ.get(TTL_ENV)
    if raw is None:
        return DEFAULT_TTL_SECONDS
    if (
        _TTL_RE.fullmatch(raw) is not None
        and MIN_TTL_SECONDS <= int(raw) <= MAX_TTL_SECONDS
    ):
        return int(raw)
    logger.warning(
        "%s must be an integer from %d to %d; using %d",
        TTL_ENV,
        MIN_TTL_SECONDS,
        MAX_TTL_SECONDS,
        DEFAULT_TTL_SECONDS,
    )
    return DEFAULT_TTL_SECONDS


def lease_name(plan_name: str) -> str:
    """Return the store lease name for a plan: a digest, because plan names can
    hold characters a lease name refuses. Keyed by the plan name alone, as the
    flock file is."""
    return "plan/" + hashlib.sha256(plan_name.encode("utf-8")).hexdigest()


def active() -> bool:
    """True when the configured lease store is shared between hosts.

    A ``LeaseError`` from the store lookup propagates; callers decide what it
    means for them.
    """
    return leases.lease_store().shared


def acquire(plan_name: str) -> leases.Lease | None:
    """Take the store lease for ``plan_name``. Returns the lease, or None when
    it was not taken."""
    with _registry_lock:
        refused = _refused_at.get(plan_name)
        if refused is not None and time.monotonic() - refused < REFUSAL_MEMO_SECONDS:
            return None
    try:
        lease = leases.lease_store().acquire(
            lease_name(plan_name), scheduler_lease.owner_id(), ttl_seconds()
        )
    except Exception as exc:  # noqa: BLE001 - any store failure fails closed
        logger.warning(
            "plan lease acquire failed", extra={"error_type": type(exc).__name__}
        )
        _remember_refusal(plan_name)
        return None
    if lease is None:
        _remember_refusal(plan_name)
        return None
    with _registry_lock:
        _held[plan_name] = lease
        _refused_at.pop(plan_name, None)
    _ensure_renewer()
    return lease


def release(plan_name: str, lease: leases.Lease) -> None:
    """Drop the store lease ``lease`` for ``plan_name``.

    Only the registry entry holding the same token is released. A caller whose
    lease was already released, or taken over by a later acquire, calls nothing:
    releasing the registry's current entry would drop another holder's lease.
    A store error is logged by type and swallowed: the lease then expires on
    its own.
    """
    with _registry_lock:
        current = _held.get(plan_name)
        if current is None or current.token != lease.token:
            return
        del _held[plan_name]
        _refused_at.pop(plan_name, None)
    try:
        leases.lease_store().release(current)
    except Exception as exc:  # noqa: BLE001 - release is best effort, the lease expires
        logger.warning(
            "plan lease release failed", extra={"error_type": type(exc).__name__}
        )


def renew_round() -> None:
    """Renew every held lease once. Public so tests can drive one round."""
    ttl = ttl_seconds()
    with _registry_lock:
        snapshot = dict(_held)
    for plan_name, lease in snapshot.items():
        try:
            renewed = leases.lease_store().renew(lease, ttl)
        except Exception as exc:  # noqa: BLE001 - a renew error keeps the entry for the next round
            logger.warning(
                "plan lease renew failed", extra={"error_type": type(exc).__name__}
            )
            continue
        _apply_renewal(plan_name, lease, renewed)


def reset_for_tests() -> None:
    """Clear the registry and the refusal memo. The renewer thread keeps running."""
    with _registry_lock:
        _held.clear()
        _refused_at.clear()


def _apply_renewal(
    plan_name: str, lease: leases.Lease, renewed: leases.Lease | None
) -> None:
    # Only touch the entry still holding the lease this round renewed: it may
    # have been released (or re-acquired) while the store call was in flight.
    with _registry_lock:
        current = _held.get(plan_name)
        if current is None or current.token != lease.token:
            return
        if renewed is not None:
            _held[plan_name] = renewed
            return
        del _held[plan_name]
    logger.error("plan lease lost", extra={"plan": plan_name})


def _remember_refusal(plan_name: str) -> None:
    with _registry_lock:
        _refused_at[plan_name] = time.monotonic()


def _ensure_renewer() -> None:
    global _renewer
    with _registry_lock:
        if _renewer is not None and _renewer.is_alive():
            return
        _renewer = threading.Thread(
            target=_renew_forever, name=RENEWER_THREAD_NAME, daemon=True
        )
        _renewer.start()


def _renew_forever() -> None:
    while True:
        time.sleep(ttl_seconds() / 3)
        try:
            renew_round()
        except Exception as exc:  # noqa: BLE001 - the renewer thread must never exit
            logger.warning(
                "plan lease renewal round failed",
                extra={"error_type": type(exc).__name__},
            )
