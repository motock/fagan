"""Tests for the ``own_test_failure`` park class (story tfd-01).

A failed story whose own test run named one to ten ``FAILED <node id>`` lines,
with no rework, red PR check or other signal, used to classify as ``unknown``,
whose allowed actions exclude ``rebrief``. The class makes ``rebrief`` available.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import pipeline.server as p
from pipeline import persistence as ppers
from pipeline import triage
from pipeline import triage_rebrief as tr
from pipeline.store import FileStore
from pipeline.triage_park_classes import (
    ALLOWED_ACTIONS,
    check_ruling_allowed,
    classify_park,
)

_REPO = Path(__file__).resolve().parents[2]


def _failed_lines(count: int) -> str:
    return "".join(f"FAILED tests/unit/test_a.py::test_{i} - AssertionError\n" for i in range(count))


def _story(count: int = 1, **overrides) -> dict:
    story = {
        "status": "failed",
        "last_test_check": {"returncode": 1, "stdout_tail": _failed_lines(count), "stderr_tail": ""},
    }
    story.update(overrides)
    return story


def _park(story: dict):
    check = story.get("last_test_check")
    output = check.get("stdout_tail") if isinstance(check, dict) else None
    return classify_park(story, {"test_output": output})


def test_one_failing_id_matches_with_facts():
    park = _park(_story(1))
    assert (park.name, park.facts) == (
        "own_test_failure",
        {"failing_ids": ["tests/unit/test_a.py::test_0"], "count": 1},
    )


def test_ten_failing_ids_match():
    park = _park(_story(10))
    assert park.name == "own_test_failure"
    assert park.facts["count"] == 10


def test_eleven_failing_ids_do_not_match():
    assert _park(_story(11)).name == "unknown"


def test_duplicate_ids_are_counted_once():
    story = _story(1)
    story["last_test_check"]["stdout_tail"] *= 12
    assert _park(story).facts["count"] == 1


def test_no_failed_line_stays_unknown():
    story = _story(0)
    story["last_test_check"]["stdout_tail"] = "1 error in collection\n"
    assert _park(story).name == "unknown"


def test_returncode_zero_with_stray_failed_word_does_not_match():
    story = _story(1)
    story["last_test_check"]["returncode"] = 0
    assert _park(story).name == "unknown"


@pytest.mark.parametrize("returncode", [None, "1", True, 1.0])
def test_non_integer_returncode_does_not_match(returncode):
    story = _story(1)
    story["last_test_check"]["returncode"] = returncode
    assert _park(story).name == "unknown"


@pytest.mark.parametrize("check", [None, "FAILED a::b", ["FAILED a::b"], 3])
def test_missing_or_non_dict_last_test_check_does_not_match_or_raise(check):
    story = {"status": "failed", "last_test_check": check}
    assert classify_park(story, {"test_output": _failed_lines(1)}).name == "unknown"


def test_absent_last_test_check_does_not_match():
    assert classify_park({"status": "failed"}, {"test_output": _failed_lines(1)}).name == "unknown"


def test_scope_conflict_wins():
    story = _story(1, scope_conflict={"paths": ["pipeline/x.py"]})
    assert _park(story).name == "scope_gate"


def test_red_pr_check_wins():
    story = _story(1, merge_park_evidence={"pr_checks": {"state": "fail"}})
    assert _park(story).name == "ci_red_after_rework"


def test_rebase_conflict_wins():
    story = _story(1, parked_reason="rebase conflict: CONFLICT (content): Merge conflict in pipeline/x.py")
    assert _park(story).name == "rebase_conflict"


def test_wins_over_agent_failed_after_push():
    assert _park(_story(1, last_commit="abc123")).name == "own_test_failure"


def test_allowed_actions():
    assert ALLOWED_ACTIONS["own_test_failure"] == frozenset({"rebrief", "escalate_model", "park_for_human"})


@pytest.mark.parametrize("action", ["rebrief", "escalate_model", "park_for_human"])
def test_check_ruling_allowed_accepts(action):
    assert check_ruling_allowed(_park(_story(1)), action)


@pytest.mark.parametrize("action", ["split_story", "mark_done", "patch_acceptance", "amend_scope"])
def test_check_ruling_allowed_refuses(action):
    assert not check_ruling_allowed(_park(_story(1)), action)


def test_policy_and_reference_name_the_class():
    policy = (_REPO / "overlord-policy.md").read_text(encoding="utf-8")
    rows = [line for line in policy.splitlines() if line.startswith("| `own_test_failure`")]
    assert len(rows) == 1 and "`rebrief`" in rows[0]
    assert "own_test_failure" in (_REPO / "REFERENCE.md").read_text(encoding="utf-8")


def test_rebrief_executor_accepts_the_class_and_stores_diagnosis(tmp_path, monkeypatch):
    plan_dir = tmp_path / "plans"
    plan_dir.mkdir()
    monkeypatch.setattr(p, "PLAN_DIR", plan_dir)
    monkeypatch.setattr(ppers, "PLAN_DIR", plan_dir)
    monkeypatch.setattr(tr, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr(triage, "_notify_user", lambda *a, **k: None)
    story = _story(1, summary="s", rework_attempts=0)
    manifest = {"plan": "tfd", "stories": {"tfd-x": story}}
    FileStore().save_manifest("tfd", manifest)

    result = tr.execute_rebrief("tfd", "tfd-x", story, {"action": "rebrief", "diagnosis": "Fix test_0."}, manifest)

    assert result == "rebrief"
    assert story["status"] == "todo"
    entry = story["triage_diagnosis"][-1]
    assert (entry["text"], entry["class"]) == ("Fix test_0.", "own_test_failure")
