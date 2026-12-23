"""Restoring a story's worktree from its branch when the directory is gone.

An operator clean-up can remove a story's worktree directory while the story
is unfinished and its branch still exists. These tests drive the restore
function and the two dispatch call sites (resumed and fresh) against real git
repositories in ``tmp_path``, with origin a bare repository next to the work
clone.
"""
import contextlib
import logging
import re
import shutil
import subprocess

import pytest

from pipeline import dispatch as pdisp
from pipeline import dispatch_fresh_worktree as dfw
from pipeline import dispatch_worktree
from pipeline.dispatch_restore_worktree import (
    FAILED,
    NO_BRANCH,
    NOT_APPLICABLE,
    RESTORED,
    restore_worktree,
)


def _git(cwd, *args):
    completed = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return completed.stdout.strip()


def _commit(work, name):
    (work / name).write_text(name + "\n")
    _git(work, "add", name)
    _git(work, "commit", "-q", "-m", f"add {name}")
    return _git(work, "rev-parse", "HEAD")


def _local_branch_with_commit(work, branch):
    """Create ``branch`` with one commit that is never pushed."""
    _git(work, "checkout", "-q", "-b", branch)
    sha = _commit(work, branch.replace("/", "_") + ".txt")
    _git(work, "checkout", "-q", "main")
    return sha


def _origin_only_branch(work, branch):
    """Push ``branch`` to origin, then drop the local copy."""
    sha = _local_branch_with_commit(work, branch)
    _git(work, "push", "-q", "origin", branch)
    _git(work, "branch", "-q", "-D", branch)
    return sha


@pytest.fixture
def repos(tmp_path):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    _git(tmp_path, "init", "-q", "-b", "main", str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    _git(work, "config", "commit.gpgsign", "false")
    _git(work, "remote", "add", "origin", str(origin))
    _commit(work, "base.txt")
    _git(work, "push", "-q", "origin", "main")
    return work, origin


@pytest.fixture
def dispatch_env(repos, monkeypatch):
    """Point the dispatch module at the test repository; record notices and manifests."""
    work, _ = repos
    monkeypatch.setattr(
        pdisp, "_scoped_repo_root", lambda _plan: contextlib.nullcontext(work)
    )
    monkeypatch.setattr(pdisp, "_default_branch", lambda: "main")
    notices = []
    monkeypatch.setattr(
        pdisp, "_notify_user",
        lambda plan, message, **kwargs: notices.append((message, kwargs)),
    )
    saved = []
    monkeypatch.setattr(
        pdisp.bound_records, "put_manifest",
        lambda _store, plan, manifest: saved.append(plan),
    )
    return notices, saved


# ---------- restore_worktree: the restore function on its own ----------


def test_restores_absent_path_from_local_branch(repos, tmp_path):
    work, _ = repos
    sha = _local_branch_with_commit(work, "agent/x")
    wt = tmp_path / "wt"

    result = restore_worktree(work, "agent/x", wt)

    assert result.outcome == RESTORED
    assert result.source == "local"
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "agent/x"
    assert _git(wt, "rev-parse", "HEAD") == sha
    assert f"worktree {wt.resolve()}" in _git(work, "worktree", "list", "--porcelain")


def test_restores_into_an_empty_directory(repos, tmp_path):
    work, _ = repos
    sha = _local_branch_with_commit(work, "agent/x")
    wt = tmp_path / "wt"
    wt.mkdir()

    result = restore_worktree(work, "agent/x", wt)

    assert result.outcome == RESTORED
    assert _git(wt, "rev-parse", "HEAD") == sha


def test_restores_after_directory_removed_without_worktree_remove(repos, tmp_path):
    work, _ = repos
    sha = _local_branch_with_commit(work, "agent/x")
    wt = tmp_path / "wt"
    _git(work, "worktree", "add", str(wt), "agent/x")
    shutil.rmtree(wt)

    result = restore_worktree(work, "agent/x", wt)

    assert result.outcome == RESTORED
    assert _git(wt, "rev-parse", "HEAD") == sha


def test_restores_from_origin_when_only_origin_has_the_branch(repos, tmp_path):
    work, _ = repos
    sha = _origin_only_branch(work, "agent/y")
    wt = tmp_path / "wt"

    result = restore_worktree(work, "agent/y", wt)

    assert result.outcome == RESTORED
    assert result.source == "origin"
    assert _git(wt, "rev-parse", "HEAD") == sha


def test_leaves_a_non_empty_plain_directory_untouched(repos, tmp_path):
    work, _ = repos
    _local_branch_with_commit(work, "agent/x")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "notes.txt").write_text("keep\n")

    result = restore_worktree(work, "agent/x", wt)

    assert result.outcome == NOT_APPLICABLE
    assert sorted(p.name for p in wt.iterdir()) == ["notes.txt"]
    assert (wt / "notes.txt").read_text() == "keep\n"


def test_reports_no_branch_when_no_branch_exists_anywhere(repos, tmp_path):
    work, _ = repos
    wt = tmp_path / "wt"

    result = restore_worktree(work, "agent/none", wt)

    assert result.outcome == NO_BRANCH
    assert not wt.exists()


def test_existing_worktree_with_git_is_not_applicable_and_unchanged(repos, tmp_path):
    work, _ = repos
    _local_branch_with_commit(work, "agent/x")
    wt = tmp_path / "wt"
    _git(work, "worktree", "add", str(wt), "agent/x")
    before = _git(work, "worktree", "list", "--porcelain")

    result = restore_worktree(work, "agent/x", wt)

    assert result.outcome == NOT_APPLICABLE
    assert _git(work, "worktree", "list", "--porcelain") == before
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "agent/x"


def test_failed_restore_reports_a_short_reason_code_not_git_output(repos, tmp_path):
    work, _ = repos
    _local_branch_with_commit(work, "agent/x")
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where a directory is needed\n")

    result = restore_worktree(work, "agent/x", blocker / "wt")

    assert result.outcome == FAILED
    assert re.fullmatch(r"[a-z_]+", result.reason)
    assert "fatal" not in result.reason
    assert str(blocker) not in result.reason


def test_unreachable_origin_fails_closed_with_a_reason_code(repos, tmp_path):
    work, _ = repos
    _git(work, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    wt = tmp_path / "wt"

    result = restore_worktree(work, "agent/none", wt)

    assert result.outcome == FAILED
    assert result.reason == "origin_unreachable"
    assert not wt.exists()


# ---------- prepare_worktree: resumed dispatch ----------


def test_resumed_dispatch_restores_then_runs_the_staleness_check(
    repos, tmp_path, dispatch_env, monkeypatch
):
    work, _ = repos
    sha = _local_branch_with_commit(work, "agent/x")
    wt = tmp_path / "wt"
    checked = []
    monkeypatch.setattr(
        dfw, "_check_resumed_staleness",
        lambda *args: checked.append(args) or None,
    )
    story = {"status": "interrupted"}

    early = dfw.prepare_worktree(
        "plan", "KEY-1", story, {}, "agent/x", wt, resuming=True
    )

    assert early is None
    assert len(checked) == 1
    assert _git(wt, "rev-parse", "HEAD") == sha
    assert "dispatch_block_reason" not in story


def test_resumed_dispatch_refuses_when_the_restore_fails(
    repos, tmp_path, dispatch_env
):
    work, _ = repos
    _git(work, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    wt = tmp_path / "wt"
    notices, saved = dispatch_env
    story = {"status": "interrupted"}

    early = dfw.prepare_worktree(
        "plan", "KEY-1", story, {}, "agent/x", wt, resuming=True
    )

    assert early == {
        "ok": False,
        "error": story["dispatch_block_reason"],
        "story_key": "KEY-1",
        "branch": "agent/x",
        "outcome": "worktree_restore_failed",
    }
    assert not wt.exists()
    assert len(notices) == 1
    assert notices[0][1]["dedup_key"] == "worktree_restore_failed:KEY-1"
    assert saved == ["plan"]


def test_restore_logs_one_info_record_with_fields_and_no_path(
    repos, tmp_path, dispatch_env, monkeypatch, caplog
):
    work, _ = repos
    _local_branch_with_commit(work, "agent/x")
    wt = tmp_path / "wt"
    monkeypatch.setattr(dfw, "_check_resumed_staleness", lambda *args: None)

    with caplog.at_level(logging.INFO, logger="pipeline"):
        dfw.prepare_worktree(
            "plan", "KEY-1", {"status": "interrupted"}, {}, "agent/x", wt,
            resuming=True,
        )

    records = [r for r in caplog.records if "restored" in r.getMessage()]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.INFO
    assert (record.plan, record.story_key, record.branch, record.source) == (
        "plan", "KEY-1", "agent/x", "local",
    )
    assert str(wt) not in record.getMessage()


# ---------- _create_fresh_worktree: fresh dispatch is not restored ----------


def test_fresh_dispatch_with_existing_local_branch_refuses_and_creates_nothing(
    repos, tmp_path, monkeypatch
):
    work, _ = repos
    _local_branch_with_commit(work, "agent/x")
    monkeypatch.setattr(
        dispatch_worktree, "_scoped_repo_root",
        lambda _plan: contextlib.nullcontext(work),
    )
    monkeypatch.setattr(dispatch_worktree, "_default_branch", lambda: "main")
    monkeypatch.setattr(
        dispatch_worktree, "_provision_worktree_venv", lambda _path: None
    )
    monkeypatch.setattr(
        dispatch_worktree, "_exclude_worktree_logs_from_tracking",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(dispatch_worktree, "record_audit", lambda *a, **k: None)
    wt = tmp_path / "wt"

    result = dispatch_worktree._create_fresh_worktree(
        "plan", "agent/x", wt, story_key="KEY-1"
    )

    assert result["ok"] is False
    assert not wt.exists()


# ---------- resumed dispatch with no branch anywhere: restart from the default branch ----------


@pytest.fixture
def fresh_setup(repos, dispatch_env, monkeypatch):
    """Let the fresh-worktree creator run against the test repository.

    ``dispatch_env`` already routes ``pdisp._scoped_repo_root``; the creator
    reads its own module globals, so the same repository is wired there too.
    Provisioning, the exclusion of logs and the audit write are not under test.
    """
    work, _ = repos
    monkeypatch.setattr(
        dispatch_worktree, "_scoped_repo_root",
        lambda _plan: contextlib.nullcontext(work),
    )
    monkeypatch.setattr(dispatch_worktree, "_default_branch", lambda: "main")
    monkeypatch.setattr(
        dispatch_worktree, "_provision_worktree_venv", lambda _path: None
    )
    monkeypatch.setattr(
        dispatch_worktree, "_exclude_worktree_logs_from_tracking",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(dispatch_worktree, "record_audit", lambda *a, **k: None)
    monkeypatch.setattr(dfw, "_check_resumed_staleness", lambda *args: None)
    return work


def _restart_notices(notices):
    return [(m, kw) for m, kw in notices if kw.get("event") == "story_restarted_from_scratch"]


def test_resumed_dispatch_restarts_from_default_branch_when_path_absent(
    repos, tmp_path, fresh_setup, dispatch_env
):
    work = fresh_setup
    notices, _ = dispatch_env
    wt = tmp_path / "wt"
    story = {"status": "interrupted", "dispatch_block_reason": "stale reason"}

    early = dfw.prepare_worktree(
        "plan", "KEY-1", story, {}, "agent/none", wt, resuming=True
    )

    assert early is None
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "agent/none"
    assert _git(wt, "rev-parse", "HEAD") == _git(work, "rev-parse", "main")
    assert f"worktree {wt.resolve()}" in _git(work, "worktree", "list", "--porcelain")
    assert "dispatch_block_reason" not in story
    assert len(notices) == 1
    message, kwargs = notices[0]
    assert "KEY-1" in message
    assert kwargs["event"] == "story_restarted_from_scratch"
    assert kwargs["severity"] == "warning"
    assert kwargs["story_key"] == "KEY-1"
    assert kwargs["dedup_key"] == "story_restarted_from_scratch:KEY-1"


def test_resumed_dispatch_restarts_from_default_branch_when_path_is_empty(
    repos, tmp_path, fresh_setup, dispatch_env
):
    work = fresh_setup
    notices, _ = dispatch_env
    wt = tmp_path / "wt"
    wt.mkdir()

    early = dfw.prepare_worktree(
        "plan", "KEY-1", {"status": "interrupted"}, {}, "agent/none", wt, resuming=True
    )

    assert early is None
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "agent/none"
    assert _git(wt, "rev-parse", "HEAD") == _git(work, "rev-parse", "main")
    assert len(_restart_notices(notices)) == 1


def test_restart_refusal_from_fresh_creation_is_returned_and_not_notified(
    repos, tmp_path, dispatch_env, monkeypatch
):
    refusal = {"ok": False, "error": "git setup failed", "story_key": "KEY-1",
               "branch": "agent/none"}
    monkeypatch.setattr(pdisp, "_create_fresh_worktree", lambda *a, **k: refusal)
    notices, _ = dispatch_env
    wt = tmp_path / "wt"
    story = {"status": "interrupted"}

    early = dfw.prepare_worktree(
        "plan", "KEY-1", story, {}, "agent/none", wt, resuming=True
    )

    assert early == refusal
    assert _restart_notices(notices) == []
    assert story["status"] == "interrupted"


def test_unreachable_origin_refuses_without_creating_a_fresh_worktree(
    repos, tmp_path, dispatch_env, monkeypatch
):
    work, _ = repos
    _git(work, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    created = []
    monkeypatch.setattr(
        pdisp, "_create_fresh_worktree", lambda *a, **k: created.append(a) or None
    )
    notices, _ = dispatch_env
    wt = tmp_path / "wt"

    early = dfw.prepare_worktree(
        "plan", "KEY-1", {"status": "interrupted"}, {}, "agent/none", wt, resuming=True
    )

    assert early["outcome"] == "worktree_restore_failed"
    assert created == []
    assert not wt.exists()
    assert _restart_notices(notices) == []


def test_non_empty_plain_directory_is_left_untouched_and_not_restarted(
    repos, tmp_path, dispatch_env, monkeypatch
):
    created = []
    monkeypatch.setattr(
        pdisp, "_create_fresh_worktree", lambda *a, **k: created.append(a) or None
    )
    monkeypatch.setattr(dfw, "_check_resumed_staleness", lambda *args: None)
    notices, _ = dispatch_env
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "notes.txt").write_text("keep\n")

    early = dfw.prepare_worktree(
        "plan", "KEY-1", {"status": "interrupted"}, {}, "agent/none", wt, resuming=True
    )

    assert early is None
    assert created == []
    assert (wt / "notes.txt").read_text() == "keep\n"
    assert _restart_notices(notices) == []


def test_branch_only_on_origin_is_restored_not_restarted(
    repos, tmp_path, fresh_setup, dispatch_env, monkeypatch
):
    work = fresh_setup
    notices, _ = dispatch_env
    sha = _origin_only_branch(work, "agent/y")
    created = []
    monkeypatch.setattr(
        pdisp, "_create_fresh_worktree", lambda *a, **k: created.append(a) or None
    )
    wt = tmp_path / "wt"

    early = dfw.prepare_worktree(
        "plan", "KEY-1", {"status": "interrupted"}, {}, "agent/y", wt, resuming=True
    )

    assert early is None
    assert created == []
    assert _git(wt, "rev-parse", "HEAD") == sha
    assert _restart_notices(notices) == []


def test_restart_notice_and_log_carry_no_filesystem_path(
    repos, tmp_path, fresh_setup, dispatch_env, caplog
):
    notices, _ = dispatch_env
    wt = tmp_path / "wt"

    with caplog.at_level(logging.INFO, logger="pipeline"):
        dfw.prepare_worktree(
            "plan", "KEY-1", {"status": "interrupted"}, {}, "agent/none", wt,
            resuming=True,
        )

    restarts = _restart_notices(notices)
    assert len(restarts) == 1
    message = restarts[0][0]
    assert "KEY-1" in message
    assert str(tmp_path) not in message
    assert str(wt) not in message
    records = [r for r in caplog.records if r.getMessage() == "story restarted from the default branch"]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.INFO
    assert (record.plan, record.story_key, record.branch) == ("plan", "KEY-1", "agent/none")
    assert str(tmp_path) not in record.getMessage()
