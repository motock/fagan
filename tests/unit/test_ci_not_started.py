"""A check whose job never started is ``not_started``: held for a person, never reworked."""

from __future__ import annotations

import copy
import json
import subprocess

import pytest

import pipeline.server  # noqa: F401
from pipeline import advance_merge_gate_failure as gate_failure
from pipeline import ci as ci_mod
from pipeline import ci_red_after_approval as cra
from pipeline import pr as pr_owner
from pipeline.advance_merge_ci_gate import _poll_ci
from pipeline.forge import CI_STATES, NOT_STARTED, CISnapshot
from pipeline.forge_github import GitHubForge
from pipeline.triage_park_classes import (
    ALLOWED_ACTIONS,
    check_ruling_allowed,
    classify_park,
)
from tests.unit._pipeline_mcp_server_test_helpers import (  # noqa: F401
    _write_manifest,
    fake_clock,
    plan_dir,
    run_scheduler_merge_pass,
)

HOLD = "high risk held for human review"
BILLING = "The job was not started because recent account payments have failed."
NOT_STARTED_RESULT = {"state": "not_started", "error": BILLING}
PASS = {"state": "pass", "error": ""}
FAIL = {"state": "fail", "error": "Lint: fail"}
PENDING = {"state": "pending", "error": ""}


class _Result:
    def __init__(self, stdout="", returncode=0):
        self.stdout, self.returncode, self.stderr = stdout, returncode, ""


class FakeGh:
    """Answers the ``gh`` calls the adapter makes; records every ``gh api`` call."""

    def __init__(self, checks, jobs, annotation=BILLING, listing_ok=True):
        self.checks = checks  # {name: bucket}
        self.jobs = jobs  # {id: job dict | None (call fails)}
        self.annotation = annotation
        self.listing_ok = listing_ok
        self.api_calls = []

    def __call__(self, argv, **kwargs):
        if argv[:3] == ["gh", "pr", "checks"]:
            return _Result(json.dumps([{"name": n, "bucket": b} for n, b in self.checks.items()]))
        path = argv[2]
        self.api_calls.append(path)
        if path.endswith("/check-runs?per_page=100"):
            if not self.listing_ok:
                return _Result(returncode=1)
            names = list(self.checks)
            return _Result(json.dumps([{"id": 100 + i, "name": n} for i, n in enumerate(names)]))
        if "/annotations" in path:
            return _Result(json.dumps([{"message": self.annotation}]))
        job = self.jobs.get(int(path.rsplit("/", 1)[1]))
        return _Result(json.dumps(job)) if job is not None else _Result(returncode=1)


NEVER_RAN = {"runner_name": "", "steps": []}


def _snapshot(monkeypatch, gh):
    monkeypatch.setattr(subprocess, "run", gh)
    monkeypatch.setattr(ci_mod, "_scoped_repo_cwd", lambda: "/repo")
    return GitHubForge().checks_snapshot("agent/x", "")


def _all_fail(n):
    return {f"check-{i}": "fail" for i in range(n)}


def test_all_failing_checks_never_started_is_not_started_with_annotation(monkeypatch):
    gh = FakeGh(_all_fail(2), {100: NEVER_RAN, 101: NEVER_RAN})
    snap = _snapshot(monkeypatch, gh)
    assert ci_mod._aggregate_ci_states(snap) == NOT_STARTED
    assert snap.not_started_reason == BILLING


def test_one_real_failure_among_them_stays_fail(monkeypatch):
    ran = {"runner_name": "GitHub Actions 1", "steps": [{"name": "x"}]}
    snap = _snapshot(monkeypatch, FakeGh(_all_fail(2), {100: NEVER_RAN, 101: ran}))
    assert ci_mod._aggregate_ci_states(snap) == "fail"


def test_extra_call_failing_stays_fail(monkeypatch):
    snap = _snapshot(monkeypatch, FakeGh(_all_fail(1), {100: None}))
    assert ci_mod._aggregate_ci_states(snap) == "fail"


def test_listing_failing_stays_fail(monkeypatch):
    snap = _snapshot(monkeypatch, FakeGh(_all_fail(1), {100: NEVER_RAN}, listing_ok=False))
    assert ci_mod._aggregate_ci_states(snap) == "fail"


def test_zero_steps_but_runner_name_stays_fail(monkeypatch):
    job = {"runner_name": "runner-1", "steps": []}
    snap = _snapshot(monkeypatch, FakeGh(_all_fail(1), {100: job}))
    assert ci_mod._aggregate_ci_states(snap) == "fail"


def test_missing_job_fields_stay_fail(monkeypatch):
    snap = _snapshot(monkeypatch, FakeGh(_all_fail(1), {100: {}}))
    assert ci_mod._aggregate_ci_states(snap) == "fail"


def _job_reads(gh):
    return [p for p in gh.api_calls if "/actions/jobs/" in p]


def test_incident_six_failing_checks_all_never_started_is_not_started(monkeypatch):
    gh = FakeGh(_all_fail(6), dict.fromkeys(range(100, 106), NEVER_RAN))
    snap = _snapshot(monkeypatch, gh)
    assert len(_job_reads(gh)) == 6
    assert ci_mod._aggregate_ci_states(snap) == NOT_STARTED
    assert snap.not_started_reason == BILLING


def test_twenty_one_failing_checks_reads_twenty_jobs_and_stays_fail(monkeypatch):
    gh = FakeGh(_all_fail(21), dict.fromkeys(range(100, 121), NEVER_RAN))
    snap = _snapshot(monkeypatch, gh)
    assert len(_job_reads(gh)) == 20
    assert ci_mod._aggregate_ci_states(snap) == "fail"


def test_first_check_really_ran_reads_one_job_and_stays_fail(monkeypatch):
    ran = {"runner_name": "GitHub Actions 1", "steps": [{"name": "x"}]}
    jobs = dict.fromkeys(range(100, 105), NEVER_RAN)
    jobs[100] = ran
    gh = FakeGh(_all_fail(5), jobs)
    snap = _snapshot(monkeypatch, gh)
    assert len(_job_reads(gh)) == 1
    assert ci_mod._aggregate_ci_states(snap) == "fail"


def test_passing_snapshot_makes_no_extra_call(monkeypatch):
    gh = FakeGh({"a": "pass"}, {})
    _snapshot(monkeypatch, gh)
    assert gh.api_calls == []


def test_reason_is_redacted_and_cut_at_200(monkeypatch):
    message = "token=ghp_abcdefghijklmnopqrstuvwxyz0123456789 " + "x" * 400
    snap = _snapshot(monkeypatch, FakeGh(_all_fail(1), {100: NEVER_RAN}, annotation=message))
    assert len(snap.not_started_reason) <= 200
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in snap.not_started_reason


def test_status_once_carries_reason_and_default(monkeypatch):
    class Forge:
        def __init__(self, reason):
            self.reason = reason

        def checks_snapshot(self, branch, sha):
            snap = CISnapshot({"a": NOT_STARTED})
            snap.not_started_reason = self.reason
            return snap

    class Settings:
        @staticmethod
        def value(_key):
            return True

    monkeypatch.setattr(ci_mod, "_scoped_repo_cwd", lambda: "/repo")
    for reason, expected in ((BILLING, BILLING), ("", "job did not start")):
        monkeypatch.setattr(ci_mod, "get_forge", lambda _r, reason=reason: Forge(reason))
        result = ci_mod._ci_status_once("b", sha="", settings=Settings())
        assert result == {"state": "not_started", "error": expected}


def test_state_is_registered_and_never_a_pass():
    assert NOT_STARTED in CI_STATES
    assert ci_mod._aggregate_ci_states({"a": NOT_STARTED, "b": "pass"}) == NOT_STARTED
    assert ci_mod._aggregate_ci_states({"a": NOT_STARTED, "b": "fail"}) == "fail"


# --- merge gate and the watch -------------------------------------------------


def _story(**extra):
    story = {
        "status": "pr_open",
        "review_verdict": "APPROVE",
        "pr_url": "https://example.test/pr/1",
        "correlation_id": "c1",
    }
    story.update(extra)
    return story


@pytest.fixture
def notes(monkeypatch):
    sent = []
    from pipeline import advance

    for name in ("_notify_user",):
        monkeypatch.setattr(advance, name, lambda plan, msg, **kw: sent.append((msg, kw)))
    monkeypatch.setattr(cra, "_notify_user", lambda plan, msg, **kw: sent.append((msg, kw)))
    return sent


def _gate(monkeypatch, result):
    from pipeline import advance

    monkeypatch.setattr(advance, "_merge_gate_ci_status", lambda *a, **k: dict(result))
    story = _story()
    return story, _poll_ci("P", "S1", story, "agent/s1", "abc", None)


def test_gate_does_not_merge_and_is_not_a_definitive_failure(monkeypatch):
    _, (gate_error, definitive, wait) = _gate(monkeypatch, NOT_STARTED_RESULT)
    assert gate_error == f"CI did not start: {BILLING}"
    assert definitive is False and wait is False


class _Settings:
    @staticmethod
    def value(_key):
        return True


def test_gate_failure_parks_once_without_rework_or_ci_failed_reason(monkeypatch, notes):
    story, (gate_error, definitive, _wait) = _gate(monkeypatch, NOT_STARTED_RESULT)
    summary = {"parked": [], "notify": [], "failed": []}
    gate_failure.handle_gate_failure("P", "S1", story, gate_error, definitive, _Settings(), summary)
    assert story["status"] == "parked"
    assert story["parked_reason"] == f"CI did not start: {BILLING}"
    assert "CI failed after approval" not in story["parked_reason"]
    assert not story.get("ci_rework") and not story.get("merge_attempts")
    assert len(notes) == 1 and summary["parked"] == ["S1"]


def test_merge_approve_refuses_not_started(plan_dir, monkeypatch, fake_clock):  # noqa: F811
    from pipeline import server as p

    monkeypatch.setattr(ci_mod, "_ci_status_once", lambda *a, **k: dict(NOT_STARTED_RESULT))
    merged = []
    monkeypatch.setattr(pr_owner, "_merge_pr", lambda wt, key, **kw: merged.append(key) or "merged")
    _write_manifest(
        plan_dir,
        "ns-go",
        {"S1": _story(status="pr_open", review_verdict_sha="stub-head", worktree="/nonexistent-ns-worktree")},
    )
    fake_clock["on_sleep"] = lambda: run_scheduler_merge_pass("ns-go")

    result = p.approve_merge("ns-go", "S1", wait=True)

    assert result == {
        "ok": False,
        "error": f"CI did not start: {BILLING}",
        "reason": "ci_not_started",
        "story_key": "S1",
    }
    assert merged == []


class Watch:
    def __init__(self, monkeypatch, result):
        self.result = result
        monkeypatch.setattr(
            ci_mod, "_ci_status_once", lambda *a, **k: copy.deepcopy(self.result)
        )

    def tick(self, story):
        return cra.watch_ci_after_approval("P", "S1", story)


def _held():
    return _story(
        status="parked",
        parked_reason=HOLD,
        merge_park_evidence={"pr_checks": PENDING},
    )


def test_watch_parks_once_and_second_poll_is_silent(monkeypatch, notes):
    watch = Watch(monkeypatch, NOT_STARTED_RESULT)
    story = _held()
    assert watch.tick(story) is True
    assert story["parked_reason"] == f"CI did not start: {BILLING}"
    assert story["merge_hold_reason"] == HOLD
    assert "CI failed after approval" not in story["parked_reason"]
    snapshot = copy.deepcopy(story)
    assert watch.tick(story) is False
    assert story == snapshot and len(notes) == 1
    assert notes[0][1]["event"] == "story_ci_not_started"


def test_later_pass_restores_the_hold(monkeypatch, notes):
    watch = Watch(monkeypatch, NOT_STARTED_RESULT)
    story = _held()
    watch.tick(story)
    watch.result = PASS
    watch.tick(story)
    assert story["parked_reason"] == HOLD and "merge_hold_reason" not in story
    assert notes[-1][1]["event"] == "story_ci_green_after_approval"


def test_later_real_failure_reparks_as_ci_failed_and_keeps_hold(monkeypatch, notes):
    watch = Watch(monkeypatch, NOT_STARTED_RESULT)
    story = _held()
    watch.tick(story)
    watch.result = FAIL
    watch.tick(story)
    assert story["parked_reason"].startswith("CI failed after approval")
    assert story["merge_hold_reason"] == HOLD


def test_pending_after_not_started_changes_nothing(monkeypatch, notes):
    watch = Watch(monkeypatch, NOT_STARTED_RESULT)
    story = _held()
    watch.tick(story)
    watch.result = PENDING
    before = copy.deepcopy(story)
    watch.tick(story)
    assert story == before


# --- park class -----------------------------------------------------------------


def test_park_class_allows_only_park_for_human():
    assert ALLOWED_ACTIONS["ci_not_started"] == frozenset({"park_for_human"})
    park = classify_park({"parked_reason": f"CI did not start: {BILLING}", "ci_rework": True}, {})
    assert park.name == "ci_not_started"
    assert check_ruling_allowed(park, "park_for_human")
    for action in ("rebrief", "escalate_model", "retry_transient", "mark_done"):
        assert not check_ruling_allowed(park, action)
