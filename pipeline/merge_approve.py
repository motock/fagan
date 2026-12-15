"""Phase functions behind ``pipeline.merge._approve_merge_impl``.

An approval is recorded and the call returns. ``request_landing`` runs the
cheap preflight under the plan lock (authorization, story state, the review
verdict, the access hook, the review binding), stamps ``merge_approval`` for
the held head, clears the merge-hold park fields and wakes the scheduler. The
scheduler's merge loop (``pipeline.advance_merge``) lands the story: it does the
rebase, push, CI poll, re-verify and merge, and voids the approval if a gate
fails. Nothing here rebases, pushes, polls CI or merges.

``wait_for_landing`` is the opt-in ``wait=True`` read: it polls the manifest
with no lock held until the story is done, the approval is voided, or the
budget runs out.

Moved out of ``pipeline/merge.py`` to keep that file under its line cap. Tests
patch names on ``pipeline.merge`` and on ``pipeline.server``; every such name
is looked up at call time through ``_home`` (``pipeline.merge``) or a
function-level ``from .server import`` so those patches keep taking effect.
"""

import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import merge as _home
from . import merge_approval
from . import wake as _wake
from .branch_names import recorded_kwargs
from .concurrency import _plan_lock, command_lock_wait_seconds

#: How often ``wait=True`` re-reads the story. The read holds no lock.
WAIT_POLL_SECONDS = 2.0
#: Slack added to ``merge_ci_timeout_s`` before ``wait=True`` gives up.
WAIT_MARGIN_SECONDS = 60.0

#: The message a voided approval answers with under ``wait=True``. Each one is
#: the prefix today's in-call gate used for the same failure.
_VOID_MESSAGES = {
    "ci_failed": "CI failing",
    "ci_timeout": "CI still pending",
    "ci_unreadable": "ci unreadable",
    "ci_not_started": "CI did not start",
    "rebase_conflict": "rebase failed",
    "rebase_failed": "rebase failed",
    "push_rejected": "push failed",
    "reverify_failed": "acceptance reverify fail",
    "build_reverify_failed": "build reverify fail",
    "gate_failed": "merge gate failed",
    "head_changed": "branch head changed since the approval",
    "review_changed": "review changed since the approval",
    "merge_refused": "",
}


@dataclass(frozen=True)
class MergeContext:
    """The manifest state one approval works against, re-read inside the lock."""

    plan_name: str
    story_key: str
    manifest: dict[str, Any]
    story: dict[str, Any]


def _store_now() -> Any:
    """The record store, read at call time so a patch on ``pipeline.server`` lands."""
    from .server import _store

    return _store


def preflight_refusal(plan_name: str, story_key: str) -> dict[str, Any] | None:
    """Refuse a bound namespace, bad keys or an unauthorized caller."""
    from .authorization import authorize
    from .server import _validate_key

    # The file layout holds only the default partition end to end, so a bound
    # request is refused up front; a record store proceeds in the bound
    # namespace through bound_records.
    if _home.bound_records.refuses_bound_namespace(_store_now()):
        return {"ok": False, "error": "unknown namespace"}

    # Validate the caller-supplied keys BEFORE anything reads or writes a path
    # built from them. ``authorize`` is not inert on bad input: it reads the
    # manifest and, on denial, appends to the plan's notification sidecar, so a
    # traversal in ``plan_name`` must be rejected before it gets that far.
    _validate_key(plan_name)
    _validate_key(story_key)

    return authorize("story:merge", plan_name=plan_name, story_key=story_key)


def plan_busy_refusal() -> dict[str, Any]:
    return {
        "ok": False,
        "error": "plan busy (scheduler tick in progress); retry",
        "retriable": True,
    }


def load_context(
    plan_name: str, story_key: str
) -> tuple[MergeContext | None, dict[str, Any] | None]:
    """Re-read the manifest inside the lock and check the story may be approved."""
    from . import access_hooks

    # Re-read the manifest from disk INSIDE the lock so we check the freshest
    # on-disk state, not a pre-lock stale copy. A scheduler tick may have changed
    # the story's status or verdict while we waited to acquire the lock.
    manifest = _store_now().get_manifest(plan_name)
    story = manifest["stories"].get(story_key)
    if not story:
        return None, {"ok": False, "error": f"No such story {story_key}"}
    if story["status"] not in ("parked", "pr_open"):
        return None, {
            "ok": False,
            "error": f"Story is {story['status']}, not parked/pr_open",
        }
    if story.get("review_verdict") != "APPROVE":
        return None, {"ok": False, "error": "Story was never reviewer-approved"}

    # The repo access hook is consulted before the approval is recorded, so a
    # refused merge leaves the story exactly as it was.
    refusal = access_hooks.merge_refusal(plan_name, story)
    if refusal is not None:
        return None, refusal
    return MergeContext(plan_name, story_key, manifest, story), None


def _bind_branch(ctx: MergeContext) -> tuple[str, dict[str, Any] | None]:
    """Resolve the branch to merge and check the approval covers its head."""
    from .pr import _resolve_story_branch
    from .review_merge_binding import branch_head_sha, check_with_worktree, refuse

    # Resolve the worktree's ACTUAL HEAD branch (a rework round can leave it on
    # an alias agent/<key>-<suffix>) so the scheduler's rebase, push, CI poll and
    # merge all operate on the one branch it merges. Resolve only when there is
    # a worktree to probe; a missing/anomalous worktree degrades to the
    # convention branch without paying a subprocess.
    worktree = ctx.story.get("worktree", "")
    recorded = ctx.story.get("branch")
    branch = _home.story_branch(ctx.story_key, recorded)
    if worktree and Path(worktree).is_dir():
        branch = _resolve_story_branch(worktree, ctx.story_key, **recorded_kwargs(ctx.story))
    # The approval must cover the commit that will be merged: probe the remote
    # tip AFTER fetch and refuse here, so an approval never stamps a head the
    # pipeline did not push.
    # The probe reads REPO_ROOT, so it runs in this plan's repo, as the tick's
    # merge pass does.
    from .server import _scoped_repo_root

    with _scoped_repo_root(ctx.plan_name):
        head = branch_head_sha(branch)
        binding = check_with_worktree(ctx.story, head, worktree)
    if not binding["ok"]:
        return branch, refuse(ctx.plan_name, ctx.story_key, ctx.story, head, binding)
    return branch, None


def _merging(story_key: str, approved_sha: str, paused: bool) -> dict[str, Any]:
    answer: dict[str, Any] = {
        "ok": True,
        "status": "merging",
        "story_key": story_key,
        "approved_sha": approved_sha,
    }
    if paused:
        # A paused plan's tick skips every merge until it is resumed, so the
        # answer says the approval is recorded but nothing lands yet.
        answer["paused"] = True
    return answer


def _reopen(story: dict[str, Any]) -> None:
    """Make the story eligible for the merge loop: pr_open, no merge-hold park."""
    story["status"] = "pr_open"
    story.pop("parked_reason", None)
    story.pop("merge_parked_at", None)
    story.pop("merge_park_evidence", None)


def _stamp(ctx: MergeContext) -> tuple[dict[str, Any], datetime | None]:
    """Record the approval for the held head and wake the scheduler.

    Returns the answer and the approval's time. A valid approval on a story the
    loop can already land is left untouched, so a repeat call writes nothing.
    """
    story = ctx.story
    paused = bool(ctx.manifest.get("paused"))
    existing = merge_approval.valid_approval(story)
    if existing is not None and story["status"] == "pr_open":
        return (
            _merging(ctx.story_key, existing["head_sha"], paused),
            datetime.fromisoformat(existing["at"]),
        )
    if existing is None:
        now = datetime.now(UTC)
        try:
            merge_approval.stamp(
                story,
                by=_home.actor_id(),
                at=now,
                head_sha=str(story.get("review_verdict_sha") or ""),
            )
        except ValueError as exc:
            return {"ok": False, "error": f"merge approval refused: {exc}"}, None
        approved_at: datetime | None = now
        # A metrics record for Insights: identifiers only, never the approver.
        from .persistence import _notify_user

        _cid = story.get("correlation_id")
        _notify_user(
            ctx.plan_name,
            f"{ctx.story_key} merge approved by a person",
            event="story_merge_approved",
            story_key=ctx.story_key,
            **({"correlation_id": _cid} if _cid else {}),
        )
    else:
        approved_at = datetime.fromisoformat(existing["at"])
    _reopen(story)
    _home.bound_records.put_manifest(_store_now(), ctx.plan_name, ctx.manifest)
    _wake.request_wake(ctx.plan_name, "approve_merge")
    approved_sha = story["merge_approval"]["head_sha"]
    return _merging(ctx.story_key, approved_sha, paused), approved_at


def request_landing(
    plan_name: str, story_key: str
) -> tuple[dict[str, Any], datetime | None]:
    """Check and stamp the approval under the plan lock; return the answer.

    The second element is the time of the approval the answer refers to, or
    ``None`` when there is none (a refusal, or a done story). The lock covers
    only these reads and writes: no rebase, push, CI or merge runs here.
    """
    with _plan_lock(plan_name, wait_seconds=command_lock_wait_seconds()) as acquired:
        if not acquired:
            return plan_busy_refusal(), None
        story = _store_now().get_manifest(plan_name)["stories"].get(story_key)
        if story is not None and story.get("status") == "done":
            return {"ok": True, "status": "done", "story_key": story_key}, None
        ctx, refusal = load_context(plan_name, story_key)
        if ctx is None:
            return refusal or {}, None
        _branch, refusal = _bind_branch(ctx)
        if refusal is not None:
            return refusal, None
        return _stamp(ctx)


def wait_budget_s(plan_name: str) -> float:
    """How long ``wait=True`` may poll: the plan's CI budget plus a margin."""
    from .ci import settings_for_plan

    return float(settings_for_plan(plan_name).value("merge_ci_timeout_s")) + WAIT_MARGIN_SECONDS


def _void_since(
    story: dict[str, Any], approved_sha: str, approved_at: datetime | None
) -> dict[str, Any] | None:
    """The void record for this approval, or None; an earlier approval's void does not count."""
    record = story.get(merge_approval.VOID_FIELD)
    if not isinstance(record, dict) or approved_at is None:
        return None
    if record.get("approved_sha") != approved_sha:
        return None
    try:
        voided_at = datetime.fromisoformat(str(record.get("at")))
    except ValueError:
        return None
    return record if voided_at >= approved_at else None


def _void_message(reason: str, detail: str) -> str:
    """Today's refusal text for a voided gate: its prefix, then the gate's detail."""
    prefix = _VOID_MESSAGES.get(reason, "merge gate failed")
    return ": ".join(part for part in (prefix, detail) if part)


def wait_for_landing(
    plan_name: str,
    story_key: str,
    approved_sha: str,
    approved_at: datetime | None,
    budget_s: float,
) -> dict[str, Any]:
    """Poll the story until it lands, is voided, or the budget runs out.

    Reads the manifest with no lock held, so the scheduler's ticks run while
    this waits. Done answers today's success shape; a void answers today's
    refusal text for that gate plus the void reason code; a timeout answers
    ``merging`` with ``timed_out``.
    """
    deadline = time.monotonic() + budget_s
    while True:
        story = _store_now().get_manifest(plan_name)["stories"].get(story_key)
        if story is None:
            return {"ok": False, "error": f"No such story {story_key}"}
        if story.get("status") == "done":
            return {"ok": True, "story_key": story_key, "status": "done"}
        record = _void_since(story, approved_sha, approved_at)
        if record is not None:
            reason = str(record["reason"])
            return {
                "ok": False,
                "error": _void_message(reason, str(story.get(merge_approval.VOID_DETAIL_FIELD) or "")),
                "reason": reason,
                "story_key": story_key,
            }
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {
                "ok": True,
                "status": "merging",
                "story_key": story_key,
                "approved_sha": approved_sha,
                "timed_out": True,
            }
        time.sleep(min(WAIT_POLL_SECONDS, remaining))

