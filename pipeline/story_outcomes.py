"""Public story outcome definitions, reduced from a plan's notification records.

The enterprise console's Insights page reads these so its first-pass rate,
rework rounds and gate counts match the plan completion report exactly.
``story_outcomes(records)`` returns one payload per story key with:

* ``merged``, ``merged_ts``, ``rework_cycles``, ``escalations``,
  ``dispatch_failures`` and ``first_pass_clean`` - copied from
  ``story_metrics.compute_story_metrics`` after the same per-story collapse
  ``compute_plan_rollup`` applies;
* ``human_unparks`` - the story's ``story_unparked_manually`` records;
* ``person_merge_approvals`` - the story's ``story_merge_approved`` records;
* ``catches`` - the story's records counted by ``gate_of`` for every gate in
  ``GATES`` (zero when absent);
* ``catch_ts`` - ``[gate, ts]`` pairs, oldest first, one per counted catch
  whose ``ts`` is a string, so a reader can count catches in a time window.

``gate_of(record)`` names the gate a record sent its story back to.  A
``review_changes_requested`` record without ``role`` (history written before
the role was recorded) counts as ``review``.  ``scope_gate_failed`` is not a
catch: the scope gate's rejection is counted once, through its
``review_changes_requested`` record.

This module does no I/O.  It is stdlib-only apart from ``pipeline.story_metrics``.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from pipeline import story_metrics

__all__ = ["GATES", "gate_of", "story_outcomes"]

GATES: tuple[str, ...] = ("review", "security", "scope_gate", "tests", "ci")

_REVIEW_EVENT = "review_changes_requested"
_TESTS_EVENT = "tests_failed"
_CI_EVENTS = frozenset({"merge_ci_rework", "story_ci_failed_after_approval"})
_SCOPED_ROLES = ("security", "scope_gate")
_UNPARK_EVENT = "story_unparked_manually"
_APPROVAL_EVENT = "story_merge_approved"


def gate_of(record: dict) -> str | None:
    """Return the gate a notification record says sent its story back, or None."""
    if not isinstance(record, dict):
        return None
    event = record.get("event")
    if not isinstance(event, str):
        return None
    if event == _REVIEW_EVENT:
        role = record.get("role")
        return role if role in _SCOPED_ROLES else "review"
    if event == _TESTS_EVENT:
        return "tests"
    if event in _CI_EVENTS:
        return "ci"
    return None


def story_outcomes(records: list[dict]) -> dict[str, dict]:
    """Reduce a plan's notification records to one outcome payload per story key."""
    keyed = [record for record in records if isinstance(record, dict) and record.get("story_key")]
    if not keyed:
        return {}

    # Same collapse compute_plan_rollup applies, so Insights and the completion
    # report cannot drift.  A deliberate in-package use of a private helper.
    stories = story_metrics._collapse_shared_story_keys(
        list(story_metrics.compute_story_metrics(keyed).values())
    )

    unparks: Counter[str] = Counter()
    approvals: Counter[str] = Counter()
    catches: defaultdict[str, Counter[str]] = defaultdict(Counter)
    catch_ts: defaultdict[str, list[list[str]]] = defaultdict(list)
    for record in keyed:
        key = str(record["story_key"])
        event = record.get("event")
        if event == _UNPARK_EVENT:
            unparks[key] += 1
        elif event == _APPROVAL_EVENT:
            approvals[key] += 1
        gate = gate_of(record)
        if gate is None:
            continue
        catches[key][gate] += 1
        ts = record.get("ts")
        if isinstance(ts, str):
            catch_ts[key].append([gate, ts])

    return {
        story["story_key"]: _payload(story, unparks, approvals, catches, catch_ts)
        for story in stories
    }


def _payload(
    story: dict[str, Any],
    unparks: Counter[str],
    approvals: Counter[str],
    catches: defaultdict[str, Counter[str]],
    catch_ts: defaultdict[str, list[list[str]]],
) -> dict[str, Any]:
    key = story["story_key"]
    return {
        "merged": bool(story["merged"]),
        "merged_ts": story["merged_ts"],
        "rework_cycles": story["rework_cycles"],
        "escalations": story["escalations"],
        "dispatch_failures": story["dispatch_failures"],
        "first_pass_clean": bool(story["first_pass_clean"]),
        "human_unparks": unparks[key],
        "person_merge_approvals": approvals[key],
        "catches": {gate: catches[key][gate] for gate in GATES},
        "catch_ts": sorted(catch_ts[key], key=lambda pair: pair[1]),
    }
