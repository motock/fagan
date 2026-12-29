"""Commands a story requires to pass before the local agent may end a run as done.

``LOCAL_AGENT_VERIFY_COMMANDS`` is a JSON list of shell commands (the story's
``verify_commands``). Both loops call ``reject_done_for_verify`` just before every
path that ends a run as done. The commands run here, in the agent's own process
and worktree, with the rights of its bash tool; never in the scheduler.

All commands of one attempt share ``VERIFY_BUDGET_SECONDS``. That budget plus the
2700-second run limit stays below the 3600-second dispatch watchdog.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path

from pipeline.config import VERIFY_FAILED_MARKER

VERIFY_ENV = "LOCAL_AGENT_VERIFY_COMMANDS"
VERIFY_BUDGET_SECONDS = 600
VERIFY_OUTPUT_CHARS = 3000


def verify_commands() -> list[str]:
    """The commands to run, or [] when the variable is unset or not a list of strings."""
    try:
        value = json.loads(os.environ.get(VERIFY_ENV) or "[]")
    except ValueError:
        return []
    if not isinstance(value, list) or not all(isinstance(c, str) for c in value):
        return []
    return value


def run_verify_commands(cwd: Path, commands: list[str]) -> tuple[str, str] | None:
    """Run ``commands`` in order under one shared time budget.

    Returns None when every command exits 0, else ``(command, output_tail)`` for
    the first one that failed. Running out of the budget is a failure that says so.
    """

    def run_one(command: str, timeout: float) -> tuple[bool, str]:
        proc = subprocess.Popen(
            ["bash", "-c", command], cwd=cwd, text=True, errors="replace",
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
        )
        try:
            output, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            output, _ = proc.communicate()
            return False, output or ""
        return proc.returncode == 0, output or ""

    deadline = time.monotonic() + VERIFY_BUDGET_SECONDS
    for command in commands:
        remaining = deadline - time.monotonic()
        passed, output = (False, "") if remaining <= 0 else run_one(command, remaining)
        if passed:
            continue
        if time.monotonic() >= deadline:
            output += f"\n[verify budget of {VERIFY_BUDGET_SECONDS}s used up]"
        return command, output[-VERIFY_OUTPUT_CHARS:]
    return None


def reject_done_for_verify(origin: dict, st, step: int, commit):
    """Gate a done on the story's commands.

    Returns None when there are none or all pass. On a failure it tells the model
    the command and its output and returns "break"; at REWORK_SUITE_REJECT_CAP
    failures it commits the work through ``commit``, prints the marker as the last
    line and returns 2.
    """
    commands = verify_commands()
    failure = run_verify_commands(origin["CWD"], commands) if commands else None
    if failure is None:
        return None
    command, tail = failure
    st.verify_rejections += 1
    if st.verify_rejections >= origin["REWORK_SUITE_REJECT_CAP"]:
        if origin["worktree_dirty"]():
            commit("wip: verify command failed")
        print(f"[step {step}] verify command failed {st.verify_rejections} times — parking",
              flush=True)
        print(f"{VERIFY_FAILED_MARKER} {command}", flush=True)
        return 2
    print(f"[step {step}] done rejected — verify command failed: {command}", flush=True)
    st.messages.append({"role": "user", "content": (
        f"done was rejected: this story requires `{command}` to pass and it failed.\n"
        f"Output (last {VERIFY_OUTPUT_CHARS} characters):\n{tail}\n\n"
        "Fix the cause, run the command yourself, and call done again once every "
        "listed command exits 0.")})
    return "break"
