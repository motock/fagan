"""A gate failure after a human approval voids the approval, once, with an event.

Driven through the REAL ``pipeline.advance_merge._adjudicate_merges`` loop
against the manifest on disk. Only the external boundaries are faked: git (the
remote tip and the rebase/push), gh (CI status, the re-verify, the merge
itself), the audit file, the notification bus, and time.

The contract these tests pin down:

* a gate failure (CI red or cancelled, CI timeout, rebase conflict, push
  rejected, re-verify red, a foreign head, a refused merge) clears
  ``merge_approval`` and writes ``merge_approval_voided``;
* exactly one ``merge_approval_voided`` story event and one audit record are
  published per void, and a second tick over the same failure publishes nothing;
* the story's status after a void is the status the same gate failure gives
  today: the void adds a record and an event, it changes no routing;
* CI still pending keeps the approval and publishes nothing;
* a voided approval does not merge when CI later turns green;
* the event carries the plan's namespace and no CI text.
"""

# ruff: noqa: F811
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

import pipeline.advance as adv
from pipeline import advance_merge, review_merge_binding
from pipeline import config as _owner_config
from pipeline import merge as merge_mod
from pipeline import merge_approval as approval_mod
from pipeline.actor import bind_namespace
from tests.unit._pipeline_mcp_server_test_helpers import (  # noqa: F401
    _write_manifest,
    plan_dir,
)

PLAN = "void-plan"
KEY = "VOID-1"
AT = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
PR_URL = "https://github.com/acme/app/pull/42"
EVENT = "merge_approval_voided"


def _story(**over):
    story = {
        "summary": "approved high-risk story",
        "status": "pr_open",
        "worktree": "",
        "pr_url": PR_URL,
        "review_verdict": "APPROVE",
        "review_verdict_sha": "head-1",
        "risk": "high",
        "dependencies": [],
    }
    story.update(over)
    return story


def _approved_story(**over):
    story = _story(**over)
    approval_mod.stamp(story, by="alice", at=AT, head_sha="head-1")
    return story


def _load(plan_dir) -> dict:
    return json.loads((plan_dir / f"{PLAN}.manifest.json").read_text())["stories"][KEY]


def _summary() -> dict:
    return {"parked": [], "notify": [], "failed": [], "merged": [], "ci_pending": []}


def _tick(plan_dir) -> dict:
    advance_merge._adjudicate_merges(PLAN, _summary())
    return _load(plan_dir)


def _void_events(state) -> list[dict]:
    return [kw for _plan, _message, kw in state["events"] if kw.get("event") == EVENT]


@pytest.fixture
def gate(plan_dir, monkeypatch):
    """Wire the loop's boundaries to a mutable state; return the state."""
    state = {
        "ci": {"state": "success", "error": ""},
        "pending_expired": False,
        "rebase": ("", "head-1"),
        "reverify": {"state": "pass", "error": ""},
        "tip": "head-1",
        "merge_error": None,
        "merged": [],
        "events": [],
        "audits": [],
    }
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTONOMY", "full", raising=False)
    monkeypatch.setattr(_owner_config, "PIPELINE_RISK_THRESHOLD", "low", raising=False)
    monkeypatch.setattr(
        advance_merge, "_readjudicate_parked_merge_hold", lambda *a, **k: None
    )
    monkeypatch.setattr(adv, "_rebase_and_push_for_merge", lambda *a, **k: state["rebase"])
    monkeypatch.setattr(adv, "_merge_gate_ci_status", lambda *a, **k: state["ci"])
    monkeypatch.setattr(adv, "_ci_pending_expired", lambda *a, **k: state["pending_expired"])
    monkeypatch.setattr(adv, "_reverify_acceptance", lambda *a, **k: state["reverify"])
    monkeypatch.setattr(adv, "_reverify_build", lambda *a, **k: {"state": "pass", "error": ""})
    monkeypatch.setattr(review_merge_binding, "branch_head_sha", lambda *a, **k: state["tip"])
    monkeypatch.setattr(
        merge_mod,
        "_adjudicate_high_risk_merge",
        lambda *a, **k: {"action": "park", "reason": "held for a person"},
    )

    def _merge_pr(worktree, story_key):
        if state["merge_error"] is not None:
            raise state["merge_error"]
        state["merged"].append(story_key)

    monkeypatch.setattr(adv, "_merge_pr", _merge_pr)
    monkeypatch.setattr(adv, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr(adv, "_default_branch", lambda: "master")
    monkeypatch.setattr(adv, "_mcp_self_source_touched", lambda *a, **k: "")
    monkeypatch.setattr(adv, "_mark_plane_done", lambda *a, **k: None)
    monkeypatch.setattr(adv, "_maybe_record_retro", lambda *a, **k: None)
    monkeypatch.setattr("pipeline.plan_completion.notify_if_plan_completed", lambda *a, **k: None)
    monkeypatch.setattr(
        "pipeline.persistence._notify_user",
        lambda plan, message, **kw: state["events"].append((plan, message, kw)),
    )
    monkeypatch.setattr(
        "pipeline.audit.record_audit",
        lambda plan, **kw: state["audits"].append((plan, kw)),
    )
    return state


# Each scenario breaks one gate, and names the status today's handling gives.
def _ci_fail(state):
    state["ci"] = {"state": "fail", "error": "FAILED tests/test_app.py::test_render"}


def _ci_cancelled(state):
    state["ci"] = {"state": "cancelled", "error": "run cancelled"}


def _ci_timeout(state):
    state["ci"] = {"state": "pending", "error": "checks still running"}
    state["pending_expired"] = True


def _ci_unreadable(state):
    state["ci"] = {"state": "unreadable", "error": "no status"}


def _rebase_conflict(state):
    state["rebase"] = ("rebase: CONFLICT (content): Merge conflict in app.py", "")


def _push_rejected(state):
    state["rebase"] = ("push: ! [rejected] agent/x -> agent/x", "")


def _reverify_failed(state):
    state["reverify"] = {"state": "fail", "error": "acceptance failed"}


def _head_changed(state):
    state["tip"] = "foreign-head"


def _merge_refused(state):
    state["merge_error"] = RuntimeError("gh refused the merge")


REASON_CASES = [
    pytest.param(_ci_fail, "ci_failed", "pr_open", id="ci_failed"),
    pytest.param(_ci_cancelled, "ci_failed", "pr_open", id="ci_cancelled_after_retry"),
    pytest.param(_ci_timeout, "ci_timeout", "pr_open", id="ci_timeout"),
    pytest.param(_ci_unreadable, "ci_unreadable", "pr_open", id="ci_unreadable"),
    pytest.param(_rebase_conflict, "rebase_conflict", "changes_requested", id="rebase_conflict"),
    pytest.param(_push_rejected, "push_rejected", "pr_open", id="push_rejected"),
    pytest.param(_reverify_failed, "reverify_failed", "pr_open", id="reverify_failed"),
    pytest.param(_head_changed, "head_changed", "parked", id="head_changed"),
    pytest.param(_merge_refused, "merge_refused", "pr_open", id="merge_refused"),
]


@pytest.mark.parametrize(("break_gate", "reason", "status"), REASON_CASES)
def test_gate_failure_clears_the_approval_and_records_the_void(
    plan_dir, gate, break_gate, reason, status
):
    break_gate(gate)
    _write_manifest(plan_dir, PLAN, {KEY: _approved_story()})

    story = _tick(plan_dir)

    assert "merge_approval" not in story
    assert story["merge_approval_voided"]["reason"] == reason
    assert story["status"] == status


@pytest.mark.parametrize(("break_gate", "reason", "status"), REASON_CASES)
def test_gate_failure_records_the_void_fields(plan_dir, gate, break_gate, reason, status):
    break_gate(gate)
    _write_manifest(plan_dir, PLAN, {KEY: _approved_story()})

    record = _tick(plan_dir)["merge_approval_voided"]

    assert set(record) == {"at", "reason", "approved_by", "approved_sha"}
    assert datetime.fromisoformat(record["at"]).tzinfo is not None
    assert record["approved_by"] == "alice"
    assert record["approved_sha"] == "head-1"


@pytest.mark.parametrize(("break_gate", "reason", "status"), REASON_CASES)
def test_gate_failure_publishes_exactly_one_void_event(
    plan_dir, gate, break_gate, reason, status
):
    break_gate(gate)
    _write_manifest(plan_dir, PLAN, {KEY: _approved_story()})

    _tick(plan_dir)

    events = _void_events(gate)
    assert len(events) == 1
    assert events[0]["story_key"] == KEY
    assert events[0]["details"] == {
        "reason": reason,
        "approved_sha": "head-1",
        "pr_url": PR_URL,
        "pr_number": 42,
    }


@pytest.mark.parametrize(("break_gate", "reason", "status"), REASON_CASES)
def test_gate_failure_writes_one_audit_record_for_the_void(
    plan_dir, gate, break_gate, reason, status
):
    break_gate(gate)
    _write_manifest(plan_dir, PLAN, {KEY: _approved_story()})

    _tick(plan_dir)

    voids = [kw for _plan, kw in gate["audits"] if kw["action"] == "story.merge_approval_voided"]
    assert len(voids) == 1
    assert voids[0]["detail"]["reason"] == reason
    assert voids[0]["detail"]["approved_by"] == "alice"
    assert voids[0]["detail"]["approved_sha"] == "head-1"


def test_ci_pending_keeps_the_approval_and_publishes_nothing(plan_dir, gate):
    gate["ci"] = {"state": "pending", "error": "checks still running"}
    _write_manifest(plan_dir, PLAN, {KEY: _approved_story()})

    story = _tick(plan_dir)

    assert story["merge_approval"]["by"] == "alice"
    assert "merge_approval_voided" not in story
    assert gate["events"] == []
    assert gate["audits"] == []


def test_a_second_tick_over_the_same_failure_publishes_nothing_more(plan_dir, gate):
    _ci_fail(gate)
    _write_manifest(plan_dir, PLAN, {KEY: _approved_story()})

    _tick(plan_dir)
    _tick(plan_dir)

    assert len(_void_events(gate)) == 1
    assert len([kw for _p, kw in gate["audits"] if kw["action"] == "story.merge_approval_voided"]) == 1


def test_a_voided_approval_does_not_merge_when_ci_later_turns_green(plan_dir, gate):
    _ci_fail(gate)
    _write_manifest(plan_dir, PLAN, {KEY: _approved_story()})
    _tick(plan_dir)
    gate["ci"] = {"state": "success", "error": ""}

    story = _tick(plan_dir)

    assert gate["merged"] == []
    assert story["status"] != "done"


def test_the_void_event_carries_no_ci_text(plan_dir, gate):
    gate["ci"] = {"state": "fail", "error": "FAILED tests/x.py::test_secret - SECRETTRACE line 12"}
    _write_manifest(plan_dir, PLAN, {KEY: _approved_story()})

    _tick(plan_dir)

    rendered = json.dumps(_void_events(gate)) + json.dumps(gate["audits"], default=str)
    assert "SECRETTRACE" not in rendered
    assert "test_secret" not in rendered


def test_the_void_event_names_the_approver_only_by_subject_in_the_audit(plan_dir, gate):
    _ci_fail(gate)
    _write_manifest(plan_dir, PLAN, {KEY: _approved_story()})

    _tick(plan_dir)

    assert "alice" not in json.dumps(_void_events(gate))


def test_a_refused_approval_field_is_removed_without_an_event(gate):
    story = _story(merge_approval={"by": "", "at": AT.isoformat(), "head_sha": "head-1"})

    assert approval_mod.void(PLAN, KEY, story, "ci_failed") is False

    assert "merge_approval" not in story
    assert gate["events"] == []
    assert gate["audits"] == []


def test_void_without_an_approval_does_nothing(gate):
    story = _story()

    assert approval_mod.void(PLAN, KEY, story, "ci_failed") is False

    assert "merge_approval_voided" not in story
    assert gate["events"] == []


def test_void_rejects_an_unknown_reason_code(gate):
    story = _approved_story()

    with pytest.raises(ValueError, match="reason"):
        approval_mod.void(PLAN, KEY, story, "because_it_felt_wrong")

    assert "merge_approval" in story


def test_the_void_event_carries_the_plan_namespace(plan_dir, monkeypatch):
    # The file audit log serves the default namespace only; this test is about
    # the event's namespace, so the audit write is not the subject here.
    monkeypatch.setattr("pipeline.audit.record_audit", lambda *a, **k: None)
    published: list[dict] = []

    class _Bus:
        def publish(self, event):
            published.append(event)

        def delivers(self, _kind):
            return True

    monkeypatch.setattr("pipeline.event_wiring.get_bus", lambda: _Bus())
    story = _approved_story()

    with bind_namespace("team-alpha"):
        approval_mod.void(PLAN, KEY, story, "ci_failed")

    (event,) = [e for e in published if e["payload"].get("event") == EVENT]
    assert event["namespace"] == "team-alpha"
    assert event["plan"] == PLAN
    assert event["payload"]["story_key"] == KEY
    assert event["payload"]["details"]["reason"] == "ci_failed"


def test_clearing_a_review_field_on_unblock_removes_the_approval(plan_dir):
    from pipeline.unpark import clear_story_fields

    _write_manifest(plan_dir, PLAN, {KEY: _approved_story()})

    clear_story_fields(PLAN, KEY, ["review_verdict"])

    story = _load(plan_dir)
    assert "merge_approval" not in story
    assert "merge_approval_voided" not in story


def test_clearing_a_retry_counter_on_unblock_keeps_the_approval(plan_dir):
    from pipeline.unpark import clear_story_fields

    _write_manifest(plan_dir, PLAN, {KEY: _approved_story(rework_attempts=2)})

    clear_story_fields(PLAN, KEY, ["rework_attempts"])

    assert _load(plan_dir)["merge_approval"]["by"] == "alice"


def test_a_review_that_is_not_approve_voids_the_approval(gate):
    from pipeline.review_orchestrator import _bind_review_verdict

    story = _approved_story()

    _bind_review_verdict(PLAN, KEY, story, "REQUEST_CHANGES", "head-1")

    assert "merge_approval" not in story
    assert story["merge_approval_voided"]["reason"] == "review_changed"
    assert len(_void_events(gate)) == 1


def test_an_approve_review_keeps_the_approval(gate):
    from pipeline.review_orchestrator import _bind_review_verdict

    story = _approved_story()

    _bind_review_verdict(PLAN, KEY, story, "APPROVE", "head-1")

    assert story["merge_approval"]["by"] == "alice"
    assert gate["events"] == []


def test_a_ci_red_park_after_approval_voids_the_approval(plan_dir, gate, monkeypatch):
    from pipeline.ci_red_after_approval import watch_ci_after_approval

    monkeypatch.setattr(
        "pipeline.merge_readjudication.gather_current_ci",
        lambda *a, **k: {"state": "fail", "error": "FAILED tests/x.py::test_y"},
    )
    story = _approved_story(
        status="parked",
        parked_reason="held for a person",
        merge_park_evidence={"pr_checks": {}},
    )

    assert watch_ci_after_approval(PLAN, KEY, story) is True

    assert story["parked_reason"].startswith("CI failed after approval")
    assert story["status"] == "parked"
    assert "merge_approval" not in story
    assert len(_void_events(gate)) == 1
    assert _void_events(gate)[0]["details"]["reason"] == "ci_failed"
