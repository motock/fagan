"""Unit tests for pipeline.process_tree: snapshot and stop of the processes a
dispatched agent leaves behind, run against real short-lived processes.

Linux-only cases read /proc and are skipped where it is absent. Every test
that spawns processes records their pids and kills them in its teardown, so a
failing assertion cannot leave sleepers behind.
"""

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import pipeline.process_tree as pt

HAS_PROC = os.path.isdir("/proc/self")
linux_only = pytest.mark.skipif(not HAS_PROC, reason="reads /proc")

CID = "story-cid-0001"
SLEEP_SRC = "import time; time.sleep(120)"
MODULE_PATH = Path(pt.__file__).resolve()


def _is_running(pid: int) -> bool:
    """True while pid exists and is not a zombie, read from the process table."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            state = fh.read().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z"


def _wait_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _is_running(pid):
            return True
        time.sleep(0.05)
    return not _is_running(pid)


def _kill_all(pids) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


@pytest.fixture
def spawned():
    """Pids a test wants killed at teardown, whether or not it passed."""
    pids: list[int] = []
    yield pids
    _kill_all(pids)


def _start_agent(child_src: str) -> subprocess.Popen:
    """A fake agent: a python process that starts one child running child_src,
    prints the child's pid and then sleeps. The child inherits the stdout pipe."""
    src = textwrap.dedent(f"""
        import subprocess, sys, time
        child = subprocess.Popen([sys.executable, "-c", {child_src!r}])
        print(child.pid, flush=True)
        time.sleep(120)
    """)
    return subprocess.Popen(
        [sys.executable, "-c", src],
        stdout=subprocess.PIPE,
        text=True,
    )


def _read_pids(agent: subprocess.Popen, count: int, spawned: list) -> list[int]:
    pids = [int(agent.stdout.readline()) for _ in range(count)]
    spawned.extend(pids)
    spawned.append(agent.pid)
    return pids


def _detached(cwd: Path, env: dict, spawned: list) -> int:
    """Start a sleeper in its own session from a launcher that exits at once,
    so the sleeper is reparented and has no live parent. Returns its pid."""
    launcher_src = textwrap.dedent(f"""
        import subprocess, sys
        child = subprocess.Popen(
            [sys.executable, "-c", {SLEEP_SRC!r}], start_new_session=True,
        )
        print(child.pid, flush=True)
    """)
    launcher = subprocess.Popen(
        [sys.executable, "-c", launcher_src],
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    )
    pid = int(launcher.stdout.readline())
    launcher.wait(timeout=10)
    spawned.append(pid)
    return pid


def _env(cid: str | None, **extra: str) -> dict:
    env = {"PATH": os.environ.get("PATH", "")}
    if cid is not None:
        env["PIPELINE_CORRELATION_ID"] = cid
    env.update(extra)
    return env


# ---------- rule (a): descendants through the parent chain ----------


@linux_only
def test_snapshot_lists_child_and_grandchild_of_agent(spawned):
    child_src = (
        "import subprocess, sys, time\n"
        f"g = subprocess.Popen([sys.executable, '-c', {SLEEP_SRC!r}])\n"
        "print(g.pid, flush=True)\n"
        "time.sleep(120)\n"
    )
    agent = _start_agent(child_src)
    try:
        child_pid, grand_pid = _read_pids(agent, 2, spawned)
        # The agent's first line is its child; the child prints the grandchild.
        found = {pid for pid, _start in pt.snapshot(agent.pid, None, None)}
        assert {child_pid, grand_pid} <= found
    finally:
        agent.kill()
        agent.wait(timeout=10)


@linux_only
def test_snapshot_entries_are_pid_and_nonempty_start_time(spawned):
    agent = _start_agent(SLEEP_SRC)
    try:
        (child_pid,) = _read_pids(agent, 1, spawned)
        entries = pt.snapshot(agent.pid, None, None)
        assert (child_pid, entries[0][1]) == entries[0]
        assert isinstance(entries[0][1], str) and entries[0][1]
    finally:
        agent.kill()
        agent.wait(timeout=10)


@linux_only
def test_stop_after_agent_exit_leaves_no_descendant_running(spawned):
    child_src = (
        "import subprocess, sys, time\n"
        f"g = subprocess.Popen([sys.executable, '-c', {SLEEP_SRC!r}])\n"
        "print(g.pid, flush=True)\n"
        "time.sleep(120)\n"
    )
    agent = _start_agent(child_src)
    child_pid, grand_pid = _read_pids(agent, 2, spawned)
    snap = pt.snapshot(agent.pid, None, None)
    os.kill(agent.pid, signal.SIGTERM)
    agent.wait(timeout=10)
    pt.stop(snap)
    assert _wait_gone(child_pid)
    assert _wait_gone(grand_pid)


@linux_only
def test_sigterm_ignoring_descendant_is_killed_within_the_bound(spawned):
    # The child installs its handler before printing, so the pipe read is the
    # readiness signal: the SIGTERM that follows meets the ignoring handler.
    ignorer = (
        "import signal, time, os\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "print(os.getpid(), flush=True)\n"
        "time.sleep(120)\n"
    )
    agent = _start_agent(ignorer)
    try:
        (child_pid, _same) = _read_pids(agent, 2, spawned)
        snap = pt.snapshot(agent.pid, None, None)
        assert child_pid in {pid for pid, _ in snap}
        started = time.monotonic()
        terminated, killed = pt.stop(snap)
        elapsed = time.monotonic() - started
        assert elapsed < 7.0, "stop must wait at most about 5 seconds in total"
        assert killed == 1
        assert terminated == 1
        assert _wait_gone(child_pid)
    finally:
        agent.kill()
        agent.wait(timeout=10)


@linux_only
def test_stop_does_not_signal_a_pid_whose_start_time_changed(spawned):
    agent = _start_agent(SLEEP_SRC)
    try:
        (child_pid,) = _read_pids(agent, 1, spawned)
        terminated, killed = pt.stop([(child_pid, "a-different-start-time")])
        assert (terminated, killed) == (0, 0)
        assert _is_running(child_pid), "a reused pid must never be signalled"
    finally:
        agent.kill()
        agent.wait(timeout=10)


@linux_only
def test_snapshot_excludes_processes_of_another_uid(spawned, monkeypatch):
    agent = _start_agent(SLEEP_SRC)
    try:
        (child_pid,) = _read_pids(agent, 1, spawned)
        assert child_pid in {pid for pid, _ in pt.snapshot(agent.pid, None, None)}
        real_uid = os.getuid()
        monkeypatch.setattr(pt.os, "getuid", lambda: real_uid + 1)
        assert child_pid not in {pid for pid, _ in pt.snapshot(agent.pid, None, None)}
    finally:
        agent.kill()
        agent.wait(timeout=10)


@pytest.mark.parametrize("agent_pid", [None, 0, 1, -1])
def test_snapshot_skips_descendants_for_missing_or_reserved_agent_pid(agent_pid):
    assert pt.snapshot(agent_pid, None, None) == []


@linux_only
def test_snapshot_skips_descendants_when_agent_pid_is_the_calling_process(spawned):
    child = subprocess.Popen([sys.executable, "-c", SLEEP_SRC])
    spawned.append(child.pid)
    try:
        assert child.pid not in {pid for pid, _ in pt.snapshot(os.getpid(), None, None)}
    finally:
        child.kill()
        child.wait(timeout=10)


# ---------- rule (b): detached processes ----------


@linux_only
def test_snapshot_includes_detached_process_with_matching_id_and_cwd(tmp_path, spawned):
    worktree = tmp_path / "ocn-07"
    worktree.mkdir()
    pid = _detached(worktree, _env(CID), spawned)
    found = {p for p, _ in pt.snapshot(None, CID, str(worktree))}
    assert pid in found


@linux_only
def test_snapshot_includes_detached_process_whose_pwd_is_inside_worktree(
    tmp_path, spawned
):
    worktree = tmp_path / "ocn-07"
    worktree.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    pid = _detached(elsewhere, _env(CID, PWD=str(worktree)), spawned)
    assert pid in {p for p, _ in pt.snapshot(None, CID, str(worktree))}


@linux_only
@pytest.mark.parametrize(
    "case",
    [
        "another_story_id",
        "cwd_outside_worktree",
        "sibling_with_shared_prefix",
        "empty_id",
    ],
)
def test_snapshot_skips_detached_process_that_does_not_belong_to_the_story(
    case,
    tmp_path,
    spawned,
):
    worktree = tmp_path / "worktrees" / "ocn-07"
    sibling = tmp_path / "worktrees" / "ocn-070"
    elsewhere = tmp_path / "elsewhere"
    for directory in (worktree, sibling, elsewhere):
        directory.mkdir(parents=True, exist_ok=True)

    if case == "another_story_id":
        pid = _detached(worktree, _env("other-story"), spawned)
        snapshot_cid = CID
    elif case == "cwd_outside_worktree":
        pid = _detached(elsewhere, _env(CID), spawned)
        snapshot_cid = CID
    elif case == "sibling_with_shared_prefix":
        pid = _detached(sibling, _env(CID), spawned)
        snapshot_cid = CID
    else:
        pid = _detached(worktree, _env(""), spawned)
        snapshot_cid = ""

    assert pid not in {p for p, _ in pt.snapshot(None, snapshot_cid, str(worktree))}


@linux_only
@pytest.mark.parametrize("worktree_arg", [None, ""])
def test_snapshot_without_worktree_never_matches_on_the_id_alone(
    tmp_path, spawned, worktree_arg
):
    pid = _detached(tmp_path, _env(CID), spawned)
    assert pid not in {p for p, _ in pt.snapshot(None, CID, worktree_arg)}


@linux_only
def test_snapshot_of_empty_correlation_id_matches_nothing_by_rule_b(tmp_path, spawned):
    worktree = tmp_path / "ocn-07"
    worktree.mkdir()
    pid = _detached(worktree, _env(""), spawned)
    assert pid not in {p for p, _ in pt.snapshot(None, "", str(worktree))}


# ---------- exclusions: calling process, ancestors, pid 1 ----------


@linux_only
def test_calling_process_ancestors_and_pid1_are_never_in_snapshot(tmp_path, spawned):
    """A sh (an ancestor) and a runner (the calling process) both carry the
    story id and a cwd inside the worktree, so rule (b) would match them. The
    runner loads process_tree by file path so no package import runs."""
    worktree = tmp_path / "ocn-07"
    worktree.mkdir()
    runner_src = textwrap.dedent(f"""
        import importlib.util, json, os
        spec = importlib.util.spec_from_file_location("pt", {str(MODULE_PATH)!r})
        pt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pt)
        found = [pid for pid, _ in pt.snapshot(None, {CID!r}, {str(worktree)!r})]
        print(json.dumps({{"found": found, "self": os.getpid(), "ppid": os.getppid()}}))
    """)
    # The runner source travels as an argument, never through shell quoting.
    shell = subprocess.run(
        ["sh", "-c", '"$0" -c "$1"; :', sys.executable, runner_src],
        cwd=str(worktree),
        env=_env(CID),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    report = json.loads(shell.stdout.strip().splitlines()[-1])
    assert report["self"] not in report["found"]
    assert report["ppid"] not in report["found"]
    assert 1 not in report["found"]
    assert os.getpid() not in report["found"]


@linux_only
def test_snapshot_never_returns_the_agent_pid_it_was_given(tmp_path, spawned):
    """A real agent carries the story id in its environment and its cwd in the
    worktree, so rule (b) matches the agent itself. The caller's own os.kill is
    the only signal the agent gets, so the snapshot holds its child and never
    the agent."""
    worktree = tmp_path / "ocn-07"
    worktree.mkdir()
    src = textwrap.dedent(f"""
        import subprocess, sys, time
        child = subprocess.Popen([sys.executable, "-c", {SLEEP_SRC!r}])
        print(child.pid, flush=True)
        time.sleep(120)
    """)
    agent = subprocess.Popen(
        [sys.executable, "-c", src],
        cwd=str(worktree),
        env=_env(CID),
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        (child_pid,) = _read_pids(agent, 1, spawned)
        found = {pid for pid, _start in pt.snapshot(agent.pid, CID, str(worktree))}
        assert child_pid in found
        assert agent.pid not in found
    finally:
        agent.kill()
        agent.wait(timeout=10)


# ---------- never raises, counts-only logging ----------


def test_snapshot_returns_empty_when_the_process_table_cannot_be_read(monkeypatch):
    def unreadable():
        raise OSError("simulated /proc failure")

    monkeypatch.setattr(pt, "_process_table", unreadable)
    assert pt.snapshot(12345, CID, "/tmp/wt") == []


def test_stop_ignores_entries_that_no_longer_exist_and_never_raises():
    assert pt.stop([(999999999, "no-such-start")]) == (0, 0)


def test_stop_logs_counts_only(tmp_path, spawned, caplog):
    marker = "marker-7f3a9c"
    worktree = tmp_path / marker
    worktree.mkdir()
    agent = _start_agent(SLEEP_SRC)
    try:
        (child_pid,) = _read_pids(agent, 1, spawned)
        snap = pt.snapshot(agent.pid, CID, str(worktree))
        with caplog.at_level(logging.INFO, logger="pipeline.process_tree"):
            pt.stop(snap)
        messages = [
            record.getMessage()
            for record in caplog.records
            if record.name == "pipeline.process_tree"
        ]
        assert len(messages) == 1
        line = messages[0]
        assert "found=1" in line and "terminated=1" in line and "killed=0" in line
        for forbidden in (marker, str(tmp_path), CID, "time.sleep", str(child_pid)):
            assert forbidden not in line
    finally:
        agent.kill()
        agent.wait(timeout=10)


# ---------- rule (a) through ps when /proc is absent ----------


@pytest.mark.skipif(shutil.which("ps") is None, reason="needs the ps binary")
def test_snapshot_uses_ps_for_descendants_when_proc_is_absent(spawned, monkeypatch):
    monkeypatch.setattr(pt, "_has_proc", lambda: False)
    agent = _start_agent(SLEEP_SRC)
    try:
        (child_pid,) = _read_pids(agent, 1, spawned)
        assert child_pid in {pid for pid, _ in pt.snapshot(agent.pid, None, None)}
    finally:
        agent.kill()
        agent.wait(timeout=10)
