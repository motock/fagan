"""An approving review notifies once with the ``review_approved`` event.

Before this, ``finish_approved`` opened the pull request and returned without a
notification, so a story's event history showed no review that approved it and
which commit it covered. The notification names the reviewed commit (the
``review_verdict_sha`` bound before the reviewer ran) and the pull request.

It is informational: it is not a rework cycle and does not disqualify a story
from first-pass clean.

Drives the REAL ``pipeline.server.review_story`` against a real git repo.
Fixture shape is cribbed from ``tests/unit/test_review_changes_requested_metrics.py``.
"""

import json
import subprocess

import pytest

import pipeline.review_orchestrator as orch
import pipeline.server as p
from app import backend
from pipeline import persistence as ppers
from pipeline import pr as _pr_owner
from pipeline import story_metrics
from tests.unit._pipeline_mcp_server_test_helpers import agents_dir  # noqa: F401

# Keeps the reviewer persona body out of the real ``agents/`` directory.
pytestmark = pytest.mark.usefixtures("agents_dir")

EVENT = "review_approved"
PR_URL = "https://gh/pr/1"
_APPROVE = "Looks good.\nVERDICT: APPROVE"
_BOUNCE = "Add a test.\nVERDICT: REQUEST_CHANGES"


class _FakeReviewerDriver:
    """The LLM boundary behind the reviewer: returns the canned verdict text."""

    def __init__(self, text):
        self._text = text

    def complete(self, prompt, **kwargs):
        return self._text


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _head(repo):
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _init_repo(tmp_path):
    """A repo on branch ``main`` with a base commit, then branch ``feature``."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "pipeline").mkdir()
    (repo / "pipeline" / "foo.py").write_text("x = 1\n")
    (repo / "pipeline" / "bar.py").write_text("y = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    _git(repo, "branch", "-M", "main")
    _git(repo, "checkout", "-b", "feature")
    return repo


def _commit_change(repo, name="foo.py", value="x = 2\n"):
    (repo / "pipeline" / name).write_text(value)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "change")


def _review(plan_dir, monkeypatch, repo, *, reviewer_output, open_pr=None,
            security_output="VERDICT: APPROVE", **story_extra):
    """Run review_story with the reviewer backend and the PR open stubbed.

    Returns (notify kwargs list, the story as stored in the manifest afterwards).
    """
    calls = []
    monkeypatch.setattr(ppers, "_notify_user", lambda *a, **k: calls.append({"message": a[1], **k}))
    monkeypatch.setattr(backend, "get_backend", lambda role, name=None: _FakeReviewerDriver(reviewer_output))
    monkeypatch.setattr(orch, "_run_security_reviewer", lambda *a, **k: security_output)
    monkeypatch.setattr(orch, "_warn_on_pr_title_mismatch", lambda *a, **k: None)
    monkeypatch.setattr(
        _pr_owner, "_open_pr", open_pr or (lambda wt, key, story: PR_URL),
    )
    # The approving path posts the security verdict to the PR; without this stub
    # the test would shell out to a real `gh` against the throwaway repo.
    monkeypatch.setattr(_pr_owner, "_post_pr_comment", lambda *a, **k: None)
    story = {
        "summary": "Add thing",
        "status": "tests_passed",
        "worktree": str(repo),
        "risk": "low",
        "files": ["pipeline/foo.py"],
        **story_extra,
    }
    (plan_dir / "ra.manifest.json").write_text(
        json.dumps({"epics": {}, "stories": {"S1": story}})
    )
    p.review_story("ra", "S1")
    saved = json.loads((plan_dir / "ra.manifest.json").read_text())
    return calls, saved["stories"]["S1"]


def _events(calls, name):
    return [c for c in calls if c.get("event") == name]


def test_an_approval_sends_exactly_one_review_approved_notification(plan_dir, monkeypatch):
    repo = _init_repo(plan_dir.parent)
    _commit_change(repo)

    calls, _ = _review(plan_dir, monkeypatch, repo, reviewer_output=_APPROVE)

    assert len(_events(calls, EVENT)) == 1


def test_the_review_approved_notification_carries_the_story_key(plan_dir, monkeypatch):
    repo = _init_repo(plan_dir.parent)
    _commit_change(repo)

    calls, _ = _review(plan_dir, monkeypatch, repo, reviewer_output=_APPROVE)

    assert _events(calls, EVENT)[0]["story_key"] == "S1"


def test_the_review_approved_message_names_the_reviewed_commit_and_the_pr(plan_dir, monkeypatch):
    repo = _init_repo(plan_dir.parent)
    _commit_change(repo)
    head = _head(repo)

    calls, _ = _review(plan_dir, monkeypatch, repo, reviewer_output=_APPROVE)

    message = _events(calls, EVENT)[0]["message"]
    assert head[:8] in message
    assert PR_URL in message


def test_an_unbound_approval_message_has_no_sha_and_names_the_pr(plan_dir, monkeypatch):
    """A worktree that is missing gives no reviewed sha: the message must say so
    by omission rather than invent one."""
    missing = plan_dir.parent / "no-such-worktree"

    calls, _ = _review(plan_dir, monkeypatch, missing, reviewer_output=_APPROVE)

    assert _events(calls, EVENT)[0]["message"] == f"S1 approved by review: {PR_URL}"


def test_a_request_changes_review_sends_no_review_approved_notification(plan_dir, monkeypatch):
    repo = _init_repo(plan_dir.parent)
    _commit_change(repo)

    calls, _ = _review(plan_dir, monkeypatch, repo, reviewer_output=_BOUNCE)

    assert _events(calls, EVENT) == []


def test_a_failed_pr_open_sends_no_review_approved_notification(plan_dir, monkeypatch):
    repo = _init_repo(plan_dir.parent)
    _commit_change(repo)

    def _failing_open(wt, key, story):
        raise subprocess.CalledProcessError(1, ["gh", "pr", "create"])

    calls, story = _review(
        plan_dir, monkeypatch, repo, reviewer_output=_APPROVE, open_pr=_failing_open,
    )

    assert _events(calls, EVENT) == []
    assert story["status"] != "pr_open"


def test_an_approval_downgraded_for_an_unaddressed_finding_sends_no_review_approved(
    plan_dir, monkeypatch,
):
    repo = _init_repo(plan_dir.parent)
    _commit_change(repo, name="bar.py", value="y = 2\n")
    flagged_sha = _head(repo)
    _commit_change(repo, name="foo.py", value="x = 3\n")

    calls, story = _review(
        plan_dir, monkeypatch, repo, reviewer_output=_APPROVE,
        last_reviewed_sha=flagged_sha, last_review_findings=["pipeline/bar.py"],
    )

    assert story["status"] == "changes_requested"
    assert _events(calls, EVENT) == []


def test_a_high_risk_double_approval_sends_exactly_one_review_approved_notification(
    plan_dir, monkeypatch,
):
    repo = _init_repo(plan_dir.parent)
    _commit_change(repo)

    calls, story = _review(
        plan_dir, monkeypatch, repo, reviewer_output=_APPROVE,
        security_output="VERDICT: APPROVE", risk="high",
    )

    assert story["status"] == "pr_open"
    assert len(_events(calls, EVENT)) == 1


def _metrics(*events):
    records = [{"event": name, "story_key": "S1"} for name in events]
    return story_metrics.compute_story_metrics(records)["S1"]


def test_an_approval_does_not_disqualify_a_first_pass_clean_story():
    group = _metrics(EVENT, "story_merged")
    assert group["first_pass_clean"] is True
    assert group["disqualifying_events"] == 0


def test_an_approval_adds_no_rework_cycle_or_extra_cost():
    group = _metrics(EVENT, "story_merged")
    assert group["rework_cycles"] == 0
    assert group["cost"] == 1
