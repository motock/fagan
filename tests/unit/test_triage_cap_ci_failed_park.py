"""TDD tests: a capped CI-failed park must not be re-parked every tick.

A held merge whose CI turns red is flipped to ``CI failed after approval: ...``
by ``pipeline.ci_red_after_approval.apply_ci_state``, and a CI-failed park is a
triage candidate. Once its triage attempts reach the cap, ``run_triage_sweep``
used to re-park it on every tick: the cap text overwrote the CI reason, a
``story_parked`` notification fired, and the next CI poll flipped the park back
and notified ``story_ci_failed_after_approval`` again. The silent-skip rule for
capped, already-parked stories only matched the cap digit in ``parked_reason``,
so a CI-failed reason never matched it.

The fix (``pipeline/triage.py`` only) skips capped stories that are parked with
a CI-failed or CI-not-started reason, the same way the digit rule already does.

These tests drive the real ``run_triage_sweep`` and ``watch_ci_after_approval``
with the same hermetic seams the existing triage suites use: the notification
seams, the manifest write, ``classify_repo_health`` and the ruling boundary.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pipeline import ci_red_after_approval as cra
from pipeline import merge_readjudication
from pipeline import triage as triage_mod

HOLD_REASON = "high risk held for human review"
CI_FAILED_REASON = "CI failed after approval: Test (Python 3.13, ubuntu-latest): fail"
CI_NOT_STARTED_REASON = "CI did not start: job did not start"
STALE_HOLD_AT = "2020-01-01T00:00:00+00:00"
PR_URL = "https://example.test/pr/7"


@pytest.fixture
def plan_name():
    return "capci"


@pytest.fixture
def manifest_path(plan_dir, plan_name):
    return plan_dir / f"{plan_name}.manifest.json"


def _write_manifest(manifest_path: Path, manifest: dict) -> bytes:
    manifest_path.write_text(json.dumps(manifest, indent=2))
    return manifest_path.read_bytes()


def _read_story(manifest_path: Path, key: str = "S1") -> dict:
    return json.loads(manifest_path.read_text())["stories"][key]


@pytest.fixture
def enable_triage(monkeypatch):
    monkeypatch.setenv("PIPELINE_AUTO_TRIAGE", "1")


@pytest.fixture
def notify_calls(monkeypatch):
    """Capture every triage ``_notify_user`` call."""
    calls = []

    def fake_notify(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})

    monkeypatch.setattr(triage_mod, "_notify_user", fake_notify)
    return calls


@pytest.fixture
def ci_notes(monkeypatch):
    """Capture every notification the CI watcher sends."""
    notes = []

    def fake_notify(plan, message, **kwargs):
        notes.append({"message": message, **kwargs})

    monkeypatch.setattr(cra, "_notify_user", fake_notify)
    return notes


@pytest.fixture
def park_calls(monkeypatch):
    """Record ``_park`` invocations while still running the real ``_park``."""
    calls = []
    real = triage_mod._park

    def fake_park(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        return real(*args, **kwargs)

    monkeypatch.setattr(triage_mod, "_park", fake_park)
    return calls


@pytest.fixture
def patch_classify(monkeypatch):
    monkeypatch.setattr(
        triage_mod, "classify_repo_health", lambda story, checkout, *a, **k: []
    )


@pytest.fixture
def forbid_ruling(monkeypatch):
    def _fail(*a, **k):
        pytest.fail("the ruling path must not run for this story")

    monkeypatch.setattr(triage_mod, "rule_on_story", _fail)
    monkeypatch.setattr(triage_mod, "_apply_ruling_for_mode", _fail)


@pytest.fixture
def rule_calls(monkeypatch):
    calls = []

    def fake_rule(plan_name, story_key, story, evidence):
        calls.append({"story_key": story_key})
        return {
            "ruling": "",
            "tier": "",
            "risk": "",
            "rationale": "r",
            "notify_user": True,
            "action": "park_for_human",
        }

    monkeypatch.setattr(triage_mod, "rule_on_story", fake_rule)
    return calls


@pytest.fixture
def apply_calls(monkeypatch):
    calls = []

    def fake_apply(plan_name, story_key, story, ruling, manifest):
        calls.append({"story_key": story_key})
        return ruling.get("action", "park_for_human")

    monkeypatch.setattr(triage_mod, "_apply_ruling_for_mode", fake_apply)
    return calls


@pytest.fixture
def ci_reply(monkeypatch):
    """Stub the CI read; tests set ``ci_reply["value"]`` between polls."""
    reply = {"value": {"state": "fail", "error": "Test (Python 3.13, ubuntu-latest): fail"}}
    monkeypatch.setattr(
        merge_readjudication, "gather_current_ci", lambda plan, key, story: reply["value"]
    )
    return reply


def _ci_failed_capped_story(reason: str = CI_FAILED_REASON) -> dict:
    """A CI-failed park at the triage attempt cap, as ``apply_ci_state`` leaves it."""
    return {
        "status": "parked",
        "parked_reason": reason,
        "worktree": "",
        "triage_attempts": triage_mod.TRIAGE_MAX_ATTEMPTS,
        "triage_actions": ["park_for_human"],
        "review_verdict": "APPROVE",
        "pr_url": PR_URL,
        "merge_park_evidence": {"pr_checks": {"state": "fail"}},
    }


def _ci_not_started_capped_story() -> dict:
    """A CI-not-started park at the cap; stale, so triage can pick it up."""
    return {
        "status": "parked",
        "parked_reason": CI_NOT_STARTED_REASON,
        "worktree": "",
        "triage_attempts": triage_mod.TRIAGE_MAX_ATTEMPTS,
        "triage_actions": ["park_for_human"],
        "review_verdict": "APPROVE",
        "pr_url": PR_URL,
        "merge_park_evidence": {"pr_checks": {"state": "not_started"}},
        "merge_parked_at": STALE_HOLD_AT,
    }


def _held_approved_story() -> dict:
    """An approved merge-gate hold at the cap, before CI has failed."""
    return {
        "status": "parked",
        "parked_reason": HOLD_REASON,
        "worktree": "",
        "triage_attempts": triage_mod.TRIAGE_MAX_ATTEMPTS,
        "triage_actions": ["park_for_human"],
        "review_verdict": "APPROVE",
        "pr_url": PR_URL,
        "merge_park_evidence": {"pr_checks": {"state": "pass"}},
    }


def _watch(manifest_path: Path, plan_name: str) -> bool:
    """Run one CI poll for S1 against the manifest on disk, then save it back."""
    manifest = json.loads(manifest_path.read_text())
    changed = cra.watch_ci_after_approval(plan_name, "S1", manifest["stories"]["S1"])
    manifest_path.write_text(json.dumps(manifest, indent=2))
    return changed


def _count_ci_failed_notes(notes: list) -> int:
    return sum(1 for note in notes if note.get("event") == "story_ci_failed_after_approval")


# ---------------------------------------------------------------------------
# A capped CI-failed park: the sweep must leave it alone
# ---------------------------------------------------------------------------


class TestCappedCiFailedParkIsSilent:
    def test_parked_reason_is_unchanged_on_disk(
        self,
        plan_dir,
        plan_name,
        manifest_path,
        enable_triage,
        patch_classify,
        forbid_ruling,
        notify_calls,
        park_calls,
    ):
        _write_manifest(
            manifest_path,
            {"paused": False, "stories": {"S1": _ci_failed_capped_story()}},
        )

        triage_mod.run_triage_sweep(plan_name)

        assert _read_story(manifest_path)["parked_reason"] == CI_FAILED_REASON

    def test_no_park_call_is_made(
        self,
        plan_dir,
        plan_name,
        manifest_path,
        enable_triage,
        patch_classify,
        forbid_ruling,
        notify_calls,
        park_calls,
    ):
        _write_manifest(
            manifest_path,
            {"paused": False, "stories": {"S1": _ci_failed_capped_story()}},
        )

        triage_mod.run_triage_sweep(plan_name)

        assert park_calls == []

    def test_no_notification_is_sent(
        self,
        plan_dir,
        plan_name,
        manifest_path,
        enable_triage,
        patch_classify,
        forbid_ruling,
        notify_calls,
        park_calls,
    ):
        _write_manifest(
            manifest_path,
            {"paused": False, "stories": {"S1": _ci_failed_capped_story()}},
        )

        triage_mod.run_triage_sweep(plan_name)

        assert notify_calls == []

    def test_key_is_recorded_under_skipped_cap(
        self,
        plan_dir,
        plan_name,
        manifest_path,
        enable_triage,
        patch_classify,
        forbid_ruling,
        notify_calls,
        park_calls,
    ):
        _write_manifest(
            manifest_path,
            {"paused": False, "stories": {"S1": _ci_failed_capped_story()}},
        )

        result = triage_mod.run_triage_sweep(plan_name)

        assert result["skipped_cap"] == ["S1"]


# ---------------------------------------------------------------------------
# A capped CI-not-started park: the sweep must leave it alone
# ---------------------------------------------------------------------------


class TestCappedCiNotStartedParkIsSilent:
    def test_parked_reason_is_unchanged_on_disk(
        self,
        plan_dir,
        plan_name,
        manifest_path,
        enable_triage,
        patch_classify,
        forbid_ruling,
        notify_calls,
        park_calls,
    ):
        _write_manifest(
            manifest_path,
            {"paused": False, "stories": {"S1": _ci_not_started_capped_story()}},
        )

        triage_mod.run_triage_sweep(plan_name)

        assert _read_story(manifest_path)["parked_reason"] == CI_NOT_STARTED_REASON

    def test_no_notification_is_sent(
        self,
        plan_dir,
        plan_name,
        manifest_path,
        enable_triage,
        patch_classify,
        forbid_ruling,
        notify_calls,
        park_calls,
    ):
        _write_manifest(
            manifest_path,
            {"paused": False, "stories": {"S1": _ci_not_started_capped_story()}},
        )

        triage_mod.run_triage_sweep(plan_name)

        assert notify_calls == []


# ---------------------------------------------------------------------------
# Round trip: the CI watcher and the sweep must not fight over parked_reason
# ---------------------------------------------------------------------------


class TestRedCiRoundTripWithCappedSweep:
    def test_red_ci_notifies_once_across_a_capped_sweep(
        self,
        plan_dir,
        plan_name,
        manifest_path,
        enable_triage,
        patch_classify,
        forbid_ruling,
        notify_calls,
        park_calls,
        ci_notes,
        ci_reply,
    ):
        _write_manifest(
            manifest_path,
            {"paused": False, "stories": {"S1": _held_approved_story()}},
        )

        _watch(manifest_path, plan_name)
        triage_mod.run_triage_sweep(plan_name)
        _watch(manifest_path, plan_name)

        assert _count_ci_failed_notes(ci_notes) == 1

    def test_merge_hold_reason_survives_a_capped_sweep(
        self,
        plan_dir,
        plan_name,
        manifest_path,
        enable_triage,
        patch_classify,
        forbid_ruling,
        notify_calls,
        park_calls,
        ci_notes,
        ci_reply,
    ):
        _write_manifest(
            manifest_path,
            {"paused": False, "stories": {"S1": _held_approved_story()}},
        )

        _watch(manifest_path, plan_name)
        triage_mod.run_triage_sweep(plan_name)
        _watch(manifest_path, plan_name)

        assert _read_story(manifest_path)["merge_hold_reason"] == HOLD_REASON

    def test_green_ci_restores_the_hold_reason(
        self,
        plan_dir,
        plan_name,
        manifest_path,
        enable_triage,
        patch_classify,
        forbid_ruling,
        notify_calls,
        park_calls,
        ci_notes,
        ci_reply,
    ):
        _write_manifest(
            manifest_path,
            {"paused": False, "stories": {"S1": _held_approved_story()}},
        )
        _watch(manifest_path, plan_name)
        triage_mod.run_triage_sweep(plan_name)
        _watch(manifest_path, plan_name)

        ci_reply["value"] = {"state": "pass"}
        _watch(manifest_path, plan_name)

        assert _read_story(manifest_path)["parked_reason"] == HOLD_REASON


# ---------------------------------------------------------------------------
# Negative: behaviour that must not change
# ---------------------------------------------------------------------------


class TestNonCiCappedParkIsStillRepark:
    def test_capped_park_with_ordinary_reason_is_reparked_with_cap_text(
        self,
        plan_dir,
        plan_name,
        manifest_path,
        enable_triage,
        patch_classify,
        forbid_ruling,
        notify_calls,
        park_calls,
    ):
        story = {
            "status": "parked",
            "parked_reason": "needs a look",
            "worktree": "",
            "triage_attempts": triage_mod.TRIAGE_MAX_ATTEMPTS,
            "triage_actions": ["park_for_human"],
        }
        _write_manifest(manifest_path, {"paused": False, "stories": {"S1": story}})

        triage_mod.run_triage_sweep(plan_name)

        assert len(park_calls) == 1
        assert "at or above cap" in _read_story(manifest_path)["parked_reason"]

    def test_capped_park_with_ordinary_reason_notifies_once(
        self,
        plan_dir,
        plan_name,
        manifest_path,
        enable_triage,
        patch_classify,
        forbid_ruling,
        notify_calls,
        park_calls,
    ):
        story = {
            "status": "parked",
            "parked_reason": "needs a look",
            "worktree": "",
            "triage_attempts": triage_mod.TRIAGE_MAX_ATTEMPTS,
            "triage_actions": ["park_for_human"],
        }
        _write_manifest(manifest_path, {"paused": False, "stories": {"S1": story}})

        triage_mod.run_triage_sweep(plan_name)

        assert len(notify_calls) == 1
        assert notify_calls[0]["kwargs"].get("event") == "story_parked"

    def test_capped_failed_story_with_ci_looking_reason_is_parked(
        self,
        plan_dir,
        plan_name,
        manifest_path,
        enable_triage,
        patch_classify,
        forbid_ruling,
        notify_calls,
        park_calls,
    ):
        story = {
            "status": "failed",
            "parked_reason": CI_FAILED_REASON,
            "worktree": "",
            "triage_attempts": triage_mod.TRIAGE_MAX_ATTEMPTS,
            "triage_actions": [],
        }
        _write_manifest(manifest_path, {"paused": False, "stories": {"S1": story}})

        triage_mod.run_triage_sweep(plan_name)

        assert _read_story(manifest_path)["status"] == "parked"

    def test_capped_failed_story_with_ci_looking_reason_is_reparked_with_cap_text(
        self,
        plan_dir,
        plan_name,
        manifest_path,
        enable_triage,
        patch_classify,
        forbid_ruling,
        notify_calls,
        park_calls,
    ):
        story = {
            "status": "failed",
            "parked_reason": CI_FAILED_REASON,
            "worktree": "",
            "triage_attempts": triage_mod.TRIAGE_MAX_ATTEMPTS,
            "triage_actions": [],
        }
        _write_manifest(manifest_path, {"paused": False, "stories": {"S1": story}})

        triage_mod.run_triage_sweep(plan_name)

        assert "at or above cap" in _read_story(manifest_path)["parked_reason"]


# ---------------------------------------------------------------------------
# Boundary: one attempt is still under the cap, so the ruling takes it
# ---------------------------------------------------------------------------


class TestCiFailedParkUnderCapIsRuled:
    def test_ci_failed_park_with_one_attempt_is_handed_to_the_ruling(
        self,
        plan_dir,
        plan_name,
        manifest_path,
        enable_triage,
        patch_classify,
        rule_calls,
        apply_calls,
    ):
        story = _ci_failed_capped_story()
        story["triage_attempts"] = triage_mod.TRIAGE_MAX_ATTEMPTS - 1
        _write_manifest(manifest_path, {"paused": False, "stories": {"S1": story}})

        triage_mod.run_triage_sweep(plan_name)

        assert [call["story_key"] for call in rule_calls] == ["S1"]
