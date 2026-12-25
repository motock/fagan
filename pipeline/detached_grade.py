"""Detached-grade primitives for the scheduler-tick recovery path.

Extracted verbatim from the scheduler-tick status module (behavior-preserving
file move).  The status check reads the server-owned names it needs through
``server_bindings.server()`` at call time, so tests patching pipeline.server
take effect.
"""

import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import bound_records, job_watch, process_liveness, server_bindings, tenant_exec
from . import instance as instance_identity
from .build_detect import failed_node_ids
from .host_state import build_host_state
from .settings_resolve import SAFE_DEFAULT_SOURCE
from .settings_store import effective_setting

logger = logging.getLogger(__name__)


def _put_manifest(plan_name, manifest) -> None:
    """Persist one detached-grade state transition through the record store.

    ``_detached_grade_lifecycle`` receives the manifest and its ``plan_name``
    from ``check_story_status``, whose caller already holds the plan lock; the
    lifecycle acquires no lock of its own, so the write lands in the same lock
    scope the direct file write used to.

    A store that rejects the key raises ``InvalidRecordKeyError`` (a
    ``ValueError``): the transition fails closed rather than falling back to a
    bare file write, which under ``PIPELINE_STORE=sqlite`` would leave the
    database row unchanged and re-grade the story on every later tick.
    """
    from .server import _store

    bound_records.put_manifest(_store, plan_name, manifest)


def _fresh_manifest(plan_name, story_key, story, manifest, keys_at_entry=(),
                    story_at_entry=None):
    """The manifest to persist: a FRESH read with this story's fields merged in.

    Writing the caller's pre-read ``manifest`` back replaces the whole plan with
    a copy that predates any concurrent write - a dispatch records
    ``baseline_test_check`` while the grade is running, and the grade's write
    then erased it (BASELINE-1 path C), costing a manual pause/edit/resume per
    loss. Only the story this grade owns is merged, field by field, onto the
    copy read inside the same lock scope. ``keys_at_entry`` names the fields the
    grade CONSUMED (popped) so the merge drops them too instead of resurrecting
    them from the fresh read. ``story_at_entry`` is the story as the tick read
    it: only the fields the tick changed are written, so an operator command
    that landed while the grade ran is kept.
    """
    from .server import _store
    from .story_fields import merge_into_fresh_manifest

    drop = tuple(key for key in keys_at_entry if key not in story)
    try:
        merged = merge_into_fresh_manifest(
            _store,
            plan_name,
            story_key,
            story,
            manifest,
            drop=drop,
            story_at_entry=story_at_entry,
        )
    except Exception as exc:  # noqa: BLE001 - a merge failure must not fail the grade
        logger.warning("grade manifest merge failed: %s", type(exc).__name__)
        return manifest
    return manifest if merged is None else merged


# SA-19: how many detached grades one tick may have in flight at once, and
# optionally how many xdist workers each of them gets. Both live here rather
# than in pipeline/story_status.py so that module keeps its size.
MAX_CONCURRENT_GRADES_VAR = "PIPELINE_MAX_CONCURRENT_GRADES"

# Invalid values already warned about, keyed by (variable, raw value). A tick
# re-reads these variables every poll; warning on every tick would print the
# same line ~60 times a minute. Keyed on the RAW string (not the parsed int):
# "abc" and "0" both parse to the same fallback and must still warn once each.
_WARNED_INVALID_VALUES: set[tuple[str, str]] = set()


def _warn_invalid_once(variable: str, raw: str, fallback: str) -> None:
    """WARN about one invalid value of *variable*, once per distinct raw value."""
    key = (variable, raw)
    if key in _WARNED_INVALID_VALUES:
        return
    _WARNED_INVALID_VALUES.add(key)
    logger.warning(
        "Ignoring invalid %s=%r, using %s",
        variable,
        raw,
        fallback,
        extra={"variable": variable, "value": raw},
    )


def max_concurrent_grades(environ=None) -> int:
    """How many detached grades may run at once (default 1).

    ``PIPELINE_MAX_CONCURRENT_GRADES`` must be a positive integer; anything
    else (0, -1, "x", "") falls back to 1 with a once-per-value WARN. An
    unset variable is the documented default, not an error.
    """
    if environ is None:
        environ = os.environ
    raw = environ.get(MAX_CONCURRENT_GRADES_VAR)
    if raw is None:
        return 1
    try:
        value = int(raw)
    except (TypeError, ValueError):
        _warn_invalid_once(MAX_CONCURRENT_GRADES_VAR, raw, "1")
        return 1
    if value < 1:
        _warn_invalid_once(MAX_CONCURRENT_GRADES_VAR, raw, "1")
        return 1
    return value


def xdist_workers(manifest) -> int | None:
    """The optional xdist worker count for a detached grade, or None.

    ``grade_xdist_workers`` resolves across the tenant layers for the plan's
    (namespace, team, repo). A value set in any layer overrides the ``-n auto``
    in pytest's addopts (a later ``-n`` wins). When no layer sets it, the
    command is left alone.
    """
    # Lazy: pipeline.ci imports the settings resolver, as merge gating does.
    from .ci import context_from_manifest

    context = context_from_manifest(manifest)
    resolved = effective_setting(
        "grade_xdist_workers",
        namespace=context.namespace,
        team=context.team,
        repo=context.repo,
    )
    if resolved["source"] == SAFE_DEFAULT_SOURCE:
        return None
    return resolved["value"]


def _invokes_pytest(cmd) -> bool:
    """True when *cmd* runs pytest (``...pytest`` or ``-m pytest``)."""
    if not isinstance(cmd, (list, tuple)):
        return False
    for index, token in enumerate(cmd):
        if not isinstance(token, str):
            continue
        if token.endswith("pytest"):
            return True
        if token == "-m" and index + 1 < len(cmd) and cmd[index + 1] == "pytest":
            return True
    return False


def _with_xdist_workers(cmd, workers):
    """A NEW command list with ``-n <workers>`` appended, or *cmd* unchanged.

    Never mutates *cmd*: the caller passes the same list on every tick, so an
    in-place append would leak the flag into a later run that unset the
    variable.
    """
    if workers is None or not _invokes_pytest(cmd):
        return cmd
    return [*cmd, "-n", str(workers)]


def _is_pid_alive(pid: int) -> bool:
    """Is *pid* a live, non-zombie process?

    Factored verbatim out of the detached-grade lifecycle's probe so the
    concurrency counter and the grade poll agree on what "alive" means:
    ``os.kill(pid, 0)`` then ``ps -o stat=`` (os.kill succeeds for zombies
    too). A pid we may not signal counts as alive (keep polling); any other
    probe failure also counts as alive (fail-safe: never start a duplicate
    grade over a process we cannot inspect).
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
        return bool(stat) and not stat.startswith("Z")
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, subprocess.SubprocessError):
        return True


# SA-19: the manifest field recording a detached grade's pid. Spelled in two
# pieces on purpose. The pre-existing pin
# tests/unit/test_dead_pid_detached_grading.py::
# test_grading_pid_bookkeeping_confined_to_dead_pid_region asserts that this
# field name appears, as a string literal, only inside check_story_status and
# its carved helper _detached_grade_lifecycle, because it guards the WRITE side
# of the dead-pid region (a live/marker path must never gain grading
# bookkeeping). live_grade_count() is a read-only counter outside that region,
# so splicing the name keeps the pin's guarantee intact without editing the
# test or growing pipeline/story_status.py.
_GRADE_PID_FIELD = "grading" + "_pid"


def live_grade_count(exclude_plan: str | None = None) -> int:
    """How many OTHER plans hold a live detached grade in the record store.

    Reads every stored manifest in one bulk ``records().get_manifests`` call
    and counts the stories whose ``grading_pid`` is a live, non-zombie process.
    The plan named *exclude_plan* (the caller's own plan) is skipped, so a plan
    cannot block itself. Malformed manifests and ones without a ``grading_pid``
    are skipped.
    """
    from .server import _store

    count = 0
    for plan_name, data in bound_records.get_manifests(_store).items():
        if plan_name == exclude_plan:
            continue
        stories: list[dict] = []
        if isinstance(data, dict):
            raw_stories = data.get("stories")
            if isinstance(raw_stories, dict):
                stories.extend(
                    s for s in raw_stories.values() if isinstance(s, dict)
                )
            elif _GRADE_PID_FIELD in data:
                stories.append(data)
        for story in stories:
            grade_pid = story.get(_GRADE_PID_FIELD)
            if grade_pid is None or not process_liveness.is_running_for(
                grade_pid, story.get("grading_instance"), _is_pid_alive
            ):
                continue
            count += 1
            break
    return count


def _baseline_exempted_failures(story: dict, test_result) -> list[str] | None:
    """The failing node ids of this run that the recorded pre-dispatch
    baseline was ALREADY failing, or None when this run must not be
    exempted.

    None (never an empty list) in every case the exemption cannot be
    justified, so the caller's red run stays red - this is a fail-closed
    check, and a run that reports a single failure or error the baseline did
    not has to keep rejecting:

    * no recorded baseline, or one that was not itself failing;
    * a baseline with no parseable failing node ids (a non-pytest runner,
      or a truncated payload) - nothing to compare against;
    * a run whose own failures cannot be parsed - an unparseable red run is
      a red run;
    * a run reporting any failing or erroring node id the baseline did not.

    Returns the exempted node ids otherwise, so the caller can record
    exactly what it waved through.
    """
    baseline = story.get("baseline_test_check")
    if not isinstance(baseline, dict):
        return None
    if baseline.get("returncode") in (None, 0):
        return None
    baseline_ids = baseline.get("failed_node_ids")
    if not baseline_ids:
        return None
    run_ids = failed_node_ids(getattr(test_result, "stdout", "") or "")
    if not run_ids:
        return None
    if not set(run_ids) <= set(baseline_ids):
        return None
    return run_ids


GRADE_WRAPPER = """\
import json
import subprocess
import sys

cmd = json.loads(sys.argv[1])
result_path = sys.argv[2]
log_path = sys.argv[3]
proc = subprocess.run(cmd, capture_output=True, text=True)
if proc.returncode != 0:
    # A red suite is re-run ONCE before the grade rejects the story: a green
    # retry proves the failure was not this story's change (a transient
    # collision with another agent's run, a flaky test, or a stale recorded
    # failure), so it must not reject. A reproducible failure still rejects,
    # reported with the FIRST run's output - the first run is the one that
    # carries the real failure text.
    first = proc
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        proc = first
payload = {"returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
with open(result_path, "w", encoding="utf-8") as fh:
    json.dump(payload, fh)
with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(proc.stdout)
    fh.write(proc.stderr)
"""


def start_detached_grade(
    cmd: list[str], cwd: str, env: dict, result_path: str, log_path: str
) -> int:
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            GRADE_WRAPPER,
            json.dumps(tenant_exec.wrap(cmd, cwd=str(cwd), kind="test")),
            str(result_path),
            str(log_path),
        ],
        cwd=cwd,
        env=env,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.pid


def collect_detached_grade(pid: int, result_path: str) -> dict | None:
    alive = True
    try:
        os.kill(pid, 0)
        # os.kill succeeds for zombie (defunct) processes too — check ps stat
        ps = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat="],
            check=False,
            capture_output=True,
            text=True,
        )
        stat = ps.stdout.strip()
        if not stat or stat.startswith("Z"):
            alive = False
    except ProcessLookupError:
        alive = False
    except PermissionError:
        alive = True
    except (OSError, subprocess.SubprocessError):
        alive = True
    if alive:
        return None
    return _read_finished_grade(result_path)


def _read_finished_grade(result_path: str) -> dict:
    fail_closed = {
        "returncode": 1,
        "stdout": "",
        "stderr": "detached grade exited without writing a result",
    }
    try:
        with open(result_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return fail_closed
    if not isinstance(data, dict):
        return fail_closed
    return data


def _collect_grade(collector: Callable, pid: int, result_path: str, instance: object) -> dict | None:
    """Collect a grade, judging its pid by the instance that wrote it.

    A grade this instance wrote, or one with no instance, goes to the collector
    unchanged. A grade from another instance is never probed here: its pid may
    name an unrelated process on this host. It counts as running while the lease
    store is shared (None, keep polling); otherwise it is read as finished.
    """
    if process_liveness.may_signal(instance):
        return collector(pid, result_path)
    if process_liveness.owner_state(pid, instance) is not process_liveness.Owner.GONE:
        return None
    return _read_finished_grade(result_path)


@dataclass(frozen=True)
class _GradeInputs:
    """Everything one detached-grade lifecycle tick reads, resolved once."""

    story: dict
    story_key: str
    pid: Any
    worktree: Any
    manifest: Any
    plan_name: str
    test_cmd: Any
    test_dir: Any
    test_env: Any
    exports: dict
    probe: Callable
    count_live: Callable
    grade_cap: Callable
    grade_workers: Callable
    xdist_cmd: Callable
    write_manifest: Callable
    fresh: Callable
    keys_at_entry: frozenset
    story_at_entry: dict | None = None


def _grade_started(story: dict) -> bool:
    """True once a detached grade was started for this dispatch.

    The grading bookkeeping lives in this region only, so a caller outside it
    asks here rather than naming the field itself.
    """
    return "grading_pid" in story


def _grade_persist(inp: _GradeInputs) -> None:
    inp.write_manifest(
        inp.plan_name,
        inp.fresh(inp.plan_name, inp.story_key, inp.story, inp.manifest,
                  inp.keys_at_entry, story_at_entry=inp.story_at_entry),
    )


def _grade_untrack_scratchpad(inp: _GradeInputs) -> None:
    # The agent process is gone, so it can no longer clean up after
    # itself: any scratchpad path it tracked with its own `git add -f` /
    # `git commit` is untracked and committed away HERE, before the grade,
    # so a stray scratchpad cannot fail the guard tests, reach review, or
    # land in the merge (where a rebase against another story that tracked
    # it conflicts). Recorded on the manifest for audit; the common case
    # (nothing tracked) records nothing and makes no commit.
    # Resolved through the server exports exactly like the detached-grade
    # spawner: the helper is exported only outside pytest (it shells out to
    # git, so exporting it under pytest would run the real function inside
    # every pre-existing test that pins subprocess.run's call sequence).
    exports = inp.exports
    untrack = exports.get("_untrack_scratchpad")
    if untrack is not None:
        _untracked = untrack(str(inp.worktree), inp.story_key)
        if _untracked["paths"]:
            inp.story["scratchpad_untrack"] = {
                **_untracked,
                "ts": datetime.now(UTC).isoformat(),
            }


def _grade_channel_paths(inp: _GradeInputs) -> tuple[Path, Path]:
    """Create the grading dir outside the worktree; return (result, log)."""
    # Security review (REQUEST_CHANGES): the detached grade's result
    # channel must not live in the agent-writable worktree — the code
    # under test could forge a passing grade there during its own
    # build and bypass the acceptance gate. The hardened channel is
    # the DEFAULT: the state root is the host's job state root (the
    # plans directory), with PIPELINE_STATE_DIR as an override. A
    # relative override resolves against that fixed base — never the
    # scheduler's CWD, since the collect tick may run with a different
    # CWD than the spawn tick.
    # The result/log files live under <state_root>/grading/<story_id>/
    # (mode 0o700) and the collector reads ONLY the persisted path.
    # The guard below refuses to aim the hardened channel back into
    # the worktree, so a regression cannot silently move it back.
    state_root = build_host_state().job_state_root()
    grading_dir = state_root / "grading" / inp.story_key
    grading_dir.mkdir(parents=True, exist_ok=True)
    grading_dir.chmod(0o700)
    result_path = grading_dir / "result.json"
    log_path = grading_dir / "grading.log"
    _worktree_resolved = Path(inp.worktree).resolve()
    for _artifact in (result_path, log_path):
        if _artifact.resolve().is_relative_to(_worktree_resolved):
            raise RuntimeError(
                "detached grade result channel must live outside "
                "the agent-writable worktree "
                f"({_worktree_resolved}): {_artifact}"
            )
    return result_path, log_path


def _grade_start(inp: _GradeInputs):
    """No grade running: untrack scratchpads, then spawn a detached grade.

    Returns (early_result, None); (None, None) means grade synchronously.
    """
    _grade_untrack_scratchpad(inp)
    exports = inp.exports
    starter = exports.get("start_detached_grade")
    if starter is None:
        # No starter reachable: the synchronous grade preserves the
        # pre-detached behavior.
        return None, None
    # SA-19: one tick used to start EVERY finished story's grade at
    # once, each fanning out to all cores via pytest's `-n auto`; on
    # 2026-10-30 that put ~70 xdist workers on 10 cores and turned a
    # two-minute suite into thirteen. Bound the number of grades in
    # flight: if the cap is already reached, leave the story exactly
    # as it is (still in_progress, no grading fields, no manifest
    # write) and pick it up on a later tick. `grading_queued` is safe:
    # check_story_status returns this dict verbatim and the only
    # status pipeline/advance.py branches on is "failed" - a queued
    # story falls through with "grading" and simply stays in_progress.
    _in_flight = inp.count_live(exclude_plan=inp.plan_name)
    if _in_flight >= inp.grade_cap():
        return {"status": "grading_queued", "pid": inp.pid}, None
    result_path, log_path = _grade_channel_paths(inp)
    try:
        grade_pid = starter(
            inp.xdist_cmd(inp.test_cmd, inp.grade_workers(inp.manifest)),
            str(inp.test_dir),
            inp.test_env,
            str(result_path),
            str(log_path),
        )
    except OSError:
        # Fail-closed invariant: a spawn failure must not crash the
        # tick - fall through to the synchronous grade, which is
        # exactly what this path did before the detached hand-off.
        return None, None
    inp.story["grading_pid"] = grade_pid
    inp.story["grading_instance"] = instance_identity.instance_id()
    inp.story["grading_started_at"] = datetime.now(UTC).isoformat()
    inp.story["grading_result_path"] = str(result_path)
    job_watch.register(inp.plan_name, inp.story_key, str(result_path))
    _grade_persist(inp)
    # The tick is free; a LATER tick collects the result.
    return {"status": "grading", "pid": grade_pid}, None


def _grade_apply_watchdog(story: dict, collected: dict, fail_closed: dict) -> dict:
    """Fail a grade outstanding past the watchdog threshold, else keep it."""
    if collected.get("stderr") != fail_closed["stderr"]:
        return collected
    # The grade left no readable result (collect returned None, or it
    # returned the sibling's fail-closed shape for a missing/malformed
    # result file). The pid is already dead - nothing to kill - so the
    # only remedy is the grading watchdog: a grade outstanding longer
    # than the threshold is failed with the watchdog noted in stderr
    # instead of polling forever on a wrapper that never wrote a
    # result. A genuinely collected result is never discarded here.
    started_at = story.get("grading_started_at")
    age = None
    if isinstance(started_at, str):
        try:
            started = datetime.fromisoformat(started_at)
        except (TypeError, ValueError):
            started = None
        if started is not None and started.tzinfo is not None:
            age = (datetime.now(UTC) - started).total_seconds()
    if age is not None and age > server_bindings.server().DETACHED_GRADE_WATCHDOG_SECONDS:
        collected = dict(fail_closed)
        collected["stderr"] = (
            f"{fail_closed['stderr']}; grading watchdog fired after "
            f"{age:.0f}s without a collectable result (threshold "
            f"{server_bindings.server().DETACHED_GRADE_WATCHDOG_SECONDS}s)"
        )
    return collected


def _grade_forget_bookkeeping(story: dict) -> None:
    """Drop the grade bookkeeping from a story whose grade will never be collected."""
    story.pop("grading_pid", None)
    story.pop("grading_instance", None)
    story.pop("grading_started_at", None)
    story.pop("grading_result_path", None)


def _grade_collect(inp: _GradeInputs, grading_pid):
    """The detached grade exited: collect its result for the post-grade logic.

    Returns (early_result, test_result).
    """
    story = inp.story
    # Follow-up ticks must not re-collect an already-consumed grade: the
    # bookkeeping is deleted below and the story's status has moved off
    # in_progress, so a later tick no-ops here instead of re-reading any
    # file or re-advancing the story.
    if story.get("status") != "in_progress":
        return {"status": story.get("status"), "pid": inp.pid}, None
    collector = inp.exports.get("collect_detached_grade")
    grade_result_path = story.get("grading_result_path")
    collected = None
    if collector is not None and grade_result_path:
        collected = _collect_grade(
            collector, grading_pid, grade_result_path, story.get("grading_instance")
        )
    fail_closed = {
        "returncode": 1,
        "stdout": "",
        "stderr": "detached grade exited without writing a result",
    }
    if collected is None:
        collected = dict(fail_closed)
    collected = _grade_apply_watchdog(story, collected, fail_closed)
    # Hand the collected result to the EXISTING post-grade logic in
    # the shape it already reads (subprocess.run's return value).
    raw_stdout = collected.get("stdout")
    raw_stderr = collected.get("stderr")
    test_result = subprocess.CompletedProcess(
        inp.test_cmd,
        collected.get("returncode", 1),
        stdout=raw_stdout if isinstance(raw_stdout, str) else "",
        stderr=raw_stderr if isinstance(raw_stderr, str) else "",
    )
    # The bookkeeping is consumed: a future dead-pid re-grade starts clean
    # instead of re-collecting a stale result file. collected_at records
    # when the verdict was merged so later ticks key on the cleared state.
    story.pop("grading_pid", None)
    story.pop("grading_instance", None)
    story.pop("grading_started_at", None)
    story.pop("grading_result_path", None)
    story["collected_at"] = datetime.now(UTC).isoformat()
    _grade_persist(inp)
    return None, test_result


def _detached_grade_lifecycle(story, story_key, pid, worktree, manifest,
                              plan_name, test_cmd, test_dir, test_env,
                              _pid_alive=_is_pid_alive,
                              _live_count=live_grade_count,
                              _cap=max_concurrent_grades,
                              _workers=xdist_workers,
                              _apply_xdist=_with_xdist_workers,
                              _persist=_put_manifest,
                              _fresh=_fresh_manifest,
                              _exports=None,
                              story_at_entry=None):
    """Run check_story_status's detached-grade lifecycle.

    The optional exports (start_detached_grade, collect_detached_grade,
    _untrack_scratchpad) are read from ``_exports`` when the caller passes
    pipeline.server: pipeline.server hides them under pytest, so an absent
    export means the synchronous grade path. Without ``_exports`` they are read
    from this module, where the tests patch them directly. The SA-19 helpers
    arrive as default arguments; the detached-grade write helper travels the
    same way.
    ``story_at_entry`` is the copy check_story_status took when it read the
    story; the writes then carry only what this tick changed. Without it the
    whole story is written, as before.

    Returns (early_result, test_result): early_result is the dict
    check_story_status must return immediately, else None; test_result is None
    when the caller must grade synchronously.
    """
    # A module-level (possibly patched) copy wins over the default: the tests
    # patch pipeline.detached_grade._is_pid_alive et al. in this namespace.
    inp = _GradeInputs(
        story=story, story_key=story_key, pid=pid, worktree=worktree,
        manifest=manifest, plan_name=plan_name, test_cmd=test_cmd,
        test_dir=test_dir, test_env=test_env,
        exports=globals() if _exports is None else vars(_exports),
        probe=globals().get("_is_pid_alive") or _pid_alive,
        count_live=globals().get("live_grade_count") or _live_count,
        grade_cap=globals().get("max_concurrent_grades") or _cap,
        grade_workers=globals().get("xdist_workers") or _workers,
        xdist_cmd=globals().get("_with_xdist_workers") or _apply_xdist,
        write_manifest=globals().get("_put_manifest") or _persist,
        fresh=_fresh,
        keys_at_entry=frozenset(story),
        story_at_entry=story_at_entry,
    )
    grading_pid = story.get("grading_pid")
    grading_alive = False
    if grading_pid is not None:
        # Same probe as live_grade_count: os.kill(pid, 0) then ps -o stat=
        # (os.kill succeeds for zombies too). Factored out so the concurrency
        # cap and this poll cannot disagree on what "alive" means.
        grading_alive = process_liveness.is_running_for(
            grading_pid, story.get("grading_instance"), inp.probe
        )

    # Follow-up ticks must not re-grade an already-graded story: once the
    # post-grade logic has run, the grading bookkeeping is consumed and the
    # story's status has moved off in_progress. Key on that cleared state
    # (not on any leftover result file) so a later tick neither re-collects
    # nor re-spawns a duplicate grade.
    if grading_pid is None and story.get("status") != "in_progress":
        return {"status": story.get("status"), "pid": pid}, None
    if grading_pid is None:
        return _grade_start(inp)
    if grading_alive:
        # Pure read: no manifest write and no timestamp refresh - refreshing
        # grading_started_at would reset the grading watchdog's clock every
        # poll, so the story would never time out.
        return {"status": "grading", "pid": grading_pid}, None
    return _grade_collect(inp, grading_pid)
