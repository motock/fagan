"""Termination paths stop the agent's child processes, not only the agent pid.

Covers the four call sites that signal an agent: the checkpoint termination
(interrupt_story and the dispatch watchdog share _terminate_and_checkpoint),
the launch-record failure in dispatch_spawn, and the two test-author waits.
Each uses a real short-lived process tree and a real git worktree; no
termination call is stubbed.

Linux-only cases read /proc and are skipped where it is absent.
"""

import os
import signal
import subprocess
import sys
import textwrap
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import pipeline.checkpoint as pcheckpoint
import pipeline.dispatch_spawn as dspawn
import pipeline.process_tree as pt
import pipeline.test_author as tam
from pipeline.checkpoint import _terminate_and_checkpoint
from pipeline.git_ops import _commit_wip

linux_only = pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="reads /proc")

CID = "story-cid-0001"
SLEEP_SRC = "import time; time.sleep(120)"


def _is_running(pid: int) -> bool:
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
    pids: list[int] = []
    yield pids
    _kill_all(pids)


def _init_repo(tmp: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.test"], cwd=tmp, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp, check=True)
    (tmp / "progress.txt").write_text("half done\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=tmp, check=True)


def _head(tmp: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def worktree(tmp_path, plan_dir, monkeypatch):
    """A real worktree with uncommitted work. The shared plan_dir fixture
    points the store at a temporary directory."""
    monkeypatch.setattr(pcheckpoint, "_snapshot_agent_log", lambda *a, **k: None)

    tree = tmp_path / "ocn-07"
    tree.mkdir()
    _init_repo(tree)
    (tree / "wip.txt").write_text("uncommitted work\n")
    return tree


def _story(tree: Path, pid: int) -> dict:
    return {
        "worktree": str(tree),
        "correlation_id": CID,
        "status": "running",
        "pid": pid,
        "last_commit": "",
    }


def _start_agent(child_src: str) -> subprocess.Popen:
    """A fake agent that starts one child (running child_src) and prints its pid."""
    src = textwrap.dedent(f"""
        import subprocess, sys, time
        child = subprocess.Popen([sys.executable, "-c", {child_src!r}])
        print(child.pid, flush=True)
        time.sleep(120)
    """)
    return subprocess.Popen(
        [sys.executable, "-c", src], stdout=subprocess.PIPE, text=True
    )


CHILD_WITH_GRANDCHILD = (
    "import subprocess, sys, time\n"
    f"g = subprocess.Popen([sys.executable, '-c', {SLEEP_SRC!r}])\n"
    "print(g.pid, flush=True)\n"
    "time.sleep(120)\n"
)


def _agent_tree(spawned: list) -> tuple[subprocess.Popen, int, int]:
    """Start an agent with a child and a grandchild; return (agent, child, grandchild)."""
    agent = _start_agent(CHILD_WITH_GRANDCHILD)
    spawned.append(agent.pid)
    child_pid = int(agent.stdout.readline())
    grand_pid = int(agent.stdout.readline())
    spawned.extend([child_pid, grand_pid])
    return agent, child_pid, grand_pid


def _detached_in(cwd: Path, cid: str, spawned: list) -> int:
    """A sleeper in its own session, parent already exited, with the id staged in its env."""
    launcher_src = textwrap.dedent(f"""
        import subprocess, sys
        child = subprocess.Popen(
            [sys.executable, "-c", {SLEEP_SRC!r}], start_new_session=True,
        )
        print(child.pid, flush=True)
    """)
    env = {"PATH": os.environ.get("PATH", ""), "PIPELINE_CORRELATION_ID": cid}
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


# ---------- the defect: terminating the agent leaves its tree running ----------


@linux_only
def test_terminating_the_agent_stops_its_child_and_grandchild(worktree, spawned):
    agent, child_pid, grand_pid = _agent_tree(spawned)
    manifest = {"stories": {"S1": _story(worktree, agent.pid)}}

    _terminate_and_checkpoint(
        manifest,
        "P1",
        "S1",
        manifest["stories"]["S1"],
        pid=agent.pid,
        step="interrupted",
        summary="operator stop",
    )
    agent.wait(timeout=10)

    assert _wait_gone(child_pid), "the agent's child must be stopped with the agent"
    assert _wait_gone(grand_pid), (
        "the agent's grandchild must be stopped with the agent"
    )


@linux_only
def test_the_tree_is_stopped_before_the_wip_commit_writes_the_worktree(
    worktree,
    spawned,
    monkeypatch,
):
    agent, _child_pid, grand_pid = _agent_tree(spawned)
    manifest = {"stories": {"S1": _story(worktree, agent.pid)}}
    alive_at_commit: list[bool] = []

    def recording_commit(*args, **kwargs):
        alive_at_commit.append(_is_running(grand_pid))
        return _commit_wip(*args, **kwargs)

    monkeypatch.setattr(pcheckpoint, "_commit_wip", recording_commit)
    _terminate_and_checkpoint(
        manifest,
        "P1",
        "S1",
        manifest["stories"]["S1"],
        pid=agent.pid,
        step="interrupted",
        summary="operator stop",
    )
    agent.wait(timeout=10)

    assert alive_at_commit == [False]


@linux_only
@pytest.mark.parametrize("step", ["interrupted", "dispatch_watchdog_timeout"])
def test_interrupt_and_watchdog_paths_both_stop_the_tree(worktree, spawned, step):
    agent, child_pid, grand_pid = _agent_tree(spawned)
    manifest = {"stories": {"S1": _story(worktree, agent.pid)}}

    sha = _terminate_and_checkpoint(
        manifest,
        "P1",
        "S1",
        manifest["stories"]["S1"],
        pid=agent.pid,
        step=step,
        summary="stop",
    )
    agent.wait(timeout=10)

    assert sha and _head(worktree) == sha
    assert _wait_gone(child_pid)
    assert _wait_gone(grand_pid)


@linux_only
def test_detached_process_with_the_story_id_in_the_worktree_is_stopped(
    worktree, spawned
):
    agent, _child_pid, _grand_pid = _agent_tree(spawned)
    detached = _detached_in(worktree, CID, spawned)
    manifest = {"stories": {"S1": _story(worktree, agent.pid)}}

    _terminate_and_checkpoint(
        manifest,
        "P1",
        "S1",
        manifest["stories"]["S1"],
        pid=agent.pid,
        step="interrupted",
        summary="stop",
    )
    agent.wait(timeout=10)

    assert _wait_gone(detached)


@linux_only
def test_reused_agent_pid_is_not_signalled_but_detached_match_is_stopped(
    worktree,
    spawned,
    monkeypatch,
):
    agent, child_pid, _grand_pid = _agent_tree(spawned)
    detached = _detached_in(worktree, CID, spawned)
    monkeypatch.setattr(
        pcheckpoint, "_pid_started_after_dispatch", lambda *a, **k: True
    )
    manifest = {"stories": {"S1": _story(worktree, agent.pid)}}

    _terminate_and_checkpoint(
        manifest,
        "P1",
        "S1",
        manifest["stories"]["S1"],
        pid=agent.pid,
        step="interrupted",
        summary="stop",
    )

    # The pid belongs to someone else now: neither it nor its descendants go.
    assert _is_running(agent.pid)
    assert _is_running(child_pid)
    assert _wait_gone(detached)


@linux_only
def test_failing_proc_read_still_commits_and_marks_the_story_interrupted(
    worktree,
    spawned,
    monkeypatch,
):
    agent, _child_pid, _grand_pid = _agent_tree(spawned)

    def unreadable():
        raise OSError("simulated /proc failure")

    monkeypatch.setattr(pt, "_process_table", unreadable)
    manifest = {"stories": {"S1": _story(worktree, agent.pid)}}

    sha = _terminate_and_checkpoint(
        manifest,
        "P1",
        "S1",
        manifest["stories"]["S1"],
        pid=agent.pid,
        step="interrupted",
        summary="stop",
    )
    agent.wait(timeout=10)

    assert sha and _head(worktree) == sha
    assert manifest["stories"]["S1"]["status"] == "interrupted"


# ---------- the other three signal sites ----------


@linux_only
def test_launch_record_failure_stops_the_launched_agent_tree(worktree, spawned):
    agent, child_pid, grand_pid = _agent_tree(spawned)

    dspawn._stop_launched_agent(agent.pid, correlation_id=CID, worktree=str(worktree))
    agent.wait(timeout=10)

    assert _wait_gone(child_pid)
    assert _wait_gone(grand_pid)


@linux_only
def test_test_author_wait_timeout_stops_the_agent_tree(worktree, spawned):
    agent, child_pid, grand_pid = _agent_tree(spawned)

    exited = tam._wait_for_agent_exit(
        agent.pid,
        0.2,
        poll_interval=0.05,
        correlation_id=CID,
        worktree=str(worktree),
    )
    agent.wait(timeout=10)

    assert exited is False
    assert _wait_gone(child_pid)
    assert _wait_gone(grand_pid)


@linux_only
def test_test_author_collect_timeout_stops_the_agent_tree(
    worktree, spawned, monkeypatch
):
    agent, child_pid, grand_pid = _agent_tree(spawned)
    monkeypatch.setattr(tam, "_notify_user", lambda *a, **k: None)
    monkeypatch.setenv("PIPELINE_TEST_AUTHOR_TIMEOUT_SECONDS", "60")
    now = datetime.now(UTC)
    phase = {"pid": agent.pid, "started_at": (now - timedelta(hours=1)).isoformat()}

    result = tam.collect_test_author_phase(
        phase,
        story=_story(worktree, agent.pid),
        story_key="S1",
        worktree_path=worktree,
        plan_name="P1",
        now=now,
    )
    agent.wait(timeout=10)

    assert result is False
    assert _wait_gone(child_pid)
    assert _wait_gone(grand_pid)


@linux_only
def test_same_process_group_sibling_survives_the_agent_termination(worktree, spawned):
    """The scheduler stands in as a sibling in the agent's process group. Stopping
    the agent's tree must not signal it, so no group-wide or session-wide signal
    is used. The asserts prove the three processes share one group first."""
    sibling = subprocess.Popen([sys.executable, "-c", SLEEP_SRC])
    spawned.append(sibling.pid)
    agent, child_pid, _grand_pid = _agent_tree(spawned)
    try:
        group = os.getpgid(sibling.pid)
        assert os.getpgid(agent.pid) == group
        assert os.getpgid(child_pid) == group
        manifest = {"stories": {"S1": _story(worktree, agent.pid)}}

        _terminate_and_checkpoint(
            manifest,
            "P1",
            "S1",
            manifest["stories"]["S1"],
            pid=agent.pid,
            step="interrupted",
            summary="operator stop",
        )
        agent.wait(timeout=10)

        assert _wait_gone(child_pid), "the agent's child must be stopped"
        assert sibling.poll() is None, "the same-group sibling must keep running"
        assert _is_running(sibling.pid)
    finally:
        sibling.kill()
        sibling.wait(timeout=10)
        agent.kill()
        agent.wait(timeout=10)
