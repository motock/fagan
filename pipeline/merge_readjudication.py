"""Advance-owned re-adjudication of a parked merge-gate high-risk hold.

Moved verbatim out of ``pipeline/advance_merge.py`` (coa-00) to keep that file
under its line limit; coa-05 changes this code. ``pipeline.advance`` re-exports
both names, and the names this module reads that are bound at module level in
``pipeline.advance`` are resolved through it at call time via ``_ModuleRef``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import access_hooks
from . import config as _config
from .autonomy_settings import effective_autonomy
from .branch_names import recorded_kwargs
from .ci import settings_for_plan
from .module_ref import _ModuleRef

PIPELINE_AUTONOMY = _ModuleRef("pipeline.advance", "PIPELINE_AUTONOMY")
_merge_decision = _ModuleRef("pipeline.advance", "_merge_decision")
_merge_mod = _ModuleRef("pipeline.advance", "_merge_mod")
merge_adjudication_plan = _ModuleRef("pipeline.advance", "merge_adjudication_plan")


_MERGE_HOLD_REASON = "high risk held for human review"


def readjudication_polls(story: dict[str, Any], plan_name: str) -> bool | None:
    """Whether the re-ruling polls CI for ``story``; the value is the shadow flag.

    ``None`` means it does not poll (so the CI-after-approval watch must).
    """
    if story["status"] != "parked":
        return None
    if story.get("parked_reason") != _MERGE_HOLD_REASON:
        return None
    if story.get("review_verdict") != "APPROVE":
        return None
    if not story.get("pr_url"):
        return None
    if not isinstance(story.get("merge_park_evidence"), dict):
        return None
    # Dereference once: PIPELINE_AUTONOMY is a _ServerRef proxy (see the
    # dry-run preview above for why the raw proxy is not used in comparisons
    # that outlive this expression).
    autonomy = effective_autonomy(
        PIPELINE_AUTONOMY._value(), settings_for_plan(plan_name)
    )
    shadow = autonomy == "gated" and _config.PIPELINE_MERGE_SHADOW_RULING
    if autonomy != "full" and not shadow:
        return None
    return shadow


def gather_current_ci(
    plan_name: str, key: str, story: dict[str, Any]
) -> dict[str, Any] | None:
    """One non-blocking CI poll on the story's branch; ``None`` on a gather failure."""
    from .ci import _ci_status_once
    from .pr import _resolve_story_branch

    worktree = story.get("worktree", "")
    if worktree and Path(worktree).is_dir():
        branch = _resolve_story_branch(worktree, key, **recorded_kwargs(story))
    else:
        # No worktree to probe: hand the gather no branch at all, exactly
        # like the merge path - a locally computed convention branch is the
        # exact mistake the round-2 review finding names.
        branch = ""
    try:
        return _ci_status_once(
            branch, sha="", settings=settings_for_plan(plan_name)
        )
    except Exception:  # noqa: BLE001 - fail-open by design; the tick must survive it
        logging.getLogger("pipeline").warning(
            "%s merge-park re-adjudication: CI gather failed; keeping the "
            "recorded evidence",
            key,
        )
        return None


def _readjudicate_parked_merge_hold(
    plan_name: str, key: str, story: dict[str, Any]
) -> dict[str, Any] | None:
    """Re-run the merge gate for a parked high-risk hold whose evidence changed.

    MERGEPARK-2: a merge-gate park used to be terminal - the loop below
    skipped every story whose status was not ``pr_open``, so a story parked
    citing missing PR checks (WAP-1, parked 2026-09-15T01:26) was never
    revisited after ``gh pr checks`` turned green minutes later. A park is
    re-examined only when ALL of the following hold:

    * the park is the merge gate's own high-risk hold (the exact reason
      string - human parks, triage parks and any other reason are never
      touched);
    * the story is approved and carries a ``pr_url``;
    * the park recorded the evidence the ruling was made on
      (``merge_park_evidence`` - parks created before this feature, and
      human/triage parks, have none);
    * autonomy is ``full``, or ``gated`` with PIPELINE_MERGE_SHADOW_RULING on
      (a shadow ruling): dry-run never adjudicates, and gated without the
      setting never did, so they must never re-adjudicate - checked BEFORE
      any gather.

    The CURRENT single-poll CI state is gathered with the non-polling
    ``_ci_status_once`` (never the blocking ``_ci_status`` poller), the branch
    resolved exactly like the merge path below does. Only a DIFFERING state
    re-invokes the gate, so the cost is one overlord call per evidence
    TRANSITION, not per tick. A ``merge`` ruling clears the snapshot, flips
    the story to ``pr_open`` and lets the caller fall through into the same
    merge path a pr_open story takes; a ``park`` ruling leaves the story
    parked and the caller's park branch refreshes the snapshot. A gather
    failure leaves the old snapshot intact and the story parked - the tick
    must survive it.

    Returns the fresh gate decision, or ``None`` when there is nothing to
    re-adjudicate.
    """
    shadow = readjudication_polls(story, plan_name)
    if shadow is None:
        return None
    snapshot = story["merge_park_evidence"]
    current = gather_current_ci(plan_name, key, story)
    if current is None:
        return None
    from .ci_red_after_approval import apply_ci_state

    if apply_ci_state(plan_name, key, story, current):
        # CI failed after approval: the park is now a CI-failed park, so
        # there is nothing for the overlord to re-rule on.
        return None
    if current == snapshot.get("pr_checks"):
        # Flap guard: an unchanged state never re-invokes the overlord.
        return None

    logging.getLogger("pipeline").info(
        "%s merge-park evidence changed; re-adjudicating the hold", key
    )
    story["pr_checks"] = current
    with merge_adjudication_plan(plan_name), _merge_mod.merge_adjudication_story(key):
        decision = access_hooks.merge_decision(_merge_decision, plan_name, story)
    if shadow:
        # A shadow ruling never acts: the story stays parked whatever was
        # ruled. Refresh the snapshot (the flap guard) and return None so the
        # caller neither notifies a second time nor counts a second park.
        story["merge_park_evidence"] = {"pr_checks": story.get("pr_checks")}
        return None
    if decision["action"] == "merge":
        story.pop("merge_park_evidence", None)
        story.pop("merge_parked_at", None)
        # Flip FIRST, so a merge path that then blocks (pending CI, failed
        # rebase) leaves the story in the ordinary pr_open state that path
        # already knows how to retry.
        story["status"] = "pr_open"
    else:
        # Stay parked: refresh the snapshot to the fresh value. This is the
        # flap guard - the next tick compares equal and never re-invokes the
        # gate, so the cost is one overlord call per evidence TRANSITION.
        story["merge_park_evidence"] = {"pr_checks": story.get("pr_checks")}
        story["merge_parked_at"] = datetime.now(UTC).isoformat()
    return decision
