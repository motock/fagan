"""Tests for ``pipeline.story_guidance.settle_held_guidance`` (ftc-08).

A team approver approves or dismisses PR-comment guidance that draft mode held
on a story (ADR 0017 decision 17). The verb is authorised as ``plan:approve``,
never echoes the guidance text, and records one audit event per decision.
"""

import json

import pytest

from app.identity import Principal
from pipeline import actor, authorization, plan_approval
from pipeline.plan_approval import canonical_digest
from pipeline.store import FileStore
from pipeline.story_guidance import (
    CAP_PARK_REASON,
    COMMENT_REOPEN_CAP,
    HOLD_PARK_REASON,
    QUEUED_CAP,
    settle_held_guidance,
)

PLAN = "p"
STORY = "S1"
PR_ID = "github.com:owner/repo:1001"
TEXT = "please rename foo to bar"
LABEL = "alice"
APPROVER = Principal(subject="bob", roles=frozenset({"approver"}), auth_method="oidc")
NO_ROLE = Principal(subject="carol", roles=frozenset(), auth_method="oidc")
RISK_REASON = "high risk held for human review"


def _held_entry(guidance_id=PR_ID, text=TEXT):
    return {
        "guidance_id": guidance_id,
        "text": text,
        "author_label": LABEL,
        "source": "pr_comment",
        "held_at": "2026-12-16T00:00:00+00:00",
    }


def _manifest(status="parked", parked_reason=HOLD_PARK_REASON, held=None, **story_fields):
    story = {
        "summary": "do the thing",
        "agent_instructions": "instructions",
        "dependencies": [],
        "persona": "engineer",
        "model": None,
        "acceptance": ["it works"],
        "risk": "low",
        "backend": "claude",
        "files": ["a.py"],
        "blocked_by": [],
        "status": status,
        "guidance_ids": [PR_ID],
        "held_guidance": [_held_entry()] if held is None else held,
        **story_fields,
    }
    if parked_reason is not None:
        story["parked_reason"] = parked_reason
    return {
        "repo_root": "/tmp/repo",
        "role_config": {},
        "context": "ctx",
        "stories": {STORY: story},
    }


class _ApproverOnly:
    """The policy boundary: allows ``plan:approve`` to a principal holding ``approver``."""

    def allow(self, principal, action, resource=None):
        return "approver" in principal.roles


@pytest.fixture
def plan(plan_dir, monkeypatch):
    """An approved plan with one parked story holding one guidance entry."""
    monkeypatch.delenv(authorization.ENFORCE_ENV, raising=False)
    monkeypatch.setattr(authorization, "default_authorizer", lambda: _ApproverOnly())
    manifest = _manifest()
    manifest["approval"] = {
        "status": "approved",
        "digest": canonical_digest(manifest),
        "digest_version": plan_approval.APPROVAL_DIGEST_VERSION,
    }
    _write(plan_dir, manifest)
    return plan_dir


def _manifest_path(plan_dir):
    return plan_dir / f"{PLAN}.manifest.json"


def _read(plan_dir):
    return json.loads(_manifest_path(plan_dir).read_text())


def _write(plan_dir, manifest):
    _manifest_path(plan_dir).write_text(json.dumps(manifest))


def _manifest_bytes(plan_dir):
    return _manifest_path(plan_dir).read_bytes()


def _story(plan_dir):
    return _read(plan_dir)["stories"][STORY]


def _set_story(plan_dir, **fields):
    manifest = _read(plan_dir)
    manifest["stories"][STORY].update(fields)
    _write(plan_dir, manifest)


def _audit_records(plan_dir):
    path = plan_dir / f"{PLAN}.audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def _settle(principal=APPROVER, action="approve", guidance_id=PR_ID, story_key=STORY):
    with actor.bind_principal(principal):
        return settle_held_guidance(
            PLAN, story_key, guidance_id, action, store=FileStore()
        )


# --------------------------------------------------------------------------- #
# Approve
# --------------------------------------------------------------------------- #
def test_should_apply_approved_guidance_to_a_parked_pr_open_story(plan):
    _set_story(plan, status="pr_open")

    result = _settle()

    assert result == {"ok": True, "outcome": "applied"}
    story = _story(plan)
    assert story["status"] == "changes_requested"
    assert "parked_reason" not in story
    assert story["held_guidance"] == []
    assert TEXT in story["review_feedback"]


def test_should_queue_approved_guidance_for_a_running_story(plan):
    _set_story(plan, status="in_progress", parked_reason=None)

    result = _settle()

    assert result == {"ok": True, "outcome": "queued"}
    story = _story(plan)
    assert story["held_guidance"] == []
    assert [entry["guidance_id"] for entry in story["queued_guidance"]] == [PR_ID]


def test_should_keep_the_guidance_id_recorded_so_a_repeat_comment_is_refused(plan):
    _settle()

    assert PR_ID in _story(plan)["guidance_ids"]


def test_should_record_the_approval_audit_with_actor_and_outcome(plan):
    _settle()

    approved = [r for r in _audit_records(plan) if r["action"] == "story.guidance_approved"]
    assert len(approved) == 1
    assert approved[0]["detail"]["outcome"] == "applied"
    assert approved[0]["detail"]["guidance_id"] == PR_ID
    assert approved[0]["detail"]["actor"] == APPROVER.subject


# --------------------------------------------------------------------------- #
# Dismiss
# --------------------------------------------------------------------------- #
def test_should_remove_the_held_entry_on_dismiss(plan):
    result = _settle(action="dismiss")

    assert result == {"ok": True, "outcome": "dismissed"}
    assert _story(plan)["held_guidance"] == []


def test_should_restore_pr_open_when_only_held_guidance_parked_the_story(plan):
    _set_story(plan, status="parked", parked_reason=HOLD_PARK_REASON, pr_url="https://x/1")

    _settle(action="dismiss")

    story = _story(plan)
    assert story["status"] == "pr_open"
    assert "parked_reason" not in story


def test_should_leave_the_story_parked_when_no_pr_url_is_set(plan):
    _settle(action="dismiss")

    story = _story(plan)
    assert story["status"] == "parked"
    assert story["parked_reason"] == HOLD_PARK_REASON


def test_should_keep_a_story_parked_for_another_reason_parked_after_dismiss(plan):
    _set_story(plan, status="parked", parked_reason=RISK_REASON, pr_url="https://x/1")

    _settle(action="dismiss")

    story = _story(plan)
    assert story["status"] == "parked"
    assert story["parked_reason"] == RISK_REASON


def test_should_keep_the_guidance_id_after_dismiss_so_it_is_not_held_again(plan):
    _settle(action="dismiss")

    assert PR_ID in _story(plan)["guidance_ids"]


def test_should_record_the_dismiss_audit_with_actor_and_identifiers_only(plan):
    _settle(action="dismiss")

    dismissed = [r for r in _audit_records(plan) if r["action"] == "story.guidance_dismissed"]
    assert len(dismissed) == 1
    assert dismissed[0]["detail"]["guidance_id"] == PR_ID
    assert dismissed[0]["detail"]["actor"] == APPROVER.subject
    assert dismissed[0]["target"] == {"plan": PLAN, "story": STORY}


# --------------------------------------------------------------------------- #
# Refusals
# --------------------------------------------------------------------------- #
def test_should_refuse_an_unknown_guidance_id_as_not_found(plan):
    before = _manifest_bytes(plan)

    result = _settle(guidance_id="github.com:owner/repo:9999")

    assert result == {"ok": False, "reason": "not_found"}
    assert _manifest_bytes(plan) == before


@pytest.mark.parametrize("action", ["apply", "", "APPROVE", None])
def test_should_refuse_an_unknown_action_as_bad_argument(plan, action):
    before = _manifest_bytes(plan)

    result = _settle(action=action)

    assert result == {"ok": False, "reason": "bad_argument"}
    assert _manifest_bytes(plan) == before


@pytest.mark.parametrize("guidance_id", ["", "has space", "x" * 201, None])
def test_should_refuse_a_malformed_guidance_id_as_bad_argument(plan, guidance_id):
    before = _manifest_bytes(plan)

    result = _settle(guidance_id=guidance_id)

    assert result == {"ok": False, "reason": "bad_argument"}
    assert _manifest_bytes(plan) == before


def test_should_refuse_a_done_story_as_closed_and_drop_its_held_entry(plan):
    _set_story(plan, status="done")

    result = _settle()

    assert result == {"ok": False, "reason": "story_closed"}
    assert _story(plan)["held_guidance"] == []


def test_should_refuse_a_failed_story_as_closed(plan):
    _set_story(plan, status="failed")

    assert _settle(action="dismiss") == {"ok": False, "reason": "story_closed"}


def test_should_refuse_a_caller_without_plan_approve_and_change_nothing(plan):
    before = _manifest_bytes(plan)

    result = _settle(principal=NO_ROLE)

    assert result == {"ok": False, "reason": "not_authorized"}
    assert _manifest_bytes(plan) == before


def test_should_refuse_a_missing_story_as_no_such_story(plan):
    result = _settle(story_key="NOPE")

    assert result == {"ok": False, "reason": "no_such_story"}


def test_should_refuse_a_missing_plan_as_no_such_plan(plan):
    with actor.bind_principal(APPROVER):
        result = settle_held_guidance("missing", STORY, PR_ID, "approve", store=FileStore())

    assert result == {"ok": False, "reason": "no_such_plan"}


def test_should_refuse_an_invalid_plan_name_before_any_audit_write(plan):
    with actor.bind_principal(APPROVER):
        result = settle_held_guidance("../evil", STORY, PR_ID, "approve", store=FileStore())

    assert result == {"ok": False, "reason": "bad_argument"}
    assert _audit_records(plan) == []


# --------------------------------------------------------------------------- #
# No guidance text in results or audit records
# --------------------------------------------------------------------------- #
def test_should_never_echo_the_guidance_text_in_the_result(plan):
    result = _settle()

    assert TEXT not in json.dumps(result)


def test_should_never_write_the_guidance_text_to_the_audit_log(plan):
    _settle(action="dismiss")
    _set_story(plan, status="pr_open", held_guidance=[_held_entry(guidance_id="g2")])
    _settle(guidance_id="g2")

    audit_text = (plan / f"{PLAN}.audit.jsonl").read_text()
    assert TEXT not in audit_text


# --------------------------------------------------------------------------- #
# Queue cap and comment cap on approve
# --------------------------------------------------------------------------- #
def _full_queue():
    return [
        {
            "guidance_id": f"github.com:owner/repo:{2000 + index}",
            "text": "queued text",
            "author_label": LABEL,
            "source": "pr_comment",
            "queued_at": "2026-12-16T00:00:00+00:00",
        }
        for index in range(QUEUED_CAP)
    ]


def test_should_refuse_approve_on_a_running_story_when_the_queue_is_full(plan):
    _set_story(plan, status="in_progress", parked_reason=None, queued_guidance=_full_queue())
    before = _manifest_bytes(plan)

    result = _settle()

    assert result == {"ok": False, "reason": "queue_full"}
    assert _manifest_bytes(plan) == before


def test_should_leave_the_held_entry_held_when_the_queue_is_full(plan):
    _set_story(plan, status="in_progress", parked_reason=None, queued_guidance=_full_queue())

    _settle()

    assert [entry["guidance_id"] for entry in _story(plan)["held_guidance"]] == [PR_ID]


def test_should_answer_capped_and_drop_the_held_entry_when_the_comment_cap_is_reached(plan):
    _set_story(plan, comment_reopens=COMMENT_REOPEN_CAP)

    result = _settle()

    assert result == {"ok": True, "outcome": "capped"}
    story = _story(plan)
    assert story["status"] == "parked"
    assert story["parked_reason"] == CAP_PARK_REASON
    assert story["held_guidance"] == []
