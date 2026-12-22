"""Find and stop the processes a dispatched agent leaves behind.

Termination used to signal the agent pid alone. An agent's own children are
found through the parent chain (rule a). A process that detaches, such as a
database server started through pg_ctl with its own session, is reparented to
pid 1 and has no parent to follow, so it is found through the correlation id
and worktree in its initial environment (rule b).

Nothing here uses a process group or a session. Agents share the pipeline's
own group and session, so a group-wide signal would stop the scheduler too.

Neither public function raises: termination must proceed even when the
process table cannot be read.
"""

import logging
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import NamedTuple

logger = logging.getLogger(__name__)

_EXIT_WRAPPER = "agent_exit_wrapper.py"

# Total time granted to SIGTERM before the survivors get SIGKILL.
GRACE_SECONDS = 5.0
POLL_SECONDS = 0.05
PS_TIMEOUT_SECONDS = 10
_CORRELATION_ENTRY = b"PIPELINE_CORRELATION_ID="

Process = tuple[int, str]


class _Entry(NamedTuple):
    pid: int
    ppid: int
    uid: int
    start: str
    zombie: bool


def _has_proc() -> bool:
    return os.path.isdir("/proc/self")


def _proc_entry(pid: int) -> _Entry | None:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            fields = fh.read().rsplit(")", 1)[1].split()
        uid = os.stat(f"/proc/{pid}").st_uid
        # Fields after the command name, counted from the state (field 3):
        # ppid is index 1 and the kernel start time (field 22) is index 19.
        return _Entry(pid, int(fields[1]), uid, fields[19], fields[0] == "Z")
    except (OSError, IndexError, ValueError):
        return None


def _proc_table() -> dict[int, _Entry]:
    table: dict[int, _Entry] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        entry = _proc_entry(int(name))
        if entry is not None:
            table[entry.pid] = entry
    return table


def _ps_table() -> dict[int, _Entry]:
    """The process table from ps, for hosts without /proc (macOS development)."""
    try:
        out = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,uid=,stat=,lstart="],
            capture_output=True,
            text=True,
            check=False,
            timeout=PS_TIMEOUT_SECONDS,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    table: dict[int, _Entry] = {}
    for line in out.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        try:
            pid, ppid, uid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        table[pid] = _Entry(pid, ppid, uid, parts[4], parts[3].startswith("Z"))
    return table


def _process_table() -> dict[int, _Entry]:
    return _proc_table() if _has_proc() else _ps_table()


def _entry(pid: int) -> _Entry | None:
    return _proc_entry(pid) if _has_proc() else _ps_table().get(pid)


def _excluded(table: dict[int, _Entry]) -> set[int]:
    """Pids never matched: pid 0 and 1, this process and all its ancestors."""
    excluded = {0, 1, os.getpid()}
    current = os.getpid()
    while True:
        entry = table.get(current)
        if entry is None or entry.ppid in excluded:
            break
        excluded.add(entry.ppid)
        current = entry.ppid
    return excluded


def _descendants(table: dict[int, _Entry], root: int) -> list[int]:
    children: dict[int, list[int]] = {}
    for entry in table.values():
        children.setdefault(entry.ppid, []).append(entry.pid)
    found: list[int] = []
    seen = {root}
    frontier = [root]
    while frontier:
        for child in children.get(frontier.pop(), ()):
            if child not in seen:
                seen.add(child)
                found.append(child)
                frontier.append(child)
    return found


def _inside(path: str, root: tuple[str, ...]) -> bool:
    """Whole path components only: worktrees/ocn-070 is not inside worktrees/ocn-07."""
    parts = Path(os.path.realpath(path)).parts
    return parts[: len(root)] == root


def _detached_matches(
    table: dict[int, _Entry],
    excluded: set[int],
    uid: int,
    correlation_id: str,
    worktree: str,
) -> list[int]:
    root = Path(os.path.realpath(worktree)).parts
    if len(root) < 2:  # a filesystem root would match everything
        return []
    needle = _CORRELATION_ENTRY + correlation_id.encode()
    matches: list[int] = []
    for pid, entry in table.items():
        if pid in excluded or entry.uid != uid or entry.zombie:
            continue
        try:
            with open(f"/proc/{pid}/environ", "rb") as fh:
                env_entries = fh.read().split(b"\0")
        except OSError:
            continue
        if needle not in env_entries:
            continue
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            cwd = None
        candidates = [
            cwd,
            *(
                os.fsdecode(value[len(b"PWD=") :])
                for value in env_entries
                if value.startswith(b"PWD=")
            ),
        ]
        if any(c and _inside(c, root) for c in candidates):
            matches.append(pid)
    return matches


def _command_line(pid: int) -> list[str]:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return [os.fsdecode(part) for part in fh.read().split(b"\0") if part]
    except OSError:
        return []


def _supervised_runner(table: dict[int, _Entry], agent_pid: int) -> set[int]:
    """The tenant runner the exit wrapper supervises, which must not be SIGKILLed.

    With a tenant command wrap configured and agent_pid being the completion
    callback's exit wrapper, the wrapper's direct children are the operator's
    runner. The wrapper forwards the caller's SIGTERM to it, and it must be
    left the time it needs to stop its own sandbox, exactly as when it is the
    launched process itself.
    """
    # Imported here: this module stays loadable by file path, with no package import.
    from pipeline import tenant_exec

    if not tenant_exec.is_configured():
        return set()
    argv = _command_line(agent_pid)
    if len(argv) < 3 or argv[1] != "-I" or Path(argv[2]).name != _EXIT_WRAPPER:
        return set()
    return {entry.pid for entry in table.values() if entry.ppid == agent_pid}


def snapshot(
    agent_pid: int | None,
    correlation_id: str | None,
    worktree: str | os.PathLike | None,
) -> list[Process]:
    """The processes to stop when the agent identified here is terminated.

    Returns (pid, start time) pairs. Rule (a) adds the agent's descendants
    when agent_pid is a real, non-excluded pid. Rule (b) adds processes that
    carry this correlation id in their initial environment and whose cwd or
    PWD lies inside the worktree; an empty id or worktree disables it. Calls
    this before the agent is signalled, because its children are reparented
    once it dies.

    The agent_pid itself is never returned, even when rule (b) matches it:
    the caller's own os.kill is the only signal the agent receives. With
    agent_pid None (a reused pid) nothing is excluded on that account.

    When a tenant command wrap is configured and agent_pid is the completion
    callback's exit wrapper, the wrapper's direct children are not returned
    either, even when rule (b) matches them; their own descendants still are.
    """
    try:
        table = _process_table()
        uid = os.getuid()
        excluded = _excluded(table)
        pids: set[int] = set()
        if agent_pid is not None and agent_pid > 1 and agent_pid not in excluded:
            pids.update(_descendants(table, agent_pid))
        if correlation_id and worktree:
            pids.update(
                _detached_matches(table, excluded, uid, correlation_id, str(worktree))
            )
        if agent_pid is not None:
            pids.discard(agent_pid)
            pids.difference_update(_supervised_runner(table, agent_pid))
        return [
            (pid, table[pid].start)
            for pid in sorted(pids)
            if pid in table
            and pid not in excluded
            and table[pid].uid == uid
            and not table[pid].zombie
        ]
    except Exception as exc:  # noqa: BLE001 - termination must proceed without the snapshot
        logger.warning("agent process snapshot unavailable: %s", type(exc).__name__)
        return []


def _send(pid: int, start: str, sig: int) -> bool:
    """Signal pid only if it still has the recorded start time (never a reused pid)."""
    if pid <= 1 or pid == os.getpid():
        return False
    entry = _entry(pid)
    if entry is None or entry.start != start or entry.zombie:
        return False
    try:
        os.kill(pid, sig)
    except OSError:
        return False
    return True


def _alive_as(pid: int, start: str) -> bool:
    entry = _entry(pid)
    return entry is not None and entry.start == start and not entry.zombie


def _stop(
    processes: list[Process], grace_seconds: float, counts: dict[str, int]
) -> None:
    pending: list[Process] = []
    for pid, start in processes:
        if _send(pid, start, signal.SIGTERM):
            counts["terminated"] += 1
            pending.append((pid, start))
    deadline = time.monotonic() + grace_seconds
    while pending:
        pending = [(pid, start) for pid, start in pending if _alive_as(pid, start)]
        if not pending or time.monotonic() >= deadline:
            break
        time.sleep(POLL_SECONDS)
    for pid, start in pending:
        if _send(pid, start, signal.SIGKILL):
            counts["killed"] += 1


def stop(processes, *, grace_seconds: float = GRACE_SECONDS) -> tuple[int, int]:
    """SIGTERM each process, wait at most grace_seconds in total, then SIGKILL
    the survivors. Returns (terminated, killed): how many SIGTERMs and SIGKILLs
    were delivered. Never raises. Logs one line with counts only."""
    processes = list(processes)
    counts = {"terminated": 0, "killed": 0}
    try:
        _stop(processes, grace_seconds, counts)
    except Exception as exc:  # noqa: BLE001 - termination must proceed
        logger.warning("agent process stop incomplete: %s", type(exc).__name__)
    logger.info(
        "agent process tree stopped: found=%d terminated=%d killed=%d",
        len(processes),
        counts["terminated"],
        counts["killed"],
    )
    return counts["terminated"], counts["killed"]
