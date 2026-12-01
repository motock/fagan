"""Turn an approved, held merge whose CI fails into a CI-failed park.

Review runs on the scoped test run, so a story can be approved, held by the
merge gate, and then fail the PR's CI. The hold used to keep saying it was
waiting for a person, and triage skips merge-gate holds, so nothing acted on
the failure. This module polls CI once per tick for every approved merge-gate
park, flips such a hold to ``CI failed after approval: <names>`` (keeping the
old reason in ``merge_hold_reason``) and restores it when CI goes green again.
"""

from __future__ import annotations

import re
from typing import Any

from .module_ref import _ModuleRef

_notify_user = _ModuleRef("pipeline.persistence", "_notify_user")

CI_FAILED_PREFIX = "CI failed after approval"
CI_NOT_STARTED_PREFIX = "CI did not start"
MAX_NAMES = 5
_FAILED_RE = re.compile(r"^\s*FAILED\s+(\S+)", re.MULTILINE)


def is_ci_failed_park(story: dict[str, Any]) -> bool:
    reason = story.get("parked_reason")
    return isinstance(reason, str) and reason.startswith(CI_FAILED_PREFIX)


def is_ci_not_started_park(story: dict[str, Any]) -> bool:
    reason = story.get("parked_reason")
    return isinstance(reason, str) and reason.startswith(CI_NOT_STARTED_PREFIX)


def eligible_for_poll(story: dict[str, Any]) -> bool:
    """A parked, approved story with a PR and a merge-gate evidence snapshot."""
    return (
        story.get("status") == "parked"
        and story.get("review_verdict") == "APPROVE"
        and bool(story.get("pr_url"))
        and isinstance(story.get("merge_park_evidence"), dict)
    )


def failing_names(current: dict[str, Any]) -> list[str]:
    """Up to five failing check names or test node ids from a CI snapshot."""
    text = current.get("error")
    if not isinstance(text, str):
        return []
    names: list[str] = []
    for part in text.split("\n\n", 1)[0].split("; "):
        part = part.strip()
        if part:
            names.append(part)
    names.extend(_FAILED_RE.findall(text))
    unique = list(dict.fromkeys(names))
    return unique[:MAX_NAMES]


def _notify(plan_name: str, key: str, story: dict[str, Any], message: str, event: str) -> None:
    extra = {"correlation_id": story["correlation_id"]} if story.get("correlation_id") else {}
    _notify_user(plan_name, message, event=event, story_key=key, **extra)


def _park_ci_not_started(
    plan_name: str, key: str, story: dict[str, Any], current: dict[str, Any]
) -> bool:
    """Park once on a CI whose jobs never started, keeping the first hold reason."""
    reason = str(current.get("error") or "job did not start")
    if not is_ci_failed_park(story):
        story["merge_hold_reason"] = story.get("parked_reason")
    story["parked_reason"] = f"{CI_NOT_STARTED_PREFIX}: {reason}"
    story["merge_park_evidence"] = {"pr_checks": current}
    _notify(
        plan_name,
        key,
        story,
        f"{key} CI did not start: {story['pr_url']} - {reason}",
        "story_ci_not_started",
    )
    return True


def apply_ci_state(
    plan_name: str, key: str, story: dict[str, Any], current: dict[str, Any]
) -> bool:
    """Apply one polled CI state; True when the story's park changed."""
    state = current.get("state")
    if state == "not_started" and not is_ci_not_started_park(story):
        return _park_ci_not_started(plan_name, key, story, current)
    if state == "fail" and not is_ci_failed_park(story):
        names = ", ".join(failing_names(current)) or "see PR checks"
        if not is_ci_not_started_park(story):
            story["merge_hold_reason"] = story.get("parked_reason")
        story["parked_reason"] = f"{CI_FAILED_PREFIX}: {names}"
        story["merge_park_evidence"] = {"pr_checks": current}
        # Red CI voids a human approval. The park itself is unchanged: this
        # runs once, on the transition into the CI-failed park.
        from . import merge_approval

        merge_approval.void(plan_name, key, story, "ci_failed")
        _notify(
            plan_name,
            key,
            story,
            f"{key} CI failed after approval: {story['pr_url']} - {names}",
            "story_ci_failed_after_approval",
        )
        return True
    if state == "pass" and _is_ci_hold_park(story) and "merge_hold_reason" in story:
        story["parked_reason"] = story.pop("merge_hold_reason")
        # Restored here (watch_ci_after_approval), not by the re-ruling poll,
        # because a CI-failed park's reason is not the hold reason. The
        # snapshot stays at the failed state so the merge re-ruling sees
        # fail -> pass as a transition and rules once; it refreshes the snapshot.
        _notify(
            plan_name,
            key,
            story,
            f"{key} CI is green again; the merge is held for a person: {story['pr_url']}",
            "story_ci_green_after_approval",
        )
        return True
    return False


def _is_ci_hold_park(story: dict[str, Any]) -> bool:
    return is_ci_failed_park(story) or is_ci_not_started_park(story)


def watch_ci_after_approval(plan_name: str, key: str, story: dict[str, Any]) -> bool:
    """Poll CI once for an eligible parked story and apply the result."""
    if not eligible_for_poll(story):
        return False
    from .merge_readjudication import gather_current_ci

    current = gather_current_ci(plan_name, key, story)
    if current is None:
        return False
    return apply_ci_state(plan_name, key, story, current)
