"""A person's merge approval is recorded as a ``story_merge_approved`` record.

The record is a metrics record, not a message: it is written once, when a
held story's approval is first stamped, and it never names the approver.
"""
# ruff: noqa: I001
import pytest

from pipeline import server as p

import pipeline.plan_completion as ppc
from tests.unit._pipeline_mcp_server_test_helpers import (  # noqa: F401
    _hermetic_ollama_seams,
    _isolate_usage_state,
    _story,
    _write_manifest,
    fake_clock,
    plan_dir,
)
from tests.unit.test_plan_completion_wiring import _stub_approve_merge_boundaries
from pipeline import persistence as _persistence_owner

_WORKTREE = "/nonexistent-ioc01-worktree"
_APPROVER = "subject-7f3a-approver"
_EVENT = "story_merge_approved"


def _held(**over):
    fields = {
        "status": "parked",
        "review_verdict": "APPROVE",
        "review_verdict_sha": "stub-head",
        "worktree": _WORKTREE,
        **over,
    }
    return _story(**fields)


@pytest.fixture
def notices(monkeypatch):
    calls = []

    def _capture(plan_name, message, **kwargs):
        calls.append({"plan_name": plan_name, "message": message, **kwargs})

    monkeypatch.setattr(_persistence_owner, "_notify_user", _capture)
    monkeypatch.setattr(ppc, "notify_if_plan_completed", lambda *a, **k: False)
    return calls


@pytest.fixture
def approver(monkeypatch):
    monkeypatch.setattr("pipeline.merge.actor_id", lambda: _APPROVER)


def _approved(notices):
    return [n for n in notices if n.get("event") == _EVENT]


def test_should_record_story_merge_approved_once_when_a_person_approves(
    plan_dir, monkeypatch, notices, approver  # noqa: F811
):
    _stub_approve_merge_boundaries(monkeypatch)
    _write_manifest(plan_dir, "ioc01-once", {"S1": _held()})

    result = p.approve_merge("ioc01-once", "S1")

    assert result.get("ok") is True, result
    recorded = _approved(notices)
    assert len(recorded) == 1
    assert recorded[0]["plan_name"] == "ioc01-once"
    assert recorded[0]["story_key"] == "S1"


def test_should_not_name_the_approver_in_the_approval_record(
    plan_dir, monkeypatch, notices, approver  # noqa: F811
):
    _stub_approve_merge_boundaries(monkeypatch)
    _write_manifest(plan_dir, "ioc01-identity", {"S1": _held()})

    p.approve_merge("ioc01-identity", "S1")

    recorded = _approved(notices)
    assert len(recorded) == 1
    assert _APPROVER not in repr(recorded[0])
    assert _APPROVER not in recorded[0]["message"]


def test_should_carry_the_correlation_id_when_the_story_has_one(
    plan_dir, monkeypatch, notices, approver  # noqa: F811
):
    _stub_approve_merge_boundaries(monkeypatch)
    _write_manifest(
        plan_dir, "ioc01-corr", {"S1": _held(correlation_id="corr-ioc01")}
    )

    p.approve_merge("ioc01-corr", "S1")

    recorded = _approved(notices)
    assert len(recorded) == 1
    assert recorded[0]["correlation_id"] == "corr-ioc01"


def test_should_write_no_second_record_when_the_approval_is_repeated(
    plan_dir, monkeypatch, notices, approver  # noqa: F811
):
    _stub_approve_merge_boundaries(monkeypatch)
    _write_manifest(plan_dir, "ioc01-repeat", {"S1": _held()})

    first = p.approve_merge("ioc01-repeat", "S1")
    second = p.approve_merge("ioc01-repeat", "S1")

    assert first.get("ok") is True, first
    assert second.get("ok") is True, second
    assert len(_approved(notices)) == 1


def test_should_write_no_record_when_the_approval_is_refused(
    plan_dir, monkeypatch, notices, approver  # noqa: F811
):
    _stub_approve_merge_boundaries(monkeypatch)
    # An empty held head makes the approval refused (ValueError in stamp).
    _write_manifest(
        plan_dir, "ioc01-refused", {"S1": _held(review_verdict_sha="")}
    )

    result = p.approve_merge("ioc01-refused", "S1")

    assert result.get("ok") is False
    assert _approved(notices) == []
