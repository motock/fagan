"""``pipeline.story_outcomes`` is the public outcome definition the console reads.

It reduces a plan's notification records to one payload per story key, using
the same per-story metrics and the same collapse as the plan completion report,
so the console's first-pass rate, rework rounds and gate counts cannot drift
from the report.  These tests pin the gate mapping, the payload contract, the
collapse equivalence with ``compute_plan_rollup`` and the module's import
surface.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from pipeline import story_outcomes
from pipeline.story_metrics import compute_plan_rollup, compute_story_metrics
from pipeline.story_outcomes import GATES, gate_of
from pipeline.story_outcomes import story_outcomes as outcomes_for

IMPL_PATH = Path(story_outcomes.__file__)

T1 = "2026-12-01T10:00:00+00:00"
T2 = "2026-12-01T11:00:00+00:00"
T3 = "2026-12-01T12:00:00+00:00"


def _rec(event, story_key="s1", ts=T1, **extra):
    record = {"event": event, "story_key": story_key, "ts": ts, "message": "m"}
    record.update(extra)
    return record


# --- gate_of ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        ({"event": "review_changes_requested"}, "review"),
        ({"event": "review_changes_requested", "role": "review"}, "review"),
        ({"event": "review_changes_requested", "role": "security"}, "security"),
        ({"event": "review_changes_requested", "role": "scope_gate"}, "scope_gate"),
        ({"event": "tests_failed"}, "tests"),
        ({"event": "merge_ci_rework"}, "ci"),
        ({"event": "story_ci_failed_after_approval"}, "ci"),
    ],
)
def test_should_map_each_rejecting_event_and_role_to_its_gate(record, expected):
    assert gate_of(record) == expected


def test_should_count_unknown_role_on_review_changes_requested_as_review():
    assert gate_of({"event": "review_changes_requested", "role": "bogus"}) == "review"


def test_should_count_review_changes_requested_with_null_role_as_review():
    assert gate_of({"event": "review_changes_requested", "role": None}) == "review"


@pytest.mark.parametrize(
    "record",
    [
        {"event": "scope_gate_failed"},
        {"event": "story_merged"},
        {"event": "no_such_event"},
        {"message": "no event key"},
        None,
        ["review_changes_requested"],
        "review_changes_requested",
    ],
)
def test_should_return_none_for_records_that_do_not_send_a_story_back(record):
    assert gate_of(record) is None


def test_should_expose_the_five_gates_in_order():
    assert GATES == ("review", "security", "scope_gate", "tests", "ci")


# --- story_outcomes: payload contract --------------------------------------


def test_should_return_empty_mapping_for_no_records():
    assert outcomes_for([]) == {}


def test_should_ignore_records_without_a_story_key_and_non_dict_records():
    records = [
        _rec("story_merged", story_key=None),
        _rec("story_merged", story_key=""),
        {"event": "story_merged", "ts": T1},
        "not a record",
        None,
    ]

    assert outcomes_for(records) == {}


def test_should_key_payloads_by_story_key_and_keep_only_the_documented_keys():
    records = [_rec("story_merged", story_key="s1"), _rec("tests_failed", story_key="s2")]

    outcomes = outcomes_for(records)

    expected_keys = {
        "merged",
        "merged_ts",
        "rework_cycles",
        "escalations",
        "dispatch_failures",
        "first_pass_clean",
        "human_unparks",
        "person_merge_approvals",
        "catches",
        "catch_ts",
    }
    assert set(outcomes) == {"s1", "s2"}
    assert set(outcomes["s1"]) == expected_keys
    assert set(outcomes["s2"]) == expected_keys


def test_should_never_copy_message_text_or_other_record_fields_into_the_payload():
    record = _rec(
        "review_changes_requested",
        role="security",
        message="secret review text",
        approver="jane@example.com",
    )

    payload = outcomes_for([record, _rec("story_merged")])["s1"]

    flat = repr(payload)
    assert "secret review text" not in flat
    assert "jane@example.com" not in flat


def test_should_lay_out_catches_with_a_zero_for_every_gate_when_absent():
    payload = outcomes_for([_rec("story_merged")])["s1"]

    assert payload["catches"] == {gate: 0 for gate in GATES}
    assert payload["catch_ts"] == []


# --- story_outcomes: outcome semantics -------------------------------------


def test_should_count_a_security_rejection_then_a_merge_as_a_dirty_merged_story():
    records = [
        _rec("review_changes_requested", role="security", ts=T1),
        _rec("story_merged", ts=T2),
    ]

    payload = outcomes_for(records)["s1"]

    assert payload["catches"]["security"] == 1
    assert payload["first_pass_clean"] is False
    assert payload["merged"] is True
    assert payload["merged_ts"] == T2


def test_should_not_count_a_scope_gate_failed_record_as_a_catch():
    records = [_rec("scope_gate_failed", ts=T1), _rec("story_merged", ts=T2)]

    payload = outcomes_for(records)["s1"]

    assert payload["catches"] == {gate: 0 for gate in GATES}


def test_should_count_human_unparks_and_person_merge_approvals():
    records = [
        _rec("story_unparked_manually", ts=T1),
        _rec("story_unparked_manually", ts=T2),
        _rec("story_merge_approved", ts=T3),
    ]

    payload = outcomes_for(records)["s1"]

    assert payload["human_unparks"] == 2
    assert payload["person_merge_approvals"] == 1


def test_should_report_zero_human_interventions_for_a_story_with_neither():
    payload = outcomes_for([_rec("story_merged")])["s1"]

    assert payload["human_unparks"] == 0
    assert payload["person_merge_approvals"] == 0


def test_should_list_catches_oldest_first_and_omit_a_catch_without_a_string_ts():
    records = [
        _rec("tests_failed", ts=T3),
        _rec("merge_ci_rework", ts=T1),
        _rec("review_changes_requested", role="security", ts=None),
        _rec("review_changes_requested", role="scope_gate", ts=T2),
    ]

    payload = outcomes_for(records)["s1"]

    assert payload["catches"]["security"] == 1
    assert payload["catches"]["ci"] == 1
    assert payload["catches"]["tests"] == 1
    assert payload["catches"]["scope_gate"] == 1
    assert payload["catch_ts"] == [["ci", T1], ["scope_gate", T2], ["tests", T3]]


# --- story_outcomes: collapse equivalence with the completion report -------


def test_should_collapse_two_correlation_groups_of_one_story_like_the_plan_rollup():
    records = [
        _rec("dispatch_failed", story_key="s1", correlation_id="c1", ts=T1),
        _rec("review_changes_requested", role="security", story_key="s1", correlation_id="c2", ts=T2),
        _rec("story_merged", story_key="s1", correlation_id="c2", ts=T3),
    ]

    payload = outcomes_for(records)["s1"]
    rollup = compute_plan_rollup(list(compute_story_metrics(records).values()))

    assert rollup["stories_total"] == 1
    assert payload["dispatch_failures"] == rollup["total_dispatch_failures"] == 1
    assert payload["rework_cycles"] == rollup["total_rework_cycles"] == 1
    assert payload["escalations"] == rollup["total_escalations"] == 0
    assert payload["merged"] is True
    assert payload["first_pass_clean"] is False
    assert rollup["first_pass_clean_rate"] == 0.0


def test_should_match_compute_story_metrics_first_pass_for_a_clean_story():
    records = [_rec("story_merged", story_key="s1", correlation_id="c1", ts=T1)]

    payload = outcomes_for(records)["s1"]
    rollup = compute_plan_rollup(list(compute_story_metrics(records).values()))

    assert payload["first_pass_clean"] is True
    assert rollup["first_pass_clean_rate"] == 1.0


# --- module surface --------------------------------------------------------


def test_should_import_only_the_stdlib_and_pipeline_story_metrics():
    tree = ast.parse(IMPL_PATH.read_text(encoding="utf-8"), filename=str(IMPL_PATH))
    stdlib = sys.stdlib_module_names
    pipeline_imports: set[str] = set()
    other_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                other_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module == "pipeline":
                pipeline_imports.update(f"pipeline.{alias.name}" for alias in node.names)
            elif node.module and node.module.startswith("pipeline."):
                pipeline_imports.add(node.module)
            elif node.module:
                other_roots.add(node.module.split(".")[0])

    assert pipeline_imports == {"pipeline.story_metrics"}
    assert other_roots - set(stdlib) == set()
