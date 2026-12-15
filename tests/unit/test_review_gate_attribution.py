"""``review_changes_requested`` records name the gate that sent the story back.

A scope-gate rejection, a high-risk security rejection and an ordinary
reviewer rejection all emit ``review_changes_requested``. The record's ``role``
key tells them apart: ``scope_gate``, ``security`` or ``review``. A security
deferral (no verdict) sends nothing back, so it must not mark the story.

Drives the REAL ``pipeline.server.review_story`` against a real git repo, the
same way ``test_review_changes_requested_metrics.py`` does.
"""

import json
import subprocess

import pytest

import pipeline.server as p
from pipeline import persistence as ppers
from tests.unit._pipeline_mcp_server_test_helpers import agents_dir  # noqa: F401

EVENT = "review_changes_requested"
_BOUNCE = "Add a test.\nVERDICT: REQUEST_CHANGES"
_APPROVE = "VERDICT: APPROVE"
_NO_VERDICT = "Looks plausible, no verdict given."


@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    d = tmp_path / "plans"
    d.mkdir()
    monkeypatch.setattr(p, "PLAN_DIR", d)
    monkeypatch.setattr(ppers, "PLAN_DIR", d)
    return d


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _init_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "pipeline").mkdir()
    (repo / "pipeline" / "foo.py").write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    _git(repo, "branch", "-M", "main")
    _git(repo, "checkout", "-b", "feature")
    return repo


def _commit_change(repo, *, out_of_scope):
    (repo / "pipeline" / "foo.py").write_text("x = 2\n")
    if out_of_scope:
        (repo / "stray.py").write_text("y = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "change")


def _install(monkeypatch, calls, *, main_output, security_output=_APPROVE):
    monkeypatch.setattr(p, "_auto_escalation_enabled", lambda: False)
    monkeypatch.setattr(ppers, "_notify_user", lambda *a, **k: calls.append(k))
    monkeypatch.setattr(p, "_run_reviewer", lambda *a, **k: main_output)
    monkeypatch.setattr(p, "_run_security_reviewer", lambda *a, **k: security_output)


def _run(plan_dir, story):
    """Store ``story`` as S1, run review_story, and return the stored story."""
    (plan_dir / "ga.manifest.json").write_text(
        json.dumps({"epics": {}, "stories": {"S1": story}})
    )
    p.review_story("ga", "S1")
    saved = json.loads((plan_dir / "ga.manifest.json").read_text())
    return saved["stories"]["S1"]


def _story(repo, **extra):
    return {
        "summary": "Add thing",
        "status": "tests_passed",
        "worktree": str(repo),
        "risk": "low",
        "files": ["pipeline/foo.py"],
        **extra,
    }


def _bounces(calls):
    return [c for c in calls if c.get("event") == EVENT]


def test_llm_reviewer_rejection_records_role_review(plan_dir, monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    _commit_change(repo, out_of_scope=False)
    calls = []
    _install(monkeypatch, calls, main_output=_BOUNCE)

    _run(plan_dir, _story(repo))

    bounces = _bounces(calls)
    assert len(bounces) == 1
    assert bounces[0]["role"] == "review"


def test_scope_gate_rejection_records_role_scope_gate(plan_dir, monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    _commit_change(repo, out_of_scope=True)
    calls = []
    _install(monkeypatch, calls, main_output=_BOUNCE)

    _run(plan_dir, _story(repo))

    bounces = _bounces(calls)
    assert len(bounces) == 1
    assert bounces[0]["role"] == "scope_gate"


def test_security_rejection_records_role_security(
    plan_dir, agents_dir, monkeypatch, tmp_path  # noqa: F811
):
    repo = _init_repo(tmp_path)
    _commit_change(repo, out_of_scope=False)
    calls = []
    _install(monkeypatch, calls, main_output=_APPROVE, security_output=_BOUNCE)

    _run(plan_dir, _story(repo, risk="high"))

    bounces = _bounces(calls)
    assert len(bounces) == 1
    assert bounces[0]["role"] == "security"


def test_main_rejection_after_security_approval_records_role_review(
    plan_dir, agents_dir, monkeypatch, tmp_path  # noqa: F811
):
    repo = _init_repo(tmp_path)
    _commit_change(repo, out_of_scope=False)
    calls = []
    _install(monkeypatch, calls, main_output=_BOUNCE, security_output=_APPROVE)

    _run(plan_dir, _story(repo, risk="high"))

    bounces = _bounces(calls)
    assert len(bounces) == 1
    assert bounces[0]["role"] == "review"


def test_security_rejection_marker_is_consumed_before_the_next_cycle(
    plan_dir, agents_dir, monkeypatch, tmp_path  # noqa: F811
):
    repo = _init_repo(tmp_path)
    _commit_change(repo, out_of_scope=False)
    first_calls = []
    _install(monkeypatch, first_calls, main_output=_APPROVE, security_output=_BOUNCE)
    stored = _run(plan_dir, _story(repo, risk="high"))
    assert "last_rejection_gate" not in stored

    # A new head is needed, or review_story skips an unchanged reviewed head.
    (repo / "pipeline" / "foo.py").write_text("x = 3\n")
    _git(repo, "commit", "-am", "rework")
    next_calls = []
    _install(monkeypatch, next_calls, main_output=_BOUNCE, security_output=_APPROVE)
    _run(plan_dir, {**stored, "status": "tests_passed"})

    bounces = _bounces(next_calls)
    assert len(bounces) == 1
    assert bounces[0]["role"] == "review"


def test_security_deferral_without_verdict_leaves_no_rejection_marker(
    plan_dir, agents_dir, monkeypatch, tmp_path  # noqa: F811
):
    repo = _init_repo(tmp_path)
    _commit_change(repo, out_of_scope=False)
    calls = []
    _install(monkeypatch, calls, main_output=_APPROVE, security_output=_NO_VERDICT)

    stored = _run(plan_dir, _story(repo, risk="high"))

    assert stored["status"] == "tests_passed"
    assert "last_rejection_gate" not in stored
    assert _bounces(calls) == []
