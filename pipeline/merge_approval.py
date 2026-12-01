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
from datetime import UTC, datetime
from typing import Any

from .ci_red_after_approval import CI_NOT_STARTED_PREFIX

logger = logging.getLogger(__name__)

FIELD = "merge_approval"
_TEXT_FIELDS = ("by", "head_sha", "review_sha")

#: Set on the story when a gate failure voids the approval; the record is kept
#: so the operator can see why an approved story is held again.
VOID_FIELD = "merge_approval_voided"
VOID_DETAIL_FIELD = "merge_approval_void_detail"
VOID_EVENT = "merge_approval_voided"
VOID_AUDIT_ACTION = "story.merge_approval_voided"
VOID_REASONS = frozenset(
    {
        "ci_failed",
        "ci_timeout",
        "ci_unreadable",
        "ci_not_started",
        "rebase_conflict",
        "rebase_failed",
        "push_rejected",
        "reverify_failed",
        "build_reverify_failed",
        "gate_failed",
        "head_changed",
        "review_changed",
        "merge_refused",
    }
)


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
    # The ruling was made on the reviewed head; the rebase moved head_sha to the
    # pushed commit, so the resolution names review_sha.
    record_resolution_if_ruled(
        plan_name,
        key,
        human_action="merge_held",
        new_status="done",
        principal=approval["by"],
        head_sha=approval["review_sha"],
    )


def reason_for_gate_failure(gate_error: str, *, from_reverify: bool) -> str:
    """The void reason code for a merge gate's failure text.

    ``from_reverify`` says the failure came from the re-verify, whose text is
    the job's own and names no stage; the CI and rebase stages name theirs.
    """
    if gate_error.startswith("build reverify fail"):
        return "build_reverify_failed"
    if from_reverify:
        return "reverify_failed"
    if gate_error.startswith("rebase:"):
        return "rebase_conflict" if "conflict" in gate_error.lower() else "rebase_failed"
    if gate_error.startswith("push:"):
        return "push_rejected"
    if gate_error.startswith("ci fail:"):
        return "ci_failed"
    if gate_error.startswith("ci pending:"):
        return "ci_timeout"
    if gate_error.startswith("ci unreadable:"):
        return "ci_unreadable"
    if gate_error.startswith(f"{CI_NOT_STARTED_PREFIX}:"):
        return "ci_not_started"
    return "gate_failed"


def gate_detail(gate_error: str) -> str:
    """The gate's own detail after its stage prefix (``ci fail: red`` -> ``red``)."""
    _prefix, sep, detail = gate_error.partition(": ")
    return detail if sep else gate_error


def void(
    plan_name: str, key: str, story: dict[str, Any], reason: str, detail: str = ""
) -> bool:
    """Void the approval on ``story`` because a gate failed; True when voided.

    Clears ``merge_approval``, keeps a ``merge_approval_voided`` record and
    publishes one story event and one audit record. With no approval it does
    nothing, so a later tick over the same failure publishes nothing more. A
    malformed field is removed without a record, as ``record_landing`` does.
    The story's status is left to the caller's gate handling.
    """
    if reason not in VOID_REASONS:
        raise ValueError(f"unknown merge approval void reason: {reason!r}")
    if FIELD not in story:
        return False
    approval, _reason = validate(story.pop(FIELD))
    if approval is None:
        return False
    record = {
        "at": datetime.now(UTC).isoformat(),
        "reason": reason,
        "approved_by": approval["by"],
        "approved_sha": approval["head_sha"],
    }
    story[VOID_FIELD] = record
    # The gate's own text is kept beside the record, never in it: the record is
    # audited and published, and CI output must not reach either.
    story[VOID_DETAIL_FIELD] = detail
    _audit_void(plan_name, key, record)
    _publish_void(plan_name, key, story, record)
    return True


def _audit_void(plan_name: str, key: str, record: dict[str, Any]) -> None:
    from .audit import record_audit

    record_audit(
        plan_name,
        action=VOID_AUDIT_ACTION,
        outcome="voided",
        target={"plan": plan_name, "story": key},
        detail=dict(record),
    )


def _publish_void(
    plan_name: str, key: str, story: dict[str, Any], record: dict[str, Any]
) -> None:
    # The message is fixed text: no CI output, log text or names reach it.
    from .persistence import _notify_user

    pr_url = story.get("pr_url") or None
    _notify_user(
        plan_name,
        f"{key} merge approval voided: {record['reason']}",
        story_key=key,
        severity="warning",
        event=VOID_EVENT,
        details={
            "reason": record["reason"],
            "approved_sha": record["approved_sha"],
            "pr_url": pr_url,
            "pr_number": _pr_number(pr_url),
        },
        **({"correlation_id": story["correlation_id"]} if story.get("correlation_id") else {}),
    )


def _pr_number(pr_url: str | None) -> int | None:
    """The pull or merge request number at the end of a forge URL, if it has one."""
    if not pr_url:
        return None
    tail = pr_url.rstrip("/").rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else None
