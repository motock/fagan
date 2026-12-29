"""Git/WIP/suite impls extracted from the local dispatch agent module (LA-GIT).

The five functions below were moved VERBATIM from the agent module
(git, exclude_runtime_artifacts, worktree_dirty, auto_wip_commit,
_full_suite_result), renamed to ``<name>_impl`` with ``origin`` added as the
first parameter.

Why ``origin``: the agent module is file-execed under MULTIPLE module
names in one pytest process (the shared test helper's "local_agent",
test_dropped_top_level_vars' "local_agent_dropped_vars", the acceptance
fixtures' per-param variants). A proxy resolving one canonical sys.modules
name cannot route to the right instance. Each delegating wrapper in the
agent module therefore passes its own module's ``globals()`` dict,
and every agent-module-owned free variable below is read as
``origin["NAME"]`` at call time. ``monkeypatch.setattr(mod, "NAME", fake)``
writes into that same dict, so both reads AND re-binds land on the instance
the test actually patched (the refined variant of pipeline/service.py's
``_ServerRef`` call-time-resolution pattern).

This module imports ONLY the stdlib — it must never import the agent module
or its config module (no cycles, ever).

``_baseline_only_failures`` below was added after that move and is not one of
the verbatim relocations.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from pipeline.test_scope_run import agent_scoped_test_argv
from scripts.local_agent_verify import run_verify_commands, verify_commands


def git_impl(origin, *args):
    return subprocess.run(["git", *args], check=False, cwd=origin["CWD"], capture_output=True, text=True)


def exclude_runtime_artifacts_impl(origin) -> None:
    """Keep dispatch runtime junk out of git. agent.log lives *inside* the
    worktree and is written live, so without this it would (a) make the tree
    perpetually "dirty" — tripping commit-enforcement on every `done` — and
    (b) get swept into commits by `git add -A` and carried into the eventual
    merge. Same for pytest's __pycache__/*.pyc. Written to git's real
    info/exclude path, which `git rev-parse --git-path` resolves correctly
    whether .git is a directory (plain repo) or a file (a `git worktree`)."""
    rel = origin["git"]("rev-parse", "--git-path", "info/exclude").stdout.strip()
    if not rel:
        return
    if os.path.isabs(rel):
        path = Path(rel)
    elif (origin["CWD"] / ".git").is_dir() and not rel.startswith(".git"):
        # git returned a path relative to the git dir (e.g. "info/exclude");
        # resolve it against the .git directory under the worktree root.
        path = origin["CWD"] / ".git" / rel
    else:
        path = origin["CWD"] / rel
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = path.read_text() if path.exists() else ""
        additions = [p for p in ("agent.log", "__pycache__/", "*.pyc", ".agent_transcript.json", ".agent_done", ".agent_done.tmp", ".agent_done.consumed") if p not in existing]
        if additions:
            path.write_text(existing + ("\n" if existing and not existing.endswith("\n") else "")
                            + "\n".join(additions) + "\n")
    except OSError:
        pass


def worktree_dirty_impl(origin) -> bool:
    return bool(origin["git"]("status", "--porcelain").stdout.strip())


_NEVER_COMMITTED = (
    ".agent_checkpoint",
    ".agent_checkpoint.claimed",
    ":(glob).agent_checkpoint.*.tmp",
    ".agent_checkpoint.tmp",
    ".agent_usage",
    ":(glob).agent_usage.*.claimed",
    ":(glob)**/.agent_scratchpad*.md",
    ".agent_scratchpad.md",
    "agent.log",
    ".agent_transcript.json",
)


def auto_wip_commit_impl(origin, reason: str) -> None:
    origin["git"]("add", "-A")
    # Unstage the agent's bookkeeping files: a repository that does not ignore
    # them would otherwise commit and push them. The exit code is ignored: a
    # path with nothing staged is not an error.
    origin["git"]("reset", "-q", "--", *_NEVER_COMMITTED)
    origin["git"]("commit", "-m", f"WIP ({reason})")


def _full_suite_result_impl(origin) -> tuple[bool, str, str | None]:
    """Run the FULL worktree suite (unscoped), for the L1 CI-fail-rework
    done-gate. Mirrors the merge gate's _ci_status_stub runner
    (tests/benchmark/harness.py:623) and the oracle variant's helper:
    detect_test_command + the heavy lock, run the detected command verbatim
    (no acceptance scoping - this agent has no acceptance oracle), return
    (passed, tail[-500:], gate). No detectable test command -> (True, '', None) (nothing
    to fail). Kept in sync with the oracle variant's _full_suite_result.

    Mode 40: once tests pass, also run detect_lint_command (if the repo has
    one) and fold a lint failure into the same (False, tail, 'lint') result - the
    live incident that motivated this was an agent exiting DONE with a
    green suite but a lint-failing CI, because nothing local ever checked
    lint before this. No detected lint command -> unchanged (True, '', None).
    """
    p = origin["p"]
    test_dir, test_cmd = p.detect_test_command(origin["CWD"])
    if not test_cmd:
        return True, "", None
    scoped = agent_scoped_test_argv(origin["CWD"], test_dir, test_cmd, os.environ.get("LOCAL_AGENT_TEST_SCOPE"))
    argv = test_cmd if scoped is None else scoped
    needs_heavy = bool(argv) and p._is_heavy(argv)

    def _run_once():
        if needs_heavy:
            with p._heavy_lock():
                return subprocess.run(argv, check=False, cwd=test_dir, capture_output=True, text=True)
        return subprocess.run(argv, check=False, cwd=test_dir, capture_output=True, text=True)

    r = _run_once()
    if r.returncode != 0:
        # A red suite is re-run ONCE before it rejects done: a green retry
        # proves the failure was not this story's change (a stale recorded
        # failure, a flake, or a transient collision with another agent's
        # run), so it must not reject. A reproducible failure still rejects,
        # with the FIRST run's tail (it carries the real failure text) -
        # unless every failure in it was already failing in the pre-dispatch
        # baseline snapshot (see _baseline_only_failures).
        retry = _run_once()
        if retry.returncode != 0 and not _baseline_only_failures(origin, r.stdout):
            return False, (r.stdout + r.stderr)[-500:], "test"
    lint = p.detect_lint_command(origin["CWD"])
    if lint is not None:
        lint_dir, lint_cmd = lint
        lr = subprocess.run(lint_cmd, check=False, cwd=lint_dir, capture_output=True, text=True)
        if lr.returncode != 0:
            return False, (lr.stdout + lr.stderr)[-500:], "lint"
    return True, "", None


def _baseline_only_failures(origin, stdout: str) -> bool:
    """Whether every failure in ``stdout`` was already failing in the
    pre-dispatch baseline snapshot recorded for this worktree.

    dispatch.py writes that snapshot's failing node ids into
    ``.dispatch_baseline_test_checked`` before the agent's first run. A rework
    round on a repo with pre-existing, unrelated failures could otherwise never
    reach a green full suite: it would keep rejecting ``done`` until the
    suite-reject cap parked it, even though the tick grading that same round
    exempts exactly those failures.

    Fails closed on every unjustifiable case - no marker, a legacy "ok" marker,
    an unreadable or empty baseline, or a single failure the baseline does not
    also name - so a baseline we cannot read exempts nothing.
    """
    try:
        payload = json.loads(
            (Path(origin["CWD"]) / ".dispatch_baseline_test_checked").read_text(
                encoding="utf-8"
            )
        )
        baseline_ids = set(payload["failed_node_ids"])
    except Exception:  # noqa: BLE001 - an unreadable baseline exempts nothing
        return False
    if not baseline_ids:
        return False
    try:
        run_ids = origin["p"].failed_node_ids(stdout)
    except Exception:  # noqa: BLE001 - an unparseable run exempts nothing
        return False
    return bool(run_ids) and set(run_ids) <= baseline_ids

_TEST_FILE_PREFIXES = ('test_',)
def _changed_production_paths(paths: list[str]) -> list[str]:
    """Return the entries of ``paths`` that are production files.

    A path is NOT production when it is empty, lies under a ``tests/``
    directory at any depth, has a basename starting with ``test_`` or equal
    to ``conftest.py``, or has any path component starting with ``.`` (the
    agent's runtime artifacts: ``.agent_scratchpad.md``,
    ``.agent_transcript.json``, ``.dispatch_baseline_test_checked``).
    Order is preserved.
    """
    if not paths:
        return []
    result: list[str] = []
    for p in paths:
        if not p or not p.strip():
            continue
        parts = p.split("/")
        # skip any component starting with '.'
        if any(part.startswith(".") for part in parts):
            continue
        # skip any component equal to 'tests'
        if any(part == "tests" for part in parts):
            continue
        base = parts[-1]
        if base == "conftest.py":
            continue
        if any(base.startswith(prefix) for prefix in _TEST_FILE_PREFIXES):
            continue
        result.append(p)
    return result


def _step_cap_auto_done_impl(origin) -> bool:
    """Whether a run that reached the step cap already finished its work.

    True only when BOTH hold:
    1. the branch changes at least one production file relative to its
       merge-base with the default branch, and
    2. ``origin["_full_suite_result"]()`` reports the full suite and lint
       green (its first tuple element is truthy).
    Fails closed: any unresolvable base or git error returns False.
    """
    try:
        refs = ("origin/HEAD", "origin/main", "origin/master", "main", "master")
        base = None
        for ref in refs:
            res = origin["git"]("merge-base", "HEAD", ref)
            if res.returncode == 0:
                out = res.stdout.strip()
                if out:
                    base = out
                    break
        if not base:
            return False
        diff_res = origin["git"]("diff", "--name-only", base, "HEAD")
        if diff_res.returncode != 0:
            return False
        paths = [line.strip() for line in diff_res.stdout.splitlines()]
        prod = _changed_production_paths(paths)
        if not prod:
            return False
        if not origin["_full_suite_result"]()[0]:
            return False
        commands = verify_commands()
        return not commands or run_verify_commands(origin["CWD"], commands) is None
    except Exception:  # noqa: BLE001 - any failure checking the suite result reports not-green, the safe answer for the caller
        return False

