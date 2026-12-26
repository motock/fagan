"""Detached merge-gate re-verify job.

The merge gate re-runs a story's acceptance oracle and build against its
rebased worktree (:func:`pipeline.ci._reverify_acceptance` and
:func:`pipeline.ci._reverify_build`).  Running them inline holds the plan lock
and the whole scheduler pass for the duration of the suite - minutes for a
story with no acceptance fixture, where the gate re-runs the full suite.  This
module moves that work into a detached job: the caller starts it, keeps its
tick, and polls :func:`collect_merge_reverify` for the result.

Two invariants shape the design:

* **A job that dies without a result is a harness error, never a red suite.**
  A missing, unparsable, or unrecognised result reports ``state == "error"``;
  only the job itself can report ``"fail"``, and only for a red gate.
* **The child runs from the control plane's own source root.**  The scheduler
  runs as ``python -m pipeline.scheduler_daemon`` from its checkout, so ``-m``
  puts the cwd first on ``sys.path``.  A child started inside a story worktree
  of this repository would import that branch's unreviewed ``pipeline``
  package; the worktree therefore travels as an argument, never as the cwd.

The job never writes the manifest.  It reports ``last_test_check`` (which
``_reverify_acceptance`` updates on its in-memory copy of the story only) so
the caller can copy it back under the plan lock.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pipeline
from pipeline import job_watch, process_liveness
from pipeline.actor import (
    SYSTEM_SCHEDULER,
    bind_correlation_id,
    bind_namespace,
    bind_principal,
    current_namespace,
    new_correlation_id,
)
from pipeline.grade_tree import (
    GradeTreeError,
    checked_tree,
    clean_tree,
    clean_tree_mode,
)
from pipeline.job_dirs import job_dir_under, make_job_dir
from pipeline.namespace_guard import audit_refusal, read_plan_namespace
from pipeline.parsers import _validate_key

from . import bound_records
from . import instance as instance_identity

logger = logging.getLogger("pipeline")

__all__ = [
    "cancel_merge_reverify",
    "collect_merge_reverify",
    "detached_enabled",
    "main",
    "start_merge_reverify",
]

ENV_VAR = "PIPELINE_MERGE_REVERIFY_DETACHED"
LOG_TAIL_CHARS = 2000
_VALID_STATES = frozenset({"pass", "fail", "error"})
# The job kinds share this module and differ only in their result directory:
# a local-checks job never deletes a re-verify job's result, or the reverse.
JOB_KINDS = frozenset({"merge_reverify", "merge_local_checks"})


def detached_enabled() -> bool:
    """Whether the merge gate should run detached instead of inline.

    False under pytest for the same reason the detached-grade primitives are
    only exported outside pytest (``pipeline/story_status.py``): pre-existing
    merge-gate tests pin the synchronous call sequence of
    ``_reverify_acceptance``/``_reverify_build``.  Operators can also force the
    synchronous path with ``PIPELINE_MERGE_REVERIFY_DETACHED=0``.

    Both inputs are read on every call, so a test (or an operator shell) can
    flip the environment between calls.
    """
    if "pytest" in sys.modules:
        return False
    return os.environ.get(ENV_VAR) != "0"


# ---------------------------------------------------------------------------
# Start / poll / cancel
# ---------------------------------------------------------------------------


def start_merge_reverify(
    plan_name: str,
    story_key: str,
    worktree: str,
    state_root: Path,
    *,
    kind: str = "merge_reverify",
    with_lint: bool = False,
) -> dict:
    """Spawn the detached job and return its handle.

    Returns ``{"pid", "instance", "result_path", "log_path", "started_at"}``; ``started_at``
    is an aware ISO-8601 UTC timestamp the caller feeds back to
    :func:`collect_merge_reverify` for the timeout budget.

    ``kind`` names the job directory (``state_root / kind / story_key``);
    ``with_lint`` makes the child also run the repo's lint gate.

    Raises ``ValueError`` (naming the argument, never its value) for an unknown
    ``kind``, a key that could traverse a path, or a worktree that is not an
    existing directory.
    """
    if kind not in JOB_KINDS:
        raise ValueError("invalid kind")
    try:
        _validate_key(plan_name)
    except ValueError:
        raise ValueError("invalid plan_name") from None
    try:
        _validate_key(story_key)
    except ValueError:
        raise ValueError("invalid story_key") from None
    if not Path(worktree).is_dir():
        raise ValueError("worktree must be an existing directory")

    # Resolve before use: PYTHONPYCACHEPREFIX is interpreted by the child, and
    # a relative value would be resolved against the child's cwd (the control
    # plane's source root) rather than the caller's.
    base = (Path(state_root) / kind).resolve()
    job_dir = job_dir_under(base, story_key, current_namespace())
    # The result and the log carry story paths and test output: the directory
    # is private to its owner, namespace levels included.
    make_job_dir(base, job_dir)
    result_path = job_dir / "result.json"
    log_path = job_dir / "job.log"
    pycache_dir = job_dir / "pycache"
    # Delete any previous result BEFORE the child starts: a stale "pass" left
    # behind by an earlier run must never be mistaken for this run's verdict.
    result_path.unlink(missing_ok=True)
    # Same reasoning for the bytecode cache.  The job directory is keyed by
    # story, so back-to-back jobs for one story share this path; a prefix left
    # by the previous job could still hold a .pyc whose mtime-and-size stamp
    # matches the commit this job grades (see the Popen call below).
    shutil.rmtree(pycache_dir, ignore_errors=True)

    argv = [
        sys.executable,
        "-m",
        "pipeline.merge_reverify",
        plan_name,
        story_key,
        worktree,
        str(result_path),
    ]
    if with_lint:
        argv.append("--lint")
    # The tick that spawns this job is bound to the plan's namespace; without
    # the flag the child binds nothing, reads the default partition, finds no
    # manifest for a team plan and never returns a verdict.  The default
    # namespace is left implicit so the argv of default-namespace jobs is
    # unchanged.
    from app.credentials import is_default_namespace

    namespace = current_namespace()
    if not is_default_namespace(namespace):
        argv.append(f"--namespace={namespace}")
    with open(log_path, "ab") as log_file:
        proc = subprocess.Popen(
            argv,
            cwd=Path(pipeline.__file__).resolve().parent.parent,
            # Give the grading child its own bytecode cache.  The worktree it
            # grades is rebased in place and reused across commits, and CPython
            # validates a .pyc on the source's mtime truncated to whole seconds
            # plus its size - so a rebase that rewrites a test to the same byte
            # length inside one second leaves the worktree's __pycache__ entry
            # acceptable and the child would run the previous commit's compiled
            # test, reporting "pass" for a red suite while naming the new sha.
            # A prefix under this job's directory never names the worktree, so
            # the worktree's own cache can never be consulted.
            env={
                **os.environ,
                "PYTHONPYCACHEPREFIX": str(pycache_dir),
            },
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
        )
    job_watch.register(plan_name, story_key, str(result_path))
    return {
        "pid": proc.pid,
        "instance": instance_identity.instance_id(),
        "result_path": str(result_path),
        "log_path": str(log_path),
        "started_at": _now().isoformat(),
    }


def _now() -> datetime:
    """Current time as an aware UTC datetime (patched in tests)."""
    return datetime.now(UTC)


def _pid_alive(pid: int) -> bool:
    """True while *pid* is a live, non-zombie process.

    ``os.kill(pid, 0)`` succeeds for zombie (defunct) processes too, so the
    ``ps`` stat column is checked as well - a zombie has exited and its result
    (if any) is already on disk.  A probe that cannot answer (permission
    denied, ``ps`` missing) counts as alive: assuming death would let the
    caller reject a job that may still be running.
    """
    try:
        os.kill(pid, 0)
        ps = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat="],
            check=False,
            capture_output=True,
            text=True,
        )
        stat = ps.stdout.strip()
        if not stat or stat.startswith("Z"):
            return False
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, subprocess.SubprocessError):
        return True
    return True


def _parse_started_at(job: dict) -> datetime | None:
    """The job's start time as an aware UTC datetime, or None if unreadable."""
    raw = job.get("started_at")
    if not isinstance(raw, str):
        return None
    try:
        started = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if started.tzinfo is None:
        return started.replace(tzinfo=UTC)
    return started


def _log_tail(log_path: Any) -> str:
    try:
        return Path(str(log_path)).read_text(errors="replace")[-LOG_TAIL_CHARS:]
    except OSError:
        return ""


def _no_result(job: dict) -> dict:
    return {
        "state": "error",
        "error": "merge re-verify exited without a result",
        "log_tail": _log_tail(job.get("log_path", "")),
    }


def _timed_out(timeout_s: float) -> dict:
    return {
        "state": "error",
        "error": f"merge re-verify timed out after {timeout_s:g}s",
        "timed_out": True,
    }


def collect_merge_reverify(job: dict, timeout_s: float) -> dict | None:
    """Return the job's result once it finishes, else None.

    ``None`` means "still running, keep polling".  A job past ``timeout_s`` is
    SIGTERM'd as a process group and reported as a timed-out error; a job that
    exited without a usable result is reported as an error too - never as a
    failed gate.

    ``job`` is never mutated: the caller's ``started_at`` stays the real start
    time, so a second poll still sees the original age (and kills/reports
    again) instead of looking freshly started.
    """
    pid = job.get("pid")
    instance = job.get("instance")
    if isinstance(pid, int) and process_liveness.is_running_for(pid, instance, _pid_alive):
        started = _parse_started_at(job)
        age = (_now() - started).total_seconds() if started else None
        # A backwards clock (negative age) and an age exactly at the budget do
        # not time out: only a job strictly older than timeout_s does.
        if age is None or age <= timeout_s:
            return None
        # A job another instance recorded is dropped, never signalled.
        if process_liveness.may_signal(instance):
            try:
                os.killpg(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        return _timed_out(timeout_s)

    result_path = job.get("result_path")
    if not result_path:
        return _no_result(job)
    try:
        data = json.loads(Path(str(result_path)).read_text())
    except (OSError, ValueError):
        return _no_result(job)
    if not isinstance(data, dict) or data.get("state") not in _VALID_STATES:
        return _no_result(job)
    return data


def cancel_merge_reverify(job: dict) -> None:
    """Best-effort stop of a detached job; never raises.

    The job has no agent descendants, so killing its process group is safe.
    """
    pid = job.get("pid") if isinstance(job, dict) else None
    if not isinstance(pid, int):
        return
    instance = job.get("instance")
    # Another instance's process group is never signalled, so there is nothing to stop here.
    if not process_liveness.may_signal(instance):
        return
    try:
        alive = _pid_alive(pid)
    except Exception as exc:  # noqa: BLE001 - cancel is best-effort by contract
        logger.debug(
            "pid liveness probe failed; skipping cancel (%s)",
            type(exc).__name__,
        )
        return
    if not alive:
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        # The process group is already gone (or not signalable): nothing to
        # stop, and a cancel must never raise into the caller's tick.
        return


# ---------------------------------------------------------------------------
# The job body (``python -m pipeline.merge_reverify``)
# ---------------------------------------------------------------------------


def _write_result(result_path: str, result: dict) -> None:
    """Write *result* atomically with mode 0600."""
    directory = Path(result_path).parent
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".result.", suffix=".tmp", dir=str(directory))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(result, fh)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, result_path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def tests_check(acceptance: dict[str, Any]) -> str:
    """The ``checks["tests"]`` value for an acceptance re-verify answer.

    ``none`` is a story with no acceptance block: the suite is left to PR CI.
    """
    state = acceptance.get("state")
    return state if state in ("pass", "none") else "skipped"


def build_check(build: dict[str, Any]) -> str:
    """The ``checks["build"]`` value for a build re-verify answer.

    ``none`` with no error is a repository with no build command. A disabled
    build gate also answers ``none``, but with an error, so it stays ``skipped``.
    """
    if build.get("state") == "none" and not build.get("error"):
        return "none"
    return "pass" if build.get("state") == "pass" else "skipped"


def _run_checks(
    story: dict,
    story_key: str,
    tree: str,
    settings: Any,
    with_lint: bool,
    result: dict[str, Any],
) -> None:
    """Run the acceptance, build and (optionally) lint steps in *tree*, filling *result*."""
    from pipeline import ci as _ci
    from pipeline import server

    acc = _ci._reverify_acceptance(story, tree, story_key, settings=settings)
    # Read AFTER the call: _reverify_acceptance refreshes this field on its
    # in-memory copy of the story, and the caller copies that fresh value
    # back into the manifest under the plan lock.
    result["last_test_check"] = story.get("last_test_check")
    if acc.get("state") == "fail":
        result["state"] = "fail"
        result["error"] = "acceptance reverify fail: " + acc.get("error", "")
        result["checks"]["tests"] = "fail"
    else:
        result["checks"]["tests"] = tests_check(acc)
        build = _ci._reverify_build(tree, settings=settings)
        if build.get("state") == "fail":
            result["state"] = "fail"
            result["error"] = "build reverify fail: " + build.get("error", "")
            result["checks"]["build"] = "fail"
        else:
            result["checks"]["build"] = build_check(build)
    if with_lint and result["state"] == "pass":
        lint = server._run_lint_gate(Path(tree), dict(os.environ))
        if lint is None:
            result["checks"]["lint"] = "not configured"
        elif lint.get("returncode") != 0:
            result["state"] = "fail"
            result["error"] = "lint reverify fail"
            result["checks"]["lint"] = "fail"
        else:
            result["checks"]["lint"] = "pass"


def _clean_copy_check(
    story: dict,
    story_key: str,
    worktree: str,
    settings: Any,
    with_lint: bool,
    decided: dict[str, Any],
) -> dict[str, Any]:
    """Run the checks in a clean copy and compare them with the deciding result.

    Every exception is recorded as ``state: "error"``; this never changes
    *decided*.
    """
    started = time.monotonic()
    shadow: dict[str, Any] = {
        "state": "pass",
        "error": "",
        "sha": decided.get("sha"),
        "last_test_check": None,
        "checks": {"tests": "skipped", "build": "skipped", "lint": "skipped"},
    }
    try:
        story_copy = copy.deepcopy(story)
        with clean_tree(story_copy, worktree, settings) as tree:
            _run_checks(story_copy, story_key, tree, settings, with_lint, shadow)
    except GradeTreeError as exc:
        shadow["state"] = "error"
        shadow["error"] = exc.code
    except Exception as exc:  # noqa: BLE001 - a failed clean copy is recorded, never raised
        shadow["state"] = "error"
        shadow["error"] = f"clean copy raised {type(exc).__name__}"
    return {
        "state": shadow["state"],
        "error": shadow["error"],
        "checks": shadow["checks"],
        "agrees": shadow["state"] == decided["state"],
        "seconds": round(time.monotonic() - started, 3),
        "sha": decided.get("sha"),
    }


def _exit_on_sigterm(signum: int, frame: Any) -> None:
    raise SystemExit(128 + signum)


def main(argv: list[str] | None = None) -> int:
    """Run one detached re-verify and write its result; 0 on a verdict, else 1.

    Usage: ``python -m pipeline.merge_reverify <plan> <story_key> <worktree>
    <result_path> [--lint] [--namespace=<value>]``.  ``0`` covers both a green
    gate (``state == "pass"``) and a red one (``state == "fail"``); ``1`` means
    the job itself failed (``state == "error"``) or the invocation was bad.
    ``--lint`` also runs the repo's lint gate and reports it under
    ``checks["lint"]``.  ``--namespace`` names the namespace the spawning tick
    was bound to; without it the plan is read from the default namespace.  A
    namespace the plan does not hold is refused as an error.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 4:
        return 1
    plan_name, story_key, worktree, result_path = args[:4]
    options = args[4:]
    with_lint = bool(options) and options[0] == "--lint"
    if with_lint:
        options = options[1:]
    requested: str | None = None
    if options and options[0].startswith("--namespace="):
        requested = options[0][len("--namespace=") :]
        options = options[1:]
    if options:
        return 1

    result: dict[str, Any] = {
        "state": "pass",
        "error": "",
        "sha": None,
        "last_test_check": None,
        "checks": {"tests": "skipped", "build": "skipped", "lint": "skipped"},
    }
    story: dict | None = None
    # A job stopped by its timeout still removes its clean copy.
    previous_handler = signal.signal(signal.SIGTERM, _exit_on_sigterm)
    try:
        # Imported inside the function: pipeline.server pulls in this package's
        # heavy modules, and this module must stay importable on its own.
        from pipeline import server
        from pipeline.ci import context_from_manifest

        # Identity is re-bound here (SYSTEM_SCHEDULER + a fresh correlation id)
        # so the child's records and policy decisions look exactly like the
        # scheduler's own.
        with bind_principal(SYSTEM_SCHEDULER), bind_correlation_id(new_correlation_id()):
            namespace, reason = read_plan_namespace(plan_name, requested)
            if reason is not None:
                audit_refusal(reason)
                result["state"] = "error"
                result["error"] = reason
            else:
                with bind_namespace(namespace):
                    manifest = bound_records.get_manifest(server._store, plan_name)
                    if manifest is None:
                        raise FileNotFoundError(f"no manifest for plan {plan_name!r}")
                    story = manifest["stories"][story_key]
                    result["sha"] = subprocess.run(
                        ["git", "rev-parse", "HEAD"],
                        cwd=worktree,
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout.strip()

                    settings = context_from_manifest(manifest)
                    with checked_tree(story, worktree, settings) as tree:
                        _run_checks(story, story_key, tree, settings, with_lint, result)
                    if Path(worktree).is_dir() and clean_tree_mode(settings) == "shadow":
                        # The deciding result is on disk before the slower
                        # clean copy starts, so a stopped job still has it.
                        _write_result(result_path, result)
                        result["clean_tree_check"] = _clean_copy_check(
                            story, story_key, worktree, settings, with_lint, result
                        )
    except GradeTreeError as exc:
        result["state"] = "error"
        result["error"] = exc.code
        if story is not None:
            result["last_test_check"] = story.get("last_test_check")
    except Exception as exc:  # noqa: BLE001 - the job must always write a result; the class name is recorded in it
        # The class name alone: exception text can carry tokens, payloads and
        # paths, and this result is logged and surfaced to operators.
        result["state"] = "error"
        result["error"] = f"merge re-verify raised {type(exc).__name__}"
        if story is not None:
            result["last_test_check"] = story.get("last_test_check")
    finally:
        signal.signal(signal.SIGTERM, previous_handler)

    _write_result(result_path, result)
    return 0 if result["state"] in {"pass", "fail"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
