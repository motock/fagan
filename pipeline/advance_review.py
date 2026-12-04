"""Advance-owned detached review collection.

``advance.py`` used to review every ``tests_passed`` story inline, holding the
tick (and the plan lock) for a 60-400s model call. :mod:`pipeline.review_job`
runs that one review in a detached child process; this module is the caller
side - start the job on one advance tick, collect its result on a later one,
so one slow review no longer holds the advance.

Three invariants shape the caller side, all inherited from
:mod:`pipeline.advance_merge`:

* **A pending job changes nothing.**  A ``None`` from
  :func:`pipeline.review_job.collect_review_job` means "still running": the
  story stays ``tests_passed``, the handle stays on it, and the manifest is
  not rewritten.
* **Only the job's own ``done`` result ends a review.**  The result document is
  the child's verdict, never this module's guess; a missing, unparsable, or
  unrecognised result is an ``error``, which drops the handle so the next
  advance starts a fresh job and the review is retried rather than silently
  skipped.
* **The caller owns the manifest write.**  The advance holds the plan lock
  here, so the read-modify-write below is safe; the job itself never writes the
  manifest. Only the handle field is touched on disk - the review child writes
  the story's own status, and that write must survive.

Every failure is logged and notified by action, plan and story key only: an
exception's text can carry a filesystem path or a token (Secure by Design), so
only its class name is recorded.
"""

from __future__ import annotations

import logging
import math
import os
import subprocess
from collections.abc import Callable
from typing import Any

from . import bound_records, review_job, usage_drop
from .host_state import build_host_state
from .module_ref import _ModuleRef
from .review_logic import is_unchanged_since_review

__all__ = ["review_or_collect"]

#: Default wall-clock budget for one detached review, overridable with
#: ``PIPELINE_REVIEW_JOB_TIMEOUT_SECONDS``.
REVIEW_JOB_TIMEOUT_DEFAULT = 900.0

TIMEOUT_ENV_VAR = "PIPELINE_REVIEW_JOB_TIMEOUT_SECONDS"

#: Budget for the one ``git rev-parse HEAD`` the certain-skip check runs.
GIT_TIMEOUT_SECONDS = 5.0

# Resolved through pipeline.advance so ``monkeypatch.setattr(pipeline.advance,
# "_notify_user", ...)`` keeps landing, the same seam advance_merge uses.
_notify_user = _ModuleRef("pipeline.advance", "_notify_user")
# The manifest read-modify-write goes through the record store, resolved through
# pipeline.advance the same way so a patched store reaches this module too.
_store = _ModuleRef("pipeline.advance", "_store")

log = logging.getLogger(__name__)


def review_or_collect(
    plan_name: str,
    story_key: str,
    story: dict[str, Any],
    summary: dict[str, Any],
) -> None:
    """Advance one story's review by a tick: start it, or collect its result.

    The caller is the advance tick, under the plan lock, and only calls this
    for a story it just read as ``tests_passed`` - with one deliberate
    exception handled here: a story carrying a ``review_job`` handle but no
    longer ``tests_passed`` was moved by an operator, so its job is cancelled
    and the stale handle dropped instead of being collected.

    ``summary`` is the tick's summary dict; this function appends the
    ``review_started`` / ``review_pending`` / ``review_deferred`` keys the
    inline path also produces, and records the result in ``advanced``.
    """
    job = story.get("review_job")
    if job and story.get("status") != "tests_passed":
        # The operator moved the story on while the job was live. The job's
        # verdict would grade a review of work that is no longer waiting to be
        # reviewed, so stop it rather than let it burn a model call.
        review_job.cancel_review_job(job)
        story.pop("review_job", None)
        _drop_job(plan_name, story_key)
        log.info(
            "review job cancelled: story moved on",
            extra={"plan": plan_name, "story": story_key},
        )
        return

    if not job:
        if _certainly_skips(story):
            # Quiet by design: this repeats every tick until the branch moves.
            summary.setdefault("skipped", []).append(story_key)
            return
        _start(plan_name, story_key, story, summary)
        return

    result = review_job.collect_review_job(job, _timeout(plan_name, story_key))
    if result is None:
        summary.setdefault("review_pending", []).append(story_key)
        return

    _ingest_usage_drop(plan_name, story_key, story)
    _apply(plan_name, story_key, story, summary, result)


def _ingest_usage_drop(plan_name: str, story_key: str, story: dict[str, Any]) -> None:
    """Record the usage a finished review dropped in its worktree (unscoped
    runs only; see pipeline.usage_drop). A crashed or timed-out review is
    ingested too, since its spend already happened. Never blocks the verdict."""
    try:
        usage_drop.ingest(story.get("worktree"), usage_drop.scope_for(plan_name, story_key))
    except Exception as exc:  # noqa: BLE001 - the verdict must still apply
        log.warning(
            "usage drop ingest failed for a review: %s",
            type(exc).__name__,
            extra={"plan": plan_name, "story": story_key},
        )


# ---------------------------------------------------------------------------
# Internals


def _certainly_skips(story: dict[str, Any]) -> bool:
    """True only when the review would certainly skip this unchanged story.

    Mirrors the unchanged-since-review skip in ``review_orchestrator``: the
    story's last-reviewed commit is still HEAD, the reviewing logic is unchanged,
    and the one skip notice for this commit has already been sent. Any doubt -
    a missing worktree, a git failure or timeout, no notice yet - answers False,
    so the review runs as before. Writes nothing to the story.
    """
    last_reviewed = story.get("last_reviewed_sha")
    if not last_reviewed or story.get("skip_notified_sha") != last_reviewed:
        return False
    worktree = story.get("worktree")
    if not isinstance(worktree, str) or not os.path.isdir(worktree):
        return False
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=worktree,
            check=True,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
        ).stdout.strip()
    except (subprocess.SubprocessError, OSError):
        return False
    return head == last_reviewed and is_unchanged_since_review(story, head)


def _start(
    plan_name: str,
    story_key: str,
    story: dict[str, Any],
    summary: dict[str, Any],
) -> None:
    """Spawn the detached job and record its handle on the story."""
    try:
        job = review_job.start_review_job(
            plan_name, story_key, build_host_state().job_state_root()
        )
    except (ValueError, OSError) as exc:
        # Class name only: the exception's text can carry a path. The story is
        # untouched and still ``tests_passed``, so the next advance retries.
        log.warning(
            "review job could not start: %s",
            type(exc).__name__,
            extra={"plan": plan_name, "story": story_key},
        )
        return
    story["review_job"] = job

    def _set(stored: dict[str, Any]) -> None:
        stored["review_job"] = job

    _persist(plan_name, story_key, _set)
    summary.setdefault("review_started", []).append(story_key)


def _apply(
    plan_name: str,
    story_key: str,
    story: dict[str, Any],
    summary: dict[str, Any],
    result: dict[str, Any],
) -> None:
    """Apply a finished job's result: the handle goes, the verdict is reported."""
    story.pop("review_job", None)
    _drop_job(plan_name, story_key)
    if result.get("state") != "done":
        # A harness error, never a verdict: the review did not run to a
        # conclusion, so the story keeps whatever status the child left and the
        # next advance starts a fresh job. One notice per error - the handle is
        # gone, so a later tick cannot repeat it for this job.
        _notify_user(
            plan_name,
            f"{story_key} review job failed; the review will be retried on a "
            "later advance.",
            story_key=story_key,
            severity="warning",
            event="review_job_error",
            dedup_key=f"review_job_error:{plan_name}:{story_key}",
        )
        log.warning(
            "review job reported an error",
            extra={"plan": plan_name, "story": story_key},
        )
        return
    status = result.get("status")
    if result.get("skipped") or status is None:
        # A `done` result that ran no review, e.g. review_story's "locked" or
        # "unchanged_since_last_review" skip. The inline path keys off
        # `rv.get("skipped")` the same way: record the skip, never claim this
        # tick advanced a story it did not review.
        summary.setdefault("skipped", []).append(story_key)
        return
    summary.setdefault("advanced", []).append({story_key: status})
    if result.get("deferred") == "rate_limited":
        summary.setdefault("review_deferred", []).append(story_key)


def _timeout(plan_name: str, story_key: str) -> float:
    """The collect budget, falling back to the default on a bad override.

    A malformed, non-finite (``nan``/``inf``) or non-positive value can never
    be handed to the collector: ``nan`` fails every age comparison (the job
    would never time out) and ``inf`` would hand the collector an unbounded
    budget. Both fall back to :data:`REVIEW_JOB_TIMEOUT_DEFAULT` with a warning
    so an operator's typo is visible instead of silently ignored.
    """
    raw = os.environ.get(TIMEOUT_ENV_VAR)
    if raw is None:
        return REVIEW_JOB_TIMEOUT_DEFAULT
    try:
        value = float(raw)
    except ValueError:
        value = float("nan")
    if math.isfinite(value) and value > 0:
        return value
    log.warning(
        "invalid %s ignored: collecting with the %gs default",
        TIMEOUT_ENV_VAR,
        REVIEW_JOB_TIMEOUT_DEFAULT,
        extra={"plan": plan_name, "story": story_key},
    )
    return REVIEW_JOB_TIMEOUT_DEFAULT


def _drop_job(plan_name: str, story_key: str) -> None:
    def _unset(stored: dict[str, Any]) -> None:
        stored.pop("review_job", None)

    _persist(plan_name, story_key, _unset)


def _persist(
    plan_name: str,
    story_key: str,
    mutate: Callable[[dict[str, Any]], None],
) -> None:
    """Re-read the manifest through the store, mutate this story, write it back.

    The advance holds the plan lock here, so a read-modify-write cannot race
    another actor. Only the story being handled is touched, and only through
    ``mutate``: the review child writes that story's status on its own, and
    anything else that ran while the lock was released must survive too.

    The read is ``get_manifest``, an independent copy taken now, never a shared
    ``get_manifests`` snapshot; the returned document is what goes back. A
    manifest that vanished between the tick's read and now returns ``None`` from
    the store: that raises rather than writing, because re-creating the plan
    would resurrect a deleted one.
    """
    manifest = bound_records.get_manifest(_store, plan_name)
    if manifest is None:
        raise FileNotFoundError("manifest not found")
    stored = manifest["stories"].get(story_key)
    if stored is None:
        # Re-ingested away between the tick's fresh read and now: nothing to
        # write, and re-creating the story would resurrect a dropped one.
        return
    mutate(stored)
    bound_records.put_manifest(_store, plan_name, manifest)
