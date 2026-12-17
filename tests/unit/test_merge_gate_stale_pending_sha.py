"""Tests for discarding a stale ``ci_pending_sha`` in the merge gate.

Background: ``_poll_ci`` stores ``story['ci_pending_sha']`` while CI is
pending. That record stays when the story leaves ``pr_open`` for rework. The
reviewer then approves a NEW commit (``review_verdict_sha`` is NEW), but
``_select_gate_sha`` still took the OLD pending sha, so the rebase-and-push
re-bound the new approval to the old commit. The merge was then refused or
gated on the old commit's CI.

``_select_gate_sha`` must compare the pending sha with ``review_verdict_sha``
first. A pending sha that differs from a non-empty verdict sha is stale: the
three pending fields are popped and the gate takes the normal path. A pending
sha that matches the verdict sha, or a story with no verdict sha, keeps the
pending behaviour unchanged.

These tests mock ``_ci_status_once`` and ``_rebase_and_push_for_merge`` (and
the other merge-gate boundaries) and never call ``gh`` or ``git``.
"""

import json
import logging
from datetime import UTC, datetime, timedelta

import pytest

import pipeline.ci as _pipeline_ci
import pipeline.server  # noqa: F401 - loads the app wiring before pipeline.* imports
from pipeline import config as _owner_config
from pipeline import persistence as _persistence_owner
from pipeline import pr as _pr_owner
from pipeline.advance_merge_ci_gate import _select_gate_sha
from pipeline.server import (
    MERGE_MAX_ATTEMPTS,
    _advance_pipeline_locked,
)

# The Store's safe value for merge_ci_timeout_s; no record is seeded here.
DEFAULT_CI_TIMEOUT_S = 900

OLD_SHA = "oldpendingsha1"
NEW_SHA = "newapprovedsha2"
REBASED_SHA = "rebasedsha3"


# ---------------------------------------------------------------------------
# Manifest helpers (local copies so this file is self-contained).
# ---------------------------------------------------------------------------
def _write_manifest(plan_dir, plan_name, stories):
    (plan_dir / f"{plan_name}.manifest.json").write_text(
        json.dumps({"epics": {}, "stories": stories}, indent=2)
    )


def _read_manifest(plan_dir, plan_name):
    return json.loads((plan_dir / f"{plan_name}.manifest.json").read_text())


def _story(**overrides):
    base = {
        "summary": "ready pr",
        "status": "pr_open",
        "review_verdict": "APPROVE", "review_verdict_sha": NEW_SHA,
        "risk": "low",
        "worktree": "/nonexistent-worktree",
    }
    base.update(overrides)
    return base


def _expired_since():
    """An ISO timestamp old enough that ``_ci_pending_expired`` is True."""
    bound = MERGE_MAX_ATTEMPTS * DEFAULT_CI_TIMEOUT_S
    return (datetime.now(UTC) - timedelta(seconds=bound + 60)).isoformat()


def _patch_merge_boundaries(monkeypatch, ci_once, *, rebase_push):
    """Stub every external boundary the merge adjudication phase touches.

    ``ci_once`` is the fake ``_ci_status_once`` to install. ``rebase_push`` is
    a fake ``_rebase_and_push_for_merge`` returning ``(gate_error, pushed_sha)``.
    The remote branch tip starts at ``NEW_SHA`` (the reviewed commit) and is
    moved by the rebase fake, as a real remote's would be. Everything else is
    made to pass so the only variable under test is the sha the gate selects
    and the CI poll it makes.
    """
    from pipeline import review_merge_binding

    tip = {"sha": NEW_SHA}
    monkeypatch.setattr(review_merge_binding, "branch_head_sha", lambda *a, **k: tip["sha"])
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTONOMY", "gated")
    monkeypatch.setattr(_owner_config, "PIPELINE_RISK_THRESHOLD", "low")
    monkeypatch.setattr(_pipeline_ci, "_ci_status_once", ci_once)
    # The blocking variant must NEVER be called by the tick.
    monkeypatch.setattr(
        _pipeline_ci, "_ci_status",
        lambda *a, **k: pytest.fail("_ci_status (blocking) called by tick"),
    )
    monkeypatch.setattr(
        "pipeline.advance._rebase_and_push_for_merge", _moving_tip(rebase_push, tip)
    )
    monkeypatch.setattr(
        _pipeline_ci, "_reverify_acceptance",
        lambda story, worktree, key, **k: {"state": "pass"},
    )
    monkeypatch.setattr(
        _pipeline_ci, "_reverify_build", lambda worktree, **k: {"state": "pass"},
    )
    monkeypatch.setattr(_pr_owner, "_merge_pr", lambda wt, key: "merged")
    monkeypatch.setattr(_pipeline_ci, "_ci_rerun", lambda sha: None)
    monkeypatch.setattr(_persistence_owner, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr("pipeline.ticketing._mark_plane_done", lambda *a, **k: None,
    )


def _moving_tip(rebase_push, tip):
    """Wrap a fake rebase-and-push so a successful push moves the remote tip."""
    def rebase_and_push(plan_name, key, branch, worktree):
        gate_error, pushed_sha = rebase_push(plan_name, key, branch, worktree)
        if not gate_error and pushed_sha:
            tip["sha"] = pushed_sha
        return gate_error, pushed_sha
    return rebase_and_push


def _recording_rebase(calls, pushed_sha=REBASED_SHA):
    """A fake rebase-and-push that counts its calls and returns ``pushed_sha``."""
    def rebase_push(plan_name, key, branch, worktree):
        calls["rp"] += 1
        return ("", pushed_sha)
    return rebase_push


# ---------------------------------------------------------------------------
# A stale pending sha is discarded when the verdict sha differs.
# ---------------------------------------------------------------------------
class TestStalePendingShaIsDiscarded:
    def test_stale_pending_polls_the_rebased_sha_never_the_old_one(
        self, plan_dir, monkeypatch
    ):
        seen = []

        def ci_once(branch, *, sha, settings):
            seen.append(sha)
            return {"state": "pending", "error": "checks running"}

        calls = {"rp": 0}
        _patch_merge_boundaries(
            monkeypatch, ci_once, rebase_push=_recording_rebase(calls)
        )
        _write_manifest(
            plan_dir, "go", {"P1": _story(ci_pending_sha=OLD_SHA)},
        )

        _advance_pipeline_locked("go")
        assert calls["rp"] == 1
        assert seen == [REBASED_SHA]

    def test_stale_pending_never_sets_verdict_sha_to_the_old_sha(
        self, plan_dir, monkeypatch
    ):
        def ci_once(branch, *, sha, settings):
            return {"state": "pending", "error": "checks running"}

        calls = {"rp": 0}
        _patch_merge_boundaries(
            monkeypatch, ci_once, rebase_push=_recording_rebase(calls)
        )
        _write_manifest(
            plan_dir, "go", {"P1": _story(ci_pending_sha=OLD_SHA)},
        )

        _advance_pipeline_locked("go")
        story = _read_manifest(plan_dir, "go")["stories"]["P1"]
        assert story.get("review_verdict_sha") != OLD_SHA
        assert story.get("review_verdict_sha") == REBASED_SHA

    def test_stale_pending_pops_the_three_stale_fields(
        self, plan_dir, monkeypatch
    ):
        # CI resolves to pass on the rebased sha, so nothing pending is
        # re-recorded and only a surviving stale field could still be present.
        def ci_once(branch, *, sha, settings):
            return {"state": "pass", "error": ""}

        calls = {"rp": 0}
        _patch_merge_boundaries(
            monkeypatch, ci_once, rebase_push=_recording_rebase(calls)
        )
        _write_manifest(
            plan_dir, "go",
            {
                "P1": _story(
                    ci_pending_sha=OLD_SHA,
                    ci_pending_since=datetime.now(UTC).isoformat(),
                    ci_rerun_attempted=True,
                )
            },
        )

        _advance_pipeline_locked("go")
        story = _read_manifest(plan_dir, "go")["stories"]["P1"]
        assert "ci_pending_sha" not in story
        assert "ci_pending_since" not in story
        assert "ci_rerun_attempted" not in story

    def test_stale_pending_logs_one_info_line_with_both_shas(
        self, plan_dir, monkeypatch, caplog
    ):
        def ci_once(branch, *, sha, settings):
            return {"state": "pending", "error": "checks running"}

        calls = {"rp": 0}
        _patch_merge_boundaries(
            monkeypatch, ci_once, rebase_push=_recording_rebase(calls)
        )
        _write_manifest(
            plan_dir, "go", {"P1": _story(ci_pending_sha=OLD_SHA)},
        )

        with caplog.at_level(logging.INFO, logger="pipeline"):
            _advance_pipeline_locked("go")
        stale = [
            r for r in caplog.records
            if r.levelno == logging.INFO and "stale" in r.getMessage()
        ]
        assert len(stale) == 1
        message = stale[0].getMessage()
        assert "P1" in message
        assert OLD_SHA[:12] in message
        assert NEW_SHA[:12] in message

    def test_stale_pending_does_not_send_the_stalled_notice(
        self, plan_dir, monkeypatch
    ):
        # The stale record's pending clock is long expired. Discarding the
        # record must reset the clock, so the stalled notice never fires for
        # the old pending episode.
        notices = []

        def ci_once(branch, *, sha, settings):
            return {"state": "pending", "error": "checks running"}

        calls = {"rp": 0}
        _patch_merge_boundaries(
            monkeypatch, ci_once, rebase_push=_recording_rebase(calls)
        )
        monkeypatch.setattr(
            _persistence_owner, "_notify_user",
            lambda *a, **k: notices.append(k.get("event")),
        )
        _write_manifest(
            plan_dir, "go",
            {
                "P1": _story(
                    ci_pending_sha=OLD_SHA,
                    ci_pending_since=_expired_since(),
                )
            },
        )

        _advance_pipeline_locked("go")
        assert "ci_pending_stalled" not in notices


# ---------------------------------------------------------------------------
# Matching or absent verdict sha keeps the pending behaviour unchanged.
# ---------------------------------------------------------------------------
class TestPendingShaUnchangedWhenNotStale:
    def test_pending_sha_equal_to_verdict_sha_polls_it_without_rebase(
        self, plan_dir, monkeypatch
    ):
        seen = []

        def ci_once(branch, *, sha, settings):
            seen.append(sha)
            return {"state": "pending", "error": "checks running"}

        calls = {"rp": 0}
        _patch_merge_boundaries(
            monkeypatch, ci_once, rebase_push=_recording_rebase(calls)
        )
        _write_manifest(
            plan_dir, "go",
            {"P1": _story(review_verdict_sha=NEW_SHA, ci_pending_sha=NEW_SHA)},
        )

        _advance_pipeline_locked("go")
        assert calls["rp"] == 0
        assert seen == [NEW_SHA]

    def test_select_keeps_pending_sha_when_verdict_sha_is_missing(
        self, monkeypatch
    ):
        calls = {"rp": 0}
        monkeypatch.setattr(
            "pipeline.advance._rebase_and_push_for_merge", _recording_rebase(calls)
        )
        story = _story(ci_pending_sha=OLD_SHA)
        del story["review_verdict_sha"]

        selected = _select_gate_sha("go", "P1", story, "agent/P1", "")
        assert selected == ("", OLD_SHA)
        assert calls["rp"] == 0
        assert story["ci_pending_sha"] == OLD_SHA

    def test_select_keeps_pending_sha_when_verdict_sha_is_empty(
        self, monkeypatch
    ):
        calls = {"rp": 0}
        monkeypatch.setattr(
            "pipeline.advance._rebase_and_push_for_merge", _recording_rebase(calls)
        )
        story = _story(review_verdict_sha="", ci_pending_sha=OLD_SHA)

        selected = _select_gate_sha("go", "P1", story, "agent/P1", "")
        assert selected == ("", OLD_SHA)
        assert calls["rp"] == 0
        assert story["ci_pending_sha"] == OLD_SHA
