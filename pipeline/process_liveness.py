"""Whether a recorded pid still names a running agent, and whether we may signal it.

Every liveness check on a persisted pid goes through here. A pid is only
meaningful on the instance that wrote it, so a record also carries that
instance's id. A record from this instance is probed locally. A record from
another instance is never probed. On a host-local lease store that instance
can only be an earlier run of this deployment, so the answer is GONE. On a
shared lease store the answer is GONE once the instance watch has judged that
instance dead, and ELSEWHERE otherwise: callers must treat ELSEWHERE as running
and must not signal it. Nothing here signals a process of another instance,
GONE or not.

Nothing here raises. A failed probe or judgement answers conservatively, and a
doubt never frees another instance's work.
"""

from __future__ import annotations

import enum
import os
from collections.abc import Callable
from typing import Any, TypeGuard

from pipeline import instance as instance_identity
from pipeline import instance_heartbeat, leases, process_tree

# pid_t is a signed 32-bit integer on Linux and macOS.
_MAX_PID = 2**31 - 1


class Owner(enum.Enum):
    RUNNING = "running"
    GONE = "gone"
    ELSEWHERE = "elsewhere"


def pid_is_running(pid: object) -> bool:
    """True only for a positive int pid naming a live, non-zombie process.

    A process we may not signal (PermissionError, or any other OSError from the
    probe) counts as running: it exists. A pid whose entry cannot be read after
    the probe succeeded also counts as running, since the probe proved it exists.
    """
    if not _is_pid(pid):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    entry = _table_entry(pid)
    return entry is None or not entry.zombie


def owner_state(pid: object, instance: object) -> Owner:
    """Whether the process recorded with ``instance`` is running here.

    ``instance`` None or empty, or this instance, is probed locally. Any
    other value belongs to another instance: on a host-local lease store it can
    only be an earlier run of this deployment, so GONE. On a shared store it is
    GONE only when the instance watch judges that instance dead, and ELSEWHERE
    otherwise, including when the store or the watch fails.
    """
    if may_signal(instance):
        return Owner.RUNNING if pid_is_running(pid) else Owner.GONE
    return _other_instance_owner(instance)


def is_running_for(pid: object, instance: object, local_probe: Callable[[Any], bool]) -> bool:
    """Whether a pid recorded with ``instance`` counts as running for the caller.

    A record this instance wrote, or one with no instance, is answered by the
    caller's own ``local_probe``, so the answer is what it was before. A record
    from another instance is never probed locally: ELSEWHERE and RUNNING both
    count as running, GONE does not. Nothing here signals.
    """
    if may_signal(instance):
        return local_probe(pid)
    return owner_state(pid, instance) is not Owner.GONE


def may_signal(instance: object) -> bool:
    """True when a pid recorded with ``instance`` belongs to this instance."""
    if _is_unset(instance):
        return True
    try:
        return instance_identity.is_this_instance(instance)
    except ValueError:
        # This instance has no valid identity, so it signals nothing it did not record.
        return False


def _is_pid(pid: object) -> TypeGuard[int]:
    return isinstance(pid, int) and not isinstance(pid, bool) and 0 < pid <= _MAX_PID


def _is_unset(instance: object) -> bool:
    return instance is None or (isinstance(instance, str) and instance == "")


def _table_entry(pid: int) -> process_tree._Entry | None:
    try:
        return process_tree._entry(pid)
    except Exception:  # noqa: BLE001 - a liveness probe must not raise
        return None


def _other_instance_owner(instance: object) -> Owner:
    try:
        shared = leases.lease_store().shared
    except Exception:  # noqa: BLE001 - an unbuildable store must not claim the owner is gone
        return Owner.ELSEWHERE
    if not shared:
        return Owner.GONE
    try:
        dead = instance_heartbeat.watch().is_dead(instance)
    except Exception:  # noqa: BLE001 - a doubt about the judgement must never free the work
        return Owner.ELSEWHERE
    return Owner.GONE if dead is True else Owner.ELSEWHERE
