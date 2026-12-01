"""A just-pushed commit the forge cannot see yet is pending CI, not unreadable.

The merge gate rebases and force-pushes a story branch, then reads CI for the
pushed sha in the same pass. GitHub has not indexed the new commit yet, so
``gh api .../commits/<sha>/check-runs`` exits 1 with ``No commit found for
SHA``. That answer used to reach the scheduler as ``unreadable`` and voided a
human's approval with ``ci_unreadable``. It must instead wait (``pending``),
bounded by the same CI budget as running checks.

The fixture stderr is the exact line the forge's ``gh`` printed for an unknown
40-hex sha (captured 2026-12-02 with the command the forge runs). Only the
external boundaries are faked: ``gh`` (subprocess), ``git`` (the rebase and
push), and the notifications. CI resolution runs for real through
``pipeline.ci`` and ``GitHubForge``.
"""

# ruff: noqa: F811
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from pipeline import advance as adv
from pipeline import advance_merge, review_merge_binding
from pipeline import ci as ci_mod
from pipeline import config as config_mod
from pipeline import merge as merge_mod
from pipeline import pr as pr_mod
from pipeline import rebase as rebase_mod
from pipeline import server as server_mod
from pipeline.forge import PASS, PENDING, CIStatusUnreadable
from pipeline.forge_github import GitHubForge
from tests.unit._pipeline_mcp_server_test_helpers import (  # noqa: F401
    _write_manifest,
    plan_dir,
)

PLAN = "commit-not-visible-plan"
KEY = "CNV-1"
HEAD = "head-1"
# The commit the gate pushes; GitHub has not indexed it yet.
PUSHED = "0123456789abcdef0123456789abcdef01234567"
BRANCH = "agent/CNV-1"

# Captured from `gh api repos/motock/fagan/commits/<unknown sha>/check-runs`
# (exit 1). Only "No commit found for SHA" and "HTTP 422" are matched.
NOT_VISIBLE_STDERR = f"gh: No commit found for SHA: {PUSHED} (HTTP 422)\n"
GREEN_CHECK_RUNS = (
    json.dumps({"name": "build", "status": "completed", "conclusion": "success"}) + "\n"
)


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


def _store(plan_dir, story) -> None:
    path = plan_dir / f"{PLAN}.manifest.json"
    manifest = json.loads(path.read_text())
    manifest["stories"][KEY] = story
    path.write_text(json.dumps(manifest, indent=2))


def _summary() -> dict:
    return {"parked": [], "notify": [], "failed": [], "merged": [], "ci_pending": []}


class _Gh:
    """The gh boundary: one answer per call, recorded for assertions."""

    def __init__(self):
        self.returncode = 0
        self.stdout = ""
        self.stderr = ""
        self.calls: list[list[str]] = []


@pytest.fixture
def boundaries(monkeypatch):
    gh = _Gh()
    seen = {"merges": [], "tip": HEAD}

    def _fake_run(argv, **_kwargs):
        if argv[0] != "gh":
            raise AssertionError(f"unexpected subprocess in the merge pass: {argv[0]}")
        gh.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, gh.returncode, gh.stdout, gh.stderr)

    def _rebase_and_push(*_a, **_k):
        seen["tip"] = PUSHED
        return "", PUSHED

    def _merge_pr(_worktree, story_key, **_kwargs):
        seen["merges"].append(story_key)

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(
        review_merge_binding, "branch_head_sha", lambda *a, **k: seen["tip"]
    )
    monkeypatch.setattr(adv, "_rebase_and_push_for_merge", _rebase_and_push)
    monkeypatch.setattr(rebase_mod, "_rebase_onto_master", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(pr_mod, "_merge_pr", _merge_pr)
    monkeypatch.setattr(adv, "_merge_pr", _merge_pr)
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
        merge_mod,
        "_adjudicate_high_risk_merge",
        lambda *a, **k: {"action": "park", "reason": "overlord must not be asked"},
    )
    monkeypatch.setattr(config_mod, "PIPELINE_AUTONOMY", "full", raising=False)
    monkeypatch.setattr(config_mod, "PIPELINE_RISK_THRESHOLD", "low", raising=False)
    monkeypatch.setattr(ci_mod, "_ci_rerun", lambda sha: None)
    return gh, seen


def _approve(plan_dir) -> None:
    """Stamp a real human approval for the held head, as the MCP route does."""
    _write_manifest(plan_dir, PLAN, {KEY: _story()})
    server_mod.approve_merge(PLAN, KEY)


def _tick(summary=None) -> dict:
    summary = summary or _summary()
    advance_merge._adjudicate_merges(PLAN, summary)
    return summary


# --------------------------------------------------------------------------- #
# The adapter: the not-visible answer is pending only for a read by sha.
# --------------------------------------------------------------------------- #


def _gh_fails(monkeypatch, stderr: str, returncode: int = 1) -> None:
    def _fake_run(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, returncode, "", stderr)

    monkeypatch.setattr(subprocess, "run", _fake_run)


def test_sha_read_of_a_commit_not_yet_visible_is_pending(monkeypatch):
    _gh_fails(monkeypatch, NOT_VISIBLE_STDERR)

    snapshot = GitHubForge().checks_snapshot(BRANCH, PUSHED)

    assert list(snapshot.values()) == [PENDING]


def test_sha_read_of_a_commit_not_yet_visible_is_never_pass(monkeypatch):
    _gh_fails(monkeypatch, NOT_VISIBLE_STDERR)

    snapshot = GitHubForge().checks_snapshot(BRANCH, PUSHED)

    assert PASS not in snapshot.values()


def test_branch_read_with_the_same_answer_stays_unreadable(monkeypatch):
    _gh_fails(monkeypatch, NOT_VISIBLE_STDERR)

    with pytest.raises(CIStatusUnreadable):
        GitHubForge().checks_snapshot(BRANCH, "")


@pytest.mark.parametrize(
    "stderr",
    [
        "gh: Bad credentials (HTTP 401)\n",
        "gh: API rate limit exceeded for user (HTTP 403)\n",
        "gh: Not Found (HTTP 404)\n",
        "gh: No commit found for SHA: 0123 (HTTP 404)\n",
        "gh: Unprocessable Entity (HTTP 422)\n",
        "",
    ],
    ids=[
        "auth",
        "rate-limit",
        "repo-not-found",
        "not-found-status",
        "422-other",
        "empty",
    ],
)
def test_sha_read_with_any_other_error_stays_unreadable(monkeypatch, stderr):
    _gh_fails(monkeypatch, stderr)

    with pytest.raises(CIStatusUnreadable):
        GitHubForge().checks_snapshot(BRANCH, PUSHED)


def test_sha_read_when_gh_is_missing_stays_unreadable(monkeypatch):
    def _missing(argv, **_kwargs):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(subprocess, "run", _missing)

    with pytest.raises(CIStatusUnreadable):
        GitHubForge().checks_snapshot(BRANCH, PUSHED)


# --------------------------------------------------------------------------- #
# The scheduler pass: the approval survives a commit the forge cannot see yet.
# --------------------------------------------------------------------------- #


def test_not_visible_commit_does_not_void_the_approval(plan_dir, boundaries):
    gh, _seen = boundaries
    gh.returncode, gh.stderr = 1, NOT_VISIBLE_STDERR
    _approve(plan_dir)

    _tick()

    story = _load(plan_dir)
    assert "merge_approval_voided" not in story
    assert story["merge_approval"]["review_sha"] == HEAD


def test_not_visible_commit_records_pending_checks(plan_dir, boundaries):
    gh, _seen = boundaries
    gh.returncode, gh.stderr = 1, NOT_VISIBLE_STDERR
    _approve(plan_dir)

    _tick()

    assert _load(plan_dir)["pr_checks"]["state"] == PENDING


def test_not_visible_commit_lists_the_story_as_ci_pending(plan_dir, boundaries):
    gh, _seen = boundaries
    gh.returncode, gh.stderr = 1, NOT_VISIBLE_STDERR
    _approve(plan_dir)

    summary = _tick()

    assert summary["ci_pending"] == [KEY]


def test_not_visible_commit_never_merges(plan_dir, boundaries):
    gh, seen = boundaries
    gh.returncode, gh.stderr = 1, NOT_VISIBLE_STDERR
    _approve(plan_dir)

    _tick()

    assert seen["merges"] == []
    assert _load(plan_dir)["status"] == "pr_open"


def test_auth_failure_for_the_sha_read_still_voids_the_approval(plan_dir, boundaries):
    gh, _seen = boundaries
    gh.returncode, gh.stderr = 1, "gh: Bad credentials (HTTP 401)\n"
    _approve(plan_dir)

    _tick()

    story = _load(plan_dir)
    assert "merge_approval" not in story
    assert story["merge_approval_voided"]["reason"] == "ci_unreadable"


def test_not_visible_commit_after_the_ci_budget_voids_with_ci_timeout(
    plan_dir, boundaries
):
    gh, _seen = boundaries
    gh.returncode, gh.stderr = 1, NOT_VISIBLE_STDERR
    _approve(plan_dir)
    # Pending since long before any budget: the pending bound has run out.
    story = _load(plan_dir)
    story["ci_pending_since"] = (datetime.now(UTC) - timedelta(days=365)).isoformat()
    _store(plan_dir, story)

    _tick()

    story = _load(plan_dir)
    assert "merge_approval" not in story
    assert story["merge_approval_voided"]["reason"] == "ci_timeout"


def test_not_visible_commit_inside_the_ci_budget_keeps_waiting(plan_dir, boundaries):
    gh, _seen = boundaries
    gh.returncode, gh.stderr = 1, NOT_VISIBLE_STDERR
    _approve(plan_dir)
    story = _load(plan_dir)
    story["ci_pending_since"] = datetime.now(UTC).isoformat()
    _store(plan_dir, story)

    summary = _tick()

    assert "merge_approval" in _load(plan_dir)
    assert summary["ci_pending"] == [KEY]


def test_next_pass_reading_green_lands_the_story(plan_dir, boundaries):
    gh, seen = boundaries
    gh.returncode, gh.stderr = 1, NOT_VISIBLE_STDERR
    _approve(plan_dir)
    _tick()
    assert seen["merges"] == []

    gh.returncode, gh.stderr, gh.stdout = 0, "", GREEN_CHECK_RUNS
    _tick()

    assert seen["merges"] == [KEY]
