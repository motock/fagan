"""A named human's approval to land a story the scheduler would otherwise hold.

``story["merge_approval"]`` says a person asked for this story to merge:

    {"by": <principal subject>, "at": <UTC ISO-8601>,
     "head_sha": <the head the pipeline holds for the story>,
     "review_sha": <the commit the review graded when it was approved>}

Only this module reads or writes the field. ``head_sha`` is what makes the
approval valid: it must equal the story's ``review_verdict_sha``, the head the
review binding enforces at merge time. The pipeline's own rebase and force-push
move that binding, and ``carry_forward`` moves ``head_sha`` with it, so an
approval survives the pipeline's rebase. Any other head - a commit pushed to
the branch by someone else - leaves the approval stale and therefore invalid.

A malformed or stale field is treated as absent: ``current`` logs it once at
WARNING with a reason code and removes it, so later ticks neither repeat the
warning nor trust it.
"""

import logging
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

FIELD = "merge_approval"
_TEXT_FIELDS = ("by", "head_sha", "review_sha")


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def stamp(story: dict[str, Any], *, by: str, at: datetime, head_sha: str) -> None:
    """Record a human approval to merge ``story`` at ``head_sha``, in place.

    Refuses anything that would not be a valid approval: a story whose review
    is not APPROVE, a head other than the one the pipeline holds, an empty
    approver or a naive timestamp.
    """
    if story.get("review_verdict") != "APPROVE":
        raise ValueError("the story is not approved; a merge approval needs an APPROVE review")
    if not _is_text(by):
        raise ValueError("by must name the approving principal")
    if at.tzinfo is None:
        raise ValueError("at must carry a timezone")
    bound = story.get("review_verdict_sha")
    if not _is_text(head_sha) or head_sha != bound:
        raise ValueError("the approved head must be the head the pipeline holds for the story")
    story[FIELD] = {
        "by": by,
        "at": at.isoformat(),
        "head_sha": head_sha,
        "review_sha": bound,
    }


def validate(raw: object) -> tuple[dict[str, Any] | None, str]:
    """``(approval, "")`` for a well-formed field, else ``(None, reason code)``."""
    if not isinstance(raw, dict):
        return None, "not_a_mapping"
    for name in _TEXT_FIELDS:
        if not _is_text(raw.get(name)):
            return None, f"missing_or_empty:{name}"
    try:
        at = datetime.fromisoformat(str(raw.get("at")))
    except ValueError:
        return None, "bad_timestamp"
    if at.tzinfo is None:
        return None, "bad_timestamp"
    return dict(raw), ""


def valid_approval(story: dict[str, Any]) -> dict[str, Any] | None:
    """The approval if it is well formed and covers the held head; never logs or mutates."""
    approval, reason = validate(story.get(FIELD))
    if approval is None or reason:
        return None
    if approval["head_sha"] != story.get("review_verdict_sha"):
        return None
    return approval


def current(plan_name: str | None, story: dict[str, Any]) -> dict[str, Any] | None:
    """The approval the merge decision may act on, or ``None``.

    An absent field is silent. A malformed field, or one whose head is no
    longer the held head, is logged once at WARNING with a reason code and
    removed, so it is treated as absent from then on.
    """
    if FIELD not in story:
        return None
    approval = valid_approval(story)
    if approval is not None:
        return approval
    approval, reason = validate(story.get(FIELD))
    if approval is None:
        reason = reason or "malformed"
    else:
        reason = "head_mismatch"
    logger.warning(
        "merge approval ignored: %s",
        reason,
        extra={
            "plan_name": plan_name,
            "story_key": story.get("key"),
            "reason": reason,
        },
    )
    story.pop(FIELD, None)
    return None


def carry_forward(story: dict[str, Any], rebased_from: object, pushed_sha: str) -> bool:
    """Move a valid approval from the head the pipeline rebased to the one it pushed.

    Only an approval that covered ``rebased_from`` moves: one on an older head
    stays where it is and is then invalid. Returns True when it moved.
    """
    approval, _reason = validate(story.get(FIELD))
    if approval is None or approval["head_sha"] != rebased_from:
        return False
    if not _is_text(pushed_sha):
        return False
    story[FIELD] = {**approval, "head_sha": pushed_sha}
    return True


def record_landing(plan_name: str, key: str, story: dict[str, Any]) -> None:
    """After a successful merge: audit the approver, answer the ruling, clear the field.

    Called only once the merge has succeeded, so a failed merge keeps the
    approval for the next tick. A field that is not a valid approval is
    cleared without an audit record.
    """
    approval = current(plan_name, story)
    story.pop(FIELD, None)
    if approval is None:
        return
    from .audit import record_audit
    from .triage_outcomes import record_resolution_if_ruled

    record_audit(
        plan_name,
        action="story.merge",
        outcome="allowed",
        target={"plan": plan_name, "story": key},
        detail={"approved_by": approval["by"], "head_sha": approval["head_sha"]},
    )
    record_resolution_if_ruled(
        plan_name,
        key,
        human_action="merge_held",
        new_status="done",
        principal=approval["by"],
        head_sha=approval["head_sha"],
    )
