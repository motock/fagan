"""The scheduler lands an approved story; a foreign head still stops it.

Driven through the REAL ``pipeline.advance_merge._adjudicate_merges`` loop
against the manifest on disk. Only the external boundaries are faked: git
(the remote tip and the rebase/push), gh (CI status, the merge itself, host
mergeability), and time. The merge decision, the review binding and the land
step all run for real.

The contract these tests pin down:

* an approved high-risk story in full autonomy lands with no overlord
  adjudication, its approval is cleared and the approver is audited;
* the pipeline's own rebase carries the approval to the pushed head, so the
  story still lands after the gate pushed;
* a head someone else pushed after the approval is refused by the review
  binding before anything lands, and the approval does not carry over;
* a refused merge voids the approval (merge_refused) rather than keeping it for
  a retry: a later tick must not land the story on an approval that a gate
  failure has already called into question.
"""

# ruff: noqa: F811
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

import pipeline.advance as adv
from pipeline import advance_merge, advance_merge_land, review_merge_binding
from pipeline import config as _owner_config
from pipeline import merge as merge_mod
from pipeline import merge_approval as approval_mod
from tests.unit._pipeline_mcp_server_test_helpers import (  # noqa: F401
    _write_manifest,
    plan_dir,
)

PLAN = "approval-plan"
KEY = "APP-2"
AT = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)


def _story(**over):
    story = {
        "summary": "approved high-risk story",
        "status": "pr_open",
        "worktree": "",
        "pr_url": "",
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


@pytest.fixture
def run(plan_dir, monkeypatch):
    """Wire the loop's boundaries; return the lists the tests assert on."""
    seen = {"merged": [], "overlord": [], "audits": []}
    # The remote tip is what the review binding probes; a rebase and push by
    # the pipeline moves it to the pushed sha, as a real force-push would.
    remote = {"tip": "head-1", "pushed": "head-1"}

    def _rebase_and_push(*a, **k):
        remote["tip"] = remote["pushed"]
        return "", remote["pushed"]

    monkeypatch.setattr(_owner_config, "PIPELINE_AUTONOMY", "full", raising=False)
    monkeypatch.setattr(_owner_config, "PIPELINE_RISK_THRESHOLD", "low", raising=False)
    monkeypatch.setattr(
        advance_merge, "_readjudicate_parked_merge_hold", lambda *a, **k: None
    )
    monkeypatch.setattr(
        advance_merge, "_merge_reverify_gate", lambda *a, **k: ("", False)
    )
    monkeypatch.setattr(adv, "_rebase_and_push_for_merge", _rebase_and_push)
    monkeypatch.setattr(
        adv, "_merge_gate_ci_status", lambda *a, **k: {"state": "success", "error": ""}
    )
    monkeypatch.setattr(
        review_merge_binding, "branch_head_sha", lambda *a, **k: remote["tip"]
    )
    monkeypatch.setattr(
        merge_mod,
        "_adjudicate_high_risk_merge",
        lambda *a, **k: seen["overlord"].append(a) or {"action": "park", "reason": "x"},
    )

    def _merge_pr(worktree, story_key):
        seen["merged"].append(story_key)

    monkeypatch.setattr(adv, "_merge_pr", _merge_pr)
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
        lambda plan, **kw: seen["audits"].append((plan, kw)),
    )
    seen["remote"] = remote
    return seen


def test_approved_high_risk_story_lands_without_overlord_adjudication(plan_dir, run):
    _write_manifest(plan_dir, PLAN, {KEY: _approved_story()})

    advance_merge._adjudicate_merges(PLAN, _summary())

    assert run["merged"] == [KEY]
    assert run["overlord"] == []
    assert _load(plan_dir)["status"] == "done"


def test_landing_clears_the_approval_and_audits_the_approver(plan_dir, run):
    _write_manifest(plan_dir, PLAN, {KEY: _approved_story()})

    advance_merge._adjudicate_merges(PLAN, _summary())

    assert "merge_approval" not in _load(plan_dir)
    (plan, record), = run["audits"]
    assert plan == PLAN
    assert record["action"] == "story.merge"
    assert record["detail"]["approved_by"] == "alice"


def test_pipeline_rebase_carries_the_approval_to_the_pushed_head(plan_dir, run):
    run["remote"]["pushed"] = "head-2"
    _write_manifest(plan_dir, PLAN, {KEY: _approved_story()})

    advance_merge._adjudicate_merges(PLAN, _summary())

    assert run["merged"] == [KEY]


def test_a_head_pushed_after_the_approval_does_not_land(plan_dir, run):
    run["remote"]["tip"] = "foreign-head"
    _write_manifest(plan_dir, PLAN, {KEY: _approved_story()})

    advance_merge._adjudicate_merges(PLAN, _summary())

    assert run["merged"] == []
    assert _load(plan_dir)["status"] != "done"


def test_a_paused_plan_does_not_land_an_approved_story(plan_dir, run):
    manifest = {"epics": {}, "stories": {KEY: _approved_story()}, "paused": True}
    (plan_dir / f"{PLAN}.manifest.json").write_text(json.dumps(manifest))

    result = adv._advance_pipeline_locked_impl(PLAN)

    assert result == {"ok": True, "skipped": "plan_paused"}
    assert run["merged"] == []
    assert _load(plan_dir)["status"] == "pr_open"


def test_a_refused_merge_voids_the_approval(plan_dir, run, monkeypatch):
    def _refuse(worktree, story_key):
        raise RuntimeError("gh refused")

    monkeypatch.setattr(adv, "_merge_pr", _refuse)
    _write_manifest(plan_dir, PLAN, {KEY: _approved_story()})

    advance_merge._adjudicate_merges(PLAN, _summary())

    story = _load(plan_dir)
    assert "merge_approval" not in story
    assert story["merge_approval_voided"]["reason"] == "merge_refused"


def test_land_story_records_the_approver_only_for_a_valid_approval(plan_dir, run):
    story = _approved_story()
    manifest = {"stories": {KEY: story}}

    advance_merge_land.land_story(
        PLAN, KEY, story, manifest, "", _settings(), _summary()
    )

    assert run["audits"][0][1]["detail"]["approved_by"] == "alice"
    assert "merge_approval" not in story


def _settings():
    from pipeline.ci import settings_for_plan

    return settings_for_plan(PLAN)
