"""approve_merge records the human's approval and returns; the scheduler lands.

Driven through the real ``pipeline.server.approve_merge`` service path and the
REAL scheduler merge loop (``advance_merge._adjudicate_merges``) against the
manifest on disk. Only the external boundaries are faked: git (the remote tip
the review binding probes, and the rebase/push), gh (CI status and the merge
itself), and time (the ``wait=True`` poll).

The contract these tests pin down:

* the default call stamps ``merge_approval`` for the held head, clears the
  merge-hold park fields, wakes the scheduler and answers ``merging`` without
  rebasing, pushing, polling CI or merging;
* every existing refusal answers the same error and stamps nothing;
* a second call is a no-op; a done story answers ``done``; a call after a void
  stamps a new approval;
* a paused plan still stamps and says so, and lands on resume;
* the plan lock is free between the call and the landing;
* ``wait=True`` returns the landing, the void reason, or a clean timeout, and
  holds no lock while it waits.
"""

# ruff: noqa: F811
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

import pipeline.advance as adv
from pipeline import advance_merge, review_merge_binding, wake
from pipeline import ci as ci_mod
from pipeline import concurrency as concurrency_mod
from pipeline import merge as merge_mod
from pipeline import pr as pr_mod
from pipeline import rebase as rebase_mod
from pipeline import server as server_mod
from pipeline.actor import ANONYMOUS, actor_id, bind_principal
from tests.unit._pipeline_mcp_server_test_helpers import (  # noqa: F401
    _write_manifest,
    plan_dir,
)

PLAN = "async-approve-plan"
KEY = "ASY-1"
HEAD = "head-1"
AT = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)


def _story(**over):
    story = {
        "summary": "approved story",
        "status": "pr_open",
        "worktree": "",
        "pr_url": "",
        "review_verdict": "APPROVE",
        "review_verdict_sha": HEAD,
        "risk": "high",
        "dependencies": [],
    }
    story.update(over)
    return story


def _load(plan_dir) -> dict:
    return json.loads((plan_dir / f"{PLAN}.manifest.json").read_text())["stories"][KEY]


def _summary() -> dict:
    return {"parked": [], "notify": [], "failed": [], "merged": [], "ci_pending": []}


class _Boundaries:
    """Records every git, gh and CI call the approval path must not make."""

    def __init__(self):
        self.remote_tip = HEAD
        self.pushed = HEAD
        self.rebases = []
        self.ci_reads = []
        self.merges = []
        self.audits = []


@pytest.fixture
def boundaries(monkeypatch):
    seen = _Boundaries()

    def _rebase_and_push(*a, **k):
        seen.rebases.append(a)
        seen.remote_tip = seen.pushed
        return "", seen.pushed

    def _record_rebase(*a, **k):
        seen.rebases.append(a)
        return {"ok": True, "auto_resolved": False}

    def _ci_status(*a, **k):
        seen.ci_reads.append(a)
        return {"state": "success", "error": ""}

    def _merge_pr(worktree, story_key, **kwargs):
        seen.merges.append(story_key)

    monkeypatch.setattr(review_merge_binding, "branch_head_sha", lambda *a, **k: seen.remote_tip)
    monkeypatch.setattr(adv, "_rebase_and_push_for_merge", _rebase_and_push)
    monkeypatch.setattr(adv, "_merge_gate_ci_status", _ci_status)
    monkeypatch.setattr(adv, "_merge_pr", _merge_pr)
    # The same external boundaries as the scheduler's, as the call would reach
    # them: a call that rebased, pushed, polled CI or merged would trip these.
    monkeypatch.setattr(rebase_mod, "_rebase_onto_master", _record_rebase)
    monkeypatch.setattr(ci_mod, "_ci_status", _ci_status)
    monkeypatch.setattr(pr_mod, "_merge_pr", _merge_pr)
    monkeypatch.setattr(
        advance_merge, "_readjudicate_parked_merge_hold", lambda *a, **k: None
    )
    monkeypatch.setattr(
        advance_merge, "_merge_reverify_gate", lambda *a, **k: ("", False)
    )
    monkeypatch.setattr(adv, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr(adv, "_default_branch", lambda: "master")
    monkeypatch.setattr(adv, "_mcp_self_source_touched", lambda *a, **k: "")
    monkeypatch.setattr(adv, "_mark_plane_done", lambda *a, **k: None)
    monkeypatch.setattr(adv, "_maybe_record_retro", lambda *a, **k: None)
    monkeypatch.setattr(
        "pipeline.plan_completion.notify_if_plan_completed", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "pipeline.audit.record_audit",
        lambda plan, **kw: seen.audits.append((plan, kw)),
    )
    monkeypatch.setattr(
        merge_mod,
        "_adjudicate_high_risk_merge",
        lambda *a, **k: {"action": "park", "reason": "overlord must not be asked"},
    )
    monkeypatch.setattr("pipeline.config.PIPELINE_AUTONOMY", "full", raising=False)
    monkeypatch.setattr("pipeline.config.PIPELINE_RISK_THRESHOLD", "low", raising=False)
    return seen


def _tick(summary=None):
    """One scheduler merge pass for the plan, exactly as a tick runs it."""
    advance_merge._adjudicate_merges(PLAN, summary or _summary())


# --------------------------------------------------------------------------- #
# The default (asynchronous) call
# --------------------------------------------------------------------------- #


def test_default_call_answers_merging_with_the_approved_head(plan_dir, boundaries):
    _write_manifest(plan_dir, PLAN, {KEY: _story()})

    result = server_mod.approve_merge(PLAN, KEY)

    assert result == {
        "ok": True,
        "status": "merging",
        "story_key": KEY,
        "approved_sha": HEAD,
    }


def test_default_call_runs_no_rebase_push_ci_or_merge(plan_dir, boundaries):
    _write_manifest(plan_dir, PLAN, {KEY: _story()})

    server_mod.approve_merge(PLAN, KEY)

    assert boundaries.rebases == []
    assert boundaries.ci_reads == []
    assert boundaries.merges == []


def test_default_call_stamps_the_approval_for_the_held_head(plan_dir, boundaries):
    _write_manifest(plan_dir, PLAN, {KEY: _story()})

    server_mod.approve_merge(PLAN, KEY)

    stamped = _load(plan_dir)["merge_approval"]
    assert stamped["head_sha"] == HEAD
    assert stamped["review_sha"] == HEAD
    assert stamped["by"] == actor_id()


def test_default_call_leaves_the_story_pr_open_and_eligible(plan_dir, boundaries):
    _write_manifest(plan_dir, PLAN, {KEY: _story(status="parked")})

    server_mod.approve_merge(PLAN, KEY)

    assert _load(plan_dir)["status"] == "pr_open"


@pytest.mark.parametrize(
    "park_field",
    ["parked_reason", "merge_parked_at", "merge_park_evidence"],
)
def test_default_call_clears_each_merge_hold_park_field(plan_dir, boundaries, park_field):
    park = {
        "parked_reason": "high risk held for human review",
        "merge_parked_at": AT.isoformat(),
        "merge_park_evidence": {"pr_checks": None},
    }
    _write_manifest(plan_dir, PLAN, {KEY: _story(status="parked", **park)})

    server_mod.approve_merge(PLAN, KEY)

    assert park_field not in _load(plan_dir)


def test_default_call_requests_a_scheduler_wake(plan_dir, boundaries):
    _write_manifest(plan_dir, PLAN, {KEY: _story()})

    server_mod.approve_merge(PLAN, KEY)

    assert wake.claim_wakes() == [PLAN]


def test_second_call_answers_merging_and_changes_nothing(plan_dir, boundaries):
    _write_manifest(plan_dir, PLAN, {KEY: _story()})
    server_mod.approve_merge(PLAN, KEY)
    before = _load(plan_dir)
    wake.claim_wakes()

    result = server_mod.approve_merge(PLAN, KEY)

    assert result["status"] == "merging"
    assert _load(plan_dir) == before
    assert wake.claim_wakes() == []


def test_done_story_answers_done_and_writes_nothing(plan_dir, boundaries):
    _write_manifest(plan_dir, PLAN, {KEY: _story(status="done")})
    before = _load(plan_dir)

    result = server_mod.approve_merge(PLAN, KEY)

    assert result == {"ok": True, "status": "done", "story_key": KEY}
    assert _load(plan_dir) == before


def test_call_after_a_void_stamps_a_new_approval(plan_dir, boundaries):
    voided = {
        "at": AT.isoformat(),
        "reason": "ci_failed",
        "approved_by": "alice",
        "approved_sha": HEAD,
    }
    _write_manifest(
        plan_dir,
        PLAN,
        {KEY: _story(status="parked", merge_approval_voided=voided)},
    )

    result = server_mod.approve_merge(PLAN, KEY)

    story = _load(plan_dir)
    assert result["status"] == "merging"
    assert story["merge_approval"]["head_sha"] == HEAD
    assert story["merge_approval_voided"] == voided


def test_paused_plan_stamps_and_says_so(plan_dir, boundaries):
    manifest = {"epics": {}, "stories": {KEY: _story()}, "paused": True}
    (plan_dir / f"{PLAN}.manifest.json").write_text(json.dumps(manifest))

    result = server_mod.approve_merge(PLAN, KEY)

    assert result == {
        "ok": True,
        "status": "merging",
        "story_key": KEY,
        "approved_sha": HEAD,
        "paused": True,
    }
    assert _load(plan_dir)["merge_approval"]["head_sha"] == HEAD
    assert boundaries.merges == []


# --------------------------------------------------------------------------- #
# Refusals keep today's answer and stamp nothing
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "key, story, expected_error",
    [
        ("NOPE", _story(), "No such story NOPE"),
        (KEY, _story(status="todo"), "Story is todo, not parked/pr_open"),
        (KEY, _story(review_verdict="REJECT"), "Story was never reviewer-approved"),
    ],
    ids=["missing-story", "not-parked-or-pr-open", "not-approved"],
)
def test_refusal_keeps_its_error_and_stamps_nothing(
    plan_dir, boundaries, key, story, expected_error
):
    _write_manifest(plan_dir, PLAN, {KEY: story})

    result = server_mod.approve_merge(PLAN, key)

    assert result == {"ok": False, "error": expected_error}
    assert "merge_approval" not in _load(plan_dir)
    assert wake.claim_wakes() == []


def test_foreign_head_refuses_and_stamps_nothing(plan_dir, boundaries):
    boundaries.remote_tip = "foreign-head"
    _write_manifest(plan_dir, PLAN, {KEY: _story()})

    result = server_mod.approve_merge(PLAN, KEY)

    assert result["ok"] is False
    assert "merge_approval" not in _load(plan_dir)
    assert boundaries.merges == []


def test_unauthorized_caller_is_refused_and_nothing_is_stamped(plan_dir, boundaries):
    _write_manifest(plan_dir, PLAN, {KEY: _story()})
    before = _load(plan_dir)

    with bind_principal(ANONYMOUS):
        result = server_mod.approve_merge(PLAN, KEY)

    assert result["ok"] is False
    assert _load(plan_dir) == before
    assert wake.claim_wakes() == []


# --------------------------------------------------------------------------- #
# The scheduler lands the stamped story; the plan lock is free meanwhile
# --------------------------------------------------------------------------- #


def test_scheduler_lands_the_story_from_the_manifest_alone(plan_dir, boundaries):
    _write_manifest(plan_dir, PLAN, {KEY: _story()})
    server_mod.approve_merge(PLAN, KEY)
    # Nothing in memory survives the call: the tick reads the manifest on disk.
    assert _load(plan_dir)["merge_approval"]["head_sha"] == HEAD

    _tick()

    assert boundaries.merges == [KEY]
    assert _load(plan_dir)["status"] == "done"


def test_scheduler_records_the_approver_when_it_lands(plan_dir, boundaries):
    _write_manifest(plan_dir, PLAN, {KEY: _story()})
    server_mod.approve_merge(PLAN, KEY)

    _tick()

    (_plan, record), = [a for a in boundaries.audits if a[1]["action"] == "story.merge"]
    assert record["detail"]["approved_by"] == actor_id()


def test_dry_run_lands_a_story_a_named_human_approved(plan_dir, boundaries, monkeypatch):
    # Operator note 3: dry-run restricts unattended merges, not a human approval.
    monkeypatch.setattr("pipeline.config.PIPELINE_AUTONOMY", "dry-run", raising=False)
    _write_manifest(plan_dir, PLAN, {KEY: _story()})

    server_mod.approve_merge(PLAN, KEY)
    _tick()

    assert boundaries.merges == [KEY]
    assert _load(plan_dir)["status"] == "done"


def test_paused_plan_lands_only_after_resume(plan_dir, boundaries):
    manifest = {"epics": {}, "stories": {KEY: _story()}, "paused": True}
    (plan_dir / f"{PLAN}.manifest.json").write_text(json.dumps(manifest))
    server_mod.approve_merge(PLAN, KEY)

    adv._advance_pipeline_locked_impl(PLAN)
    assert boundaries.merges == []

    manifest = json.loads((plan_dir / f"{PLAN}.manifest.json").read_text())
    manifest["paused"] = False
    (plan_dir / f"{PLAN}.manifest.json").write_text(json.dumps(manifest))
    _tick()

    assert boundaries.merges == [KEY]


def test_plan_lock_is_free_between_the_call_and_the_landing(plan_dir, boundaries):
    _write_manifest(plan_dir, PLAN, {KEY: _story()})
    server_mod.approve_merge(PLAN, KEY)

    with concurrency_mod._plan_lock(PLAN) as acquired:
        assert acquired is True


def test_a_tick_for_the_same_plan_runs_normally_before_the_landing(plan_dir, boundaries):
    _write_manifest(plan_dir, PLAN, {KEY: _story()})
    server_mod.approve_merge(PLAN, KEY)

    result = adv._advance_pipeline_locked_impl(PLAN)

    assert "skipped" not in result
    assert boundaries.merges == [KEY]


# --------------------------------------------------------------------------- #
# wait=True
# --------------------------------------------------------------------------- #


@pytest.fixture
def clock(monkeypatch):
    """Fake time: ``sleep`` advances the clock; a hook runs at each sleep."""
    state = {"now": 1000.0, "sleeps": 0, "on_sleep": None}

    def _monotonic():
        return state["now"]

    def _sleep(seconds):
        state["sleeps"] += 1
        state["now"] += seconds
        if state["on_sleep"] is not None:
            state["on_sleep"]()

    monkeypatch.setattr("time.monotonic", _monotonic)
    monkeypatch.setattr("time.sleep", _sleep)
    return state


def test_wait_returns_the_success_shape_once_the_scheduler_lands_it(plan_dir, boundaries, clock):
    _write_manifest(plan_dir, PLAN, {KEY: _story()})
    clock["on_sleep"] = _tick

    result = server_mod.approve_merge(PLAN, KEY, wait=True)

    assert result == {"ok": True, "story_key": KEY, "status": "done"}
    assert boundaries.merges == [KEY]


def test_wait_on_a_paused_plan_answers_merging_without_polling(plan_dir, boundaries, clock):
    manifest = {"epics": {}, "stories": {KEY: _story()}, "paused": True}
    (plan_dir / f"{PLAN}.manifest.json").write_text(json.dumps(manifest))

    result = server_mod.approve_merge(PLAN, KEY, wait=True)

    assert result["status"] == "merging"
    assert result["paused"] is True
    assert clock["sleeps"] == 0


def test_wait_holds_no_plan_lock_while_it_waits(plan_dir, boundaries, clock):
    _write_manifest(plan_dir, PLAN, {KEY: _story()})
    seen_locks = []

    def _probe_lock():
        with concurrency_mod._plan_lock(PLAN) as acquired:
            seen_locks.append(acquired)
        _tick()

    clock["on_sleep"] = _probe_lock

    server_mod.approve_merge(PLAN, KEY, wait=True)

    assert seen_locks == [True]


def test_wait_returns_the_void_reason_when_ci_fails(plan_dir, boundaries, clock, monkeypatch):
    monkeypatch.setattr(
        adv, "_merge_gate_ci_status", lambda *a, **k: {"state": "fail", "error": "verify failed"}
    )
    _write_manifest(plan_dir, PLAN, {KEY: _story()})
    clock["on_sleep"] = _tick

    result = server_mod.approve_merge(PLAN, KEY, wait=True)

    assert result["ok"] is False
    assert result["reason"] == "ci_failed"
    assert result["error"].startswith("CI failing")
    assert boundaries.merges == []


def test_wait_times_out_cleanly_when_nothing_lands(plan_dir, boundaries, clock):
    _write_manifest(plan_dir, PLAN, {KEY: _story()})

    result = server_mod.approve_merge(PLAN, KEY, wait=True)

    assert result == {
        "ok": True,
        "status": "merging",
        "story_key": KEY,
        "approved_sha": HEAD,
        "timed_out": True,
    }
    assert clock["sleeps"] > 0
    assert boundaries.merges == []


def test_wait_ignores_a_void_left_by_an_earlier_approval(plan_dir, boundaries, clock):
    earlier = {
        "at": "2000-01-01T00:00:00+00:00",
        "reason": "ci_failed",
        "approved_by": "alice",
        "approved_sha": HEAD,
    }
    _write_manifest(plan_dir, PLAN, {KEY: _story(merge_approval_voided=earlier)})
    clock["on_sleep"] = _tick

    result = server_mod.approve_merge(PLAN, KEY, wait=True)

    assert result == {"ok": True, "story_key": KEY, "status": "done"}


# --------------------------------------------------------------------------- #
# Callers pass wait through
# --------------------------------------------------------------------------- #


def test_mcp_tool_passes_wait_through_to_the_service(monkeypatch):
    from pipeline import server_tools_lifecycle as tools

    calls = []

    class _Service:
        def approve_merge(self, plan_name, story_key, wait=False):
            calls.append((plan_name, story_key, wait))
            return {"ok": True, "status": "merging"}

    monkeypatch.setattr(tools, "_service", _Service())

    tools.approve_merge("p", "S1", wait=True)
    tools.approve_merge("p", "S1")

    assert calls == [("p", "S1", True), ("p", "S1", False)]


def test_mcp_tool_description_says_it_approves_and_returns():
    from pipeline import server_tools_lifecycle as tools

    doc = tools.approve_merge.__doc__ or ""

    assert "and return" in doc
    assert "wait" in doc
    assert "merge_approval_voided" in doc
