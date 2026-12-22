"""The tenant runner under the completion-callback exit wrapper is stopped once.

With ``PIPELINE_COMMAND_WRAP_PLUGIN`` configured, a dispatch agent is started
as ``agent_exit_wrapper.py -- <plugin answer>``. The plugin's runner is then
the wrapper's direct child. It must keep the treatment the launched pid gets:
one SIGTERM from the caller (the wrapper forwards it), and no SIGKILL. These
tests start real processes and read /proc.
"""

import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import pipeline.agent_callback_launch as callback_launch
import pipeline.checkpoint as pcheckpoint
import pipeline.dispatch_spawn as dspawn
import pipeline.process_tree as pt
from pipeline import host_state
from pipeline.checkpoint import _terminate_and_checkpoint

linux_only = pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="reads /proc")

WRAPPER = Path(callback_launch.__file__).with_name("agent_exit_wrapper.py")
WRAP_VAR = "PIPELINE_COMMAND_WRAP_PLUGIN"
CID = "story-cid-supervised"
WAIT_S = 10.0
CHILD_SRC = "import time; time.sleep(120)"
# Longer than process_tree.GRACE_SECONDS (5 s): a runner SIGKILLed by the stop path never finishes.
PAST_GRACE_S = "6.0"

# Writes "<runner pid> <child pid>\n" to argv[1] once its child is started, then sleeps.
RUNNER = textwrap.dedent(f"""
    import os, subprocess, sys, time
    child = subprocess.Popen([sys.executable, "-c", {CHILD_SRC!r}])
    with open(sys.argv[1], "w") as fh:
        fh.write(f"{{os.getpid()}} {{child.pid}}\\n")
    time.sleep(120)
""")

# Traps SIGTERM, spends argv[3] seconds cleaning up, writes the marker argv[2], then exits.
SLOW_CLEANUP_RUNNER = textwrap.dedent(f"""
    import os, signal, subprocess, sys, time
    child = subprocess.Popen([sys.executable, "-c", {CHILD_SRC!r}])
    with open(sys.argv[1], "w") as fh:
        fh.write(f"{{os.getpid()}} {{child.pid}}\\n")
    def on_term(signum, frame):
        time.sleep(float(sys.argv[3]))
        open(sys.argv[2], "w").close()
        os._exit(0)
    signal.signal(signal.SIGTERM, on_term)
    time.sleep(120)
""")


def _is_running(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            state = fh.read().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z"


def _wait_for_pids(pidfile: Path) -> tuple[int, int]:
    """Wait, bounded, for the runner to publish its pid and its child's pid."""
    deadline = time.monotonic() + WAIT_S
    while time.monotonic() < deadline:
        if pidfile.exists():
            text = pidfile.read_text()
            if text.endswith("\n"):
                runner, child = text.split()
                return int(runner), int(child)
        time.sleep(0.05)
    raise AssertionError("runner never published its pids")


def _wait_until(predicate, timeout: float = WAIT_S) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


def _kill_all(procs, pids) -> None:
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=WAIT_S)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


@pytest.fixture
def started():
    procs: list[subprocess.Popen] = []
    pids: list[int] = []
    yield procs, pids
    _kill_all(procs, pids)


def _init_repo(tree: Path) -> None:
    for args in (
        ["init", "-q"],
        ["config", "user.email", "t@t.test"],
        ["config", "user.name", "Test"],
        ["add", "-A"],
        ["commit", "-q", "--allow-empty", "-m", "initial"],
    ):
        subprocess.run(["git", *args], cwd=tree, check=True)


def _token_file(tmp_path: Path) -> Path:
    path = tmp_path / "token"
    path.write_text("t" * 43)
    path.chmod(0o600)
    return path


def _wrapper_argv(tmp_path: Path, command: list[str], wrapper: Path = WRAPPER) -> list[str]:
    return [
        sys.executable,
        "-I",
        str(wrapper),
        "--token-file",
        str(_token_file(tmp_path)),
        "--url",
        "http://127.0.0.1:9/x",
        "--namespace",
        "-",
        "--plan",
        "p",
        "--story",
        "s",
        "--attempt",
        "1",
        "--",
        *command,
    ]


def _runner_command(pidfile: Path, source: str = RUNNER, *extra: str) -> list[str]:
    return [sys.executable, "-c", source, str(pidfile), *extra]


def _pids_in(snapshot) -> set[int]:
    return {pid for pid, _start in snapshot}


@pytest.fixture
def wrap_configured(monkeypatch):
    monkeypatch.setenv(WRAP_VAR, "operator.plugin:build")


@linux_only
def test_snapshot_of_the_wrapper_omits_the_runner_when_a_wrap_is_configured(
    started, tmp_path, wrap_configured
):
    procs, pids = started
    pidfile = tmp_path / "pids"
    wrapper = subprocess.Popen(_wrapper_argv(tmp_path, _runner_command(pidfile)))
    procs.append(wrapper)
    runner, child = _wait_for_pids(pidfile)
    pids.extend([runner, child])

    assert runner not in _pids_in(pt.snapshot(wrapper.pid, None, None))


@linux_only
def test_snapshot_of_the_wrapper_still_includes_the_runners_own_child(
    started, tmp_path, wrap_configured
):
    procs, pids = started
    pidfile = tmp_path / "pids"
    wrapper = subprocess.Popen(_wrapper_argv(tmp_path, _runner_command(pidfile)))
    procs.append(wrapper)
    runner, child = _wait_for_pids(pidfile)
    pids.extend([runner, child])

    assert child in _pids_in(pt.snapshot(wrapper.pid, None, None))


@linux_only
def test_snapshot_of_the_wrapper_includes_the_runner_when_no_wrap_is_configured(
    started, tmp_path, monkeypatch
):
    monkeypatch.delenv(WRAP_VAR, raising=False)
    procs, pids = started
    pidfile = tmp_path / "pids"
    wrapper = subprocess.Popen(_wrapper_argv(tmp_path, _runner_command(pidfile)))
    procs.append(wrapper)
    runner, child = _wait_for_pids(pidfile)
    pids.extend([runner, child])

    assert runner in _pids_in(pt.snapshot(wrapper.pid, None, None))


@linux_only
def test_snapshot_of_an_ordinary_process_includes_its_direct_child_when_a_wrap_is_configured(
    started, tmp_path, wrap_configured
):
    procs, pids = started
    pidfile = tmp_path / "pids"
    launched = subprocess.Popen(_runner_command(pidfile))
    procs.append(launched)
    runner, child = _wait_for_pids(pidfile)
    pids.extend([runner, child])

    assert child in _pids_in(pt.snapshot(launched.pid, None, None))


@linux_only
def test_snapshot_omits_the_runner_matched_by_correlation_id_and_worktree(
    started, tmp_path, wrap_configured
):
    procs, pids = started
    pidfile = tmp_path / "pids"
    worktree = tmp_path / "wt"
    worktree.mkdir()
    env = {"PATH": os.environ.get("PATH", ""), "PIPELINE_CORRELATION_ID": CID}
    wrapper = subprocess.Popen(
        _wrapper_argv(tmp_path, _runner_command(pidfile)),
        cwd=str(worktree),
        env=env,
    )
    procs.append(wrapper)
    runner, child = _wait_for_pids(pidfile)
    pids.extend([runner, child])

    found = _pids_in(pt.snapshot(wrapper.pid, CID, str(worktree)))

    assert runner not in found


@linux_only
def test_snapshot_recognises_the_wrapper_copied_to_another_directory(
    started, tmp_path, wrap_configured
):
    procs, pids = started
    copy_dir = tmp_path / "elsewhere"
    copy_dir.mkdir()
    copied = copy_dir / "agent_exit_wrapper.py"
    shutil.copy(WRAPPER, copied)
    pidfile = tmp_path / "pids"
    wrapper = subprocess.Popen(
        _wrapper_argv(tmp_path, _runner_command(pidfile), wrapper=copied)
    )
    procs.append(wrapper)
    runner, child = _wait_for_pids(pidfile)
    pids.extend([runner, child])

    assert runner not in _pids_in(pt.snapshot(wrapper.pid, None, None))


@linux_only
def test_snapshot_omits_the_runner_of_a_real_staged_wrapped_launch(
    started, tmp_path, wrap_configured, monkeypatch
):
    host = tmp_path / "host"
    monkeypatch.setattr(host_state, "_ROOT", host)
    monkeypatch.setenv("PIPELINE_SCAN_SIGNALS_AT_SOURCE", "1")
    monkeypatch.setenv("PIPELINE_EVENT_BUS", "nats")
    monkeypatch.setenv("PIPELINE_ADVANCE_MODE", "queue")
    monkeypatch.setenv("PIPELINE_AGENT_CALLBACK_URL", "http://127.0.0.1:9/x")
    procs, pids = started
    pidfile = tmp_path / "pids"
    with callback_launch.staged("p", "s", 1) as launch:
        assert launch is not None
        argv = callback_launch.wrap_command(
            _runner_command(pidfile), role="dispatch", mode="local", sandbox="none"
        )
    wrapper = subprocess.Popen(argv)
    procs.append(wrapper)
    runner, child = _wait_for_pids(pidfile)
    pids.extend([runner, child])

    assert argv[2] == str(WRAPPER)
    assert runner not in _pids_in(pt.snapshot(wrapper.pid, None, None))


@linux_only
def test_runner_that_outlives_the_grace_period_is_not_killed_by_stop(
    started, tmp_path, wrap_configured
):
    procs, pids = started
    pidfile = tmp_path / "pids"
    marker = tmp_path / "cleaned"
    wrapper = subprocess.Popen(
        _wrapper_argv(tmp_path, _runner_command(pidfile, SLOW_CLEANUP_RUNNER, str(marker), "1.0"))
    )
    procs.append(wrapper)
    runner, child = _wait_for_pids(pidfile)
    pids.extend([runner, child])

    tree = pt.snapshot(wrapper.pid, None, None)
    os.kill(wrapper.pid, signal.SIGTERM)
    pt.stop(tree, grace_seconds=0.3)

    assert _is_running(runner)
    assert _wait_until(marker.exists)


@linux_only
def test_stop_path_through_dispatch_spawn_lets_the_runner_clean_up(
    started, tmp_path, wrap_configured
):
    procs, pids = started
    pidfile = tmp_path / "pids"
    marker = tmp_path / "cleaned"
    worktree = tmp_path / "wt"
    worktree.mkdir()
    env = {"PATH": os.environ.get("PATH", ""), "PIPELINE_CORRELATION_ID": CID}
    wrapper = subprocess.Popen(
        _wrapper_argv(tmp_path, _runner_command(pidfile, SLOW_CLEANUP_RUNNER, str(marker), PAST_GRACE_S)),
        cwd=str(worktree),
        env=env,
    )
    procs.append(wrapper)
    runner, child = _wait_for_pids(pidfile)
    pids.extend([runner, child])

    dspawn._stop_launched_agent(wrapper.pid, correlation_id=CID, worktree=str(worktree))

    assert _wait_until(marker.exists)


@linux_only
def test_checkpoint_termination_lets_the_runner_clean_up(
    started, tmp_path, wrap_configured, plan_dir, monkeypatch
):
    monkeypatch.setattr(pcheckpoint, "_snapshot_agent_log", lambda *a, **k: None)
    procs, pids = started
    pidfile = tmp_path / "pids"
    marker = tmp_path / "cleaned"
    worktree = tmp_path / "ocn-07"
    worktree.mkdir()
    _init_repo(worktree)
    (worktree / "wip.txt").write_text("uncommitted work\n")
    env = {"PATH": os.environ.get("PATH", ""), "PIPELINE_CORRELATION_ID": CID}
    wrapper = subprocess.Popen(
        _wrapper_argv(tmp_path, _runner_command(pidfile, SLOW_CLEANUP_RUNNER, str(marker), PAST_GRACE_S)),
        cwd=str(worktree),
        env=env,
    )
    procs.append(wrapper)
    runner, child = _wait_for_pids(pidfile)
    pids.extend([runner, child])
    story = {
        "worktree": str(worktree),
        "correlation_id": CID,
        "status": "running",
        "pid": wrapper.pid,
        "last_commit": "",
    }
    manifest = {"stories": {"S1": story}}

    _terminate_and_checkpoint(
        manifest,
        "P1",
        "S1",
        story,
        pid=wrapper.pid,
        step="interrupted",
        summary="operator stop",
    )

    assert _wait_until(marker.exists)
