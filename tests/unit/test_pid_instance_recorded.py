"""Every persisted process id is recorded beside the instance that wrote it.

A pid in the manifest names a process only on the instance that wrote it. Each
writer stores this instance's id under a sibling key, and each site that drops
a pid drops that key with it. This file pins the write side only: no reader
changes, and a record written before this change (no instance key) keeps
behaving exactly as it does today.
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import backend
from pipeline import (
    advance,
    advance_ready_dispatch,
    bound_records,
    concurrency,
    dispatch,
    dispatch_lease,
    dispatch_spawn,
    escalation,
    instance,
    pr,
)
from pipeline import detached_grade as dg
from pipeline import merge_reverify as mr
from pipeline import review_job as rj

# ``pipeline.server`` must be imported before the dispatch modules: a pre-existing
# import cycle requires it.
from pipeline import server as p
from pipeline import test_author as ptest_author
from tests.unit._pipeline_mcp_server_test_helpers import (
    _FakeTestAuthorBackend,
    _make_worktree_repo,
)

PLAN = "liveness-plan"
STORY = "S1"
INSTANCE = "ilc02-test-instance"
FALLBACK_MODEL = "gpt-oss-20b-high:latest"
NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
LIVE_EXPIRY = (NOW + timedelta(hours=1)).isoformat()
PID_FIELDS = ("pid", "pid_instance")
GRADE_FIELDS = ("grading_pid", "grading_instance")
LEASE_FIELDS = ("dispatch_lease_expires_at", "dispatch_lease_owner_pid", "dispatch_lease_owner_instance")


@pytest.fixture(autouse=True)
def _pinned_instance(monkeypatch):
    monkeypatch.setenv(instance.ENV_VAR, INSTANCE)
    instance.reset_for_tests()
    yield
    instance.reset_for_tests()


@pytest.fixture
def server_store(plan_dir):
    return p._store


def _exited_pid() -> int:
    """The pid of a child that has been reaped, so the pid names no process."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


class _Proc:
    pid = 4242


def _fake_popen(monkeypatch, module) -> None:
    monkeypatch.setattr(module.subprocess, "Popen", lambda argv, **kwargs: _Proc())


# ---------------------------------------------------------------------------
# Writers: spawn_agent (dispatch launch record)
# ---------------------------------------------------------------------------


class _Handle:
    pid = 4242
    model = None


class _FakeDispatchBackend:
    def dispatch(self, **kwargs):
        return _Handle()


@pytest.fixture
def dispatch_store(plan_dir, monkeypatch):
    from pipeline import event_wiring

    store = p._store
    store.save_manifest(PLAN, {"stories": {STORY: {"status": "todo", "summary": "build it"}}})
    monkeypatch.setattr(backend, "get_backend", lambda role, name=None: _FakeDispatchBackend())
    monkeypatch.setattr(event_wiring, "get_bus", lambda: SimpleNamespace(publish=lambda event: None))
    monkeypatch.setattr(dispatch, "executor_fence", lambda *args, **kwargs: None)
    return store


def _spawn_agent(store, tmp_path):
    manifest = store.get_manifest(PLAN)
    story = manifest["stories"][STORY]
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    log = worktree / "agent.log"
    return dispatch_spawn.spawn_agent(
        PLAN,
        STORY,
        story,
        manifest,
        "agent/S1",
        worktree,
        log,
        "local",
        {"cwd": worktree, "log_path": log, "append": False},
        spec_model="sonnet",
        persona_provenance=None,
        executor_is_resume=False,
    )


def test_spawn_agent_records_this_instance_beside_the_pid(dispatch_store, tmp_path):
    _spawn_agent(dispatch_store, tmp_path)

    saved = dispatch_store.get_manifest(PLAN)["stories"][STORY]
    assert saved["pid"] == 4242
    assert saved["pid_instance"] == INSTANCE


def test_spawn_agent_launch_record_carries_pid_instance_into_the_saved_story(dispatch_store, tmp_path):
    _spawn_agent(dispatch_store, tmp_path)

    saved = dispatch_store.get_manifest(PLAN)["stories"][STORY]
    assert saved["status"] == "in_progress"
    assert saved["pid_instance"] == INSTANCE


# ---------------------------------------------------------------------------
# Writers: test-author phase, merge re-verify job, review job
# ---------------------------------------------------------------------------


def test_start_test_author_phase_records_this_instance_beside_the_pid(monkeypatch, tmp_path):
    monkeypatch.setenv("PIPELINE_BACKEND_TEST_AUTHOR", "mlx")
    _repo, worktree = _make_worktree_repo(tmp_path, "agent/s1")
    monkeypatch.setattr(backend, "get_backend", lambda role, *, name=None: _FakeTestAuthorBackend(pid=4242))
    monkeypatch.setattr(ptest_author, "_notify_user", lambda *args, **kwargs: None)

    phase = ptest_author.start_test_author_phase(
        {"agent_instructions": "Build it."},
        story_key=STORY,
        worktree_path=worktree,
        dispatch_backend="ollama",
        local_model="gpt-oss:20b",
        plan_name=PLAN,
        plan_role_config={"test_author": {"model": "qwen"}},
    )

    assert phase is not None
    assert phase["pid"] == 4242
    assert phase["instance"] == INSTANCE


def test_start_merge_reverify_records_this_instance_beside_the_pid(monkeypatch, tmp_path):
    _fake_popen(monkeypatch, mr)
    worktree = tmp_path / "wt"
    worktree.mkdir()

    job = mr.start_merge_reverify(PLAN, STORY, str(worktree), tmp_path / "state")

    assert job["pid"] == 4242
    assert job["instance"] == INSTANCE


def test_start_review_job_records_this_instance_beside_the_pid(monkeypatch, tmp_path):
    _fake_popen(monkeypatch, rj)

    job = rj.start_review_job(PLAN, STORY, tmp_path)

    assert job["pid"] == 4242
    assert job["instance"] == INSTANCE


# ---------------------------------------------------------------------------
# Writers and clearing: detached grade
# ---------------------------------------------------------------------------


def _patch_grade_io(monkeypatch, tmp_path) -> None:
    state_root = tmp_path / "state"
    monkeypatch.setattr(dg, "build_host_state", lambda: SimpleNamespace(job_state_root=lambda: state_root))
    monkeypatch.setattr(dg, "job_watch", SimpleNamespace(register=lambda *args: None))


def _grade_inputs(story: dict, exports: dict, tmp_path: Path, written: list) -> dg._GradeInputs:
    manifest = {"stories": {STORY: story}}
    return dg._GradeInputs(
        story=story,
        story_key=STORY,
        pid=None,
        worktree=tmp_path,
        manifest=manifest,
        plan_name=PLAN,
        test_cmd=["pytest", "-q"],
        test_dir=str(tmp_path),
        test_env={},
        exports=exports,
        probe=lambda pid: False,
        count_live=lambda exclude_plan=None: 0,
        grade_cap=lambda: 4,
        grade_workers=lambda manifest: None,
        xdist_cmd=lambda cmd, workers: cmd,
        write_manifest=lambda plan_name, manifest: written.append(manifest),
        fresh=lambda plan_name, key, story, manifest, keys, story_at_entry=None: manifest,
        keys_at_entry=frozenset(story),
    )


def test_grade_start_records_this_instance_beside_the_grading_pid(monkeypatch, tmp_path):
    _patch_grade_io(monkeypatch, tmp_path)
    story = {"status": "in_progress"}
    exports = {"start_detached_grade": lambda cmd, cwd, env, result_path, log_path: 5151}
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    early, _ = dg._grade_start(_grade_inputs(story, exports, worktree, []))

    assert early == {"status": "grading", "pid": 5151}
    assert story["grading_pid"] == 5151
    assert story["grading_instance"] == INSTANCE


def test_grade_collect_clears_the_grading_instance_with_the_grading_pid(monkeypatch, tmp_path):
    _patch_grade_io(monkeypatch, tmp_path)
    story = {
        "status": "in_progress",
        "grading_pid": 5151,
        "grading_instance": INSTANCE,
        "grading_started_at": NOW.isoformat(),
        "grading_result_path": str(tmp_path / "result.json"),
    }
    exports = {"collect_detached_grade": lambda pid, path: {"returncode": 0, "stdout": "", "stderr": ""}}

    dg._grade_collect(_grade_inputs(story, exports, tmp_path, []), 5151)

    for field in GRADE_FIELDS:
        assert field not in story


# ---------------------------------------------------------------------------
# Writers and clearing: dispatch lease
# ---------------------------------------------------------------------------


def test_clear_dispatch_lease_removes_the_owner_instance_with_the_owner_pid(server_store):
    server_store.save_manifest(PLAN, {"stories": {STORY: {
        "status": "todo",
        "dispatch_lease_expires_at": LIVE_EXPIRY,
        "dispatch_lease_owner_pid": os.getpid(),
        "dispatch_lease_owner_instance": INSTANCE,
    }}})

    advance_ready_dispatch._clear_dispatch_lease(PLAN, STORY)

    story = server_store.get_manifest(PLAN)["stories"][STORY]
    for field in LEASE_FIELDS:
        assert field not in story


def test_record_dispatch_failure_removes_the_owner_instance_with_the_owner_pid(server_store, monkeypatch):
    monkeypatch.setattr(advance, "_notify_user", lambda *args, **kwargs: None)
    server_store.save_manifest(PLAN, {"stories": {STORY: {
        "status": "todo",
        "dispatch_lease_expires_at": LIVE_EXPIRY,
        "dispatch_lease_owner_pid": os.getpid(),
        "dispatch_lease_owner_instance": INSTANCE,
    }}})
    summary = {"failed": [], "notify": []}

    advance_ready_dispatch._record_dispatch_failure(PLAN, STORY, RuntimeError("boom"), summary)

    story = server_store.get_manifest(PLAN)["stories"][STORY]
    for field in LEASE_FIELDS:
        assert field not in story


def test_claim_dispatch_lease_records_this_instance_beside_the_owner_pid():
    story = {}

    assert dispatch_lease.claim_dispatch_lease(story, now=NOW) is True

    assert story["dispatch_lease_owner_pid"] == os.getpid()
    assert story["dispatch_lease_owner_instance"] == INSTANCE


def test_rejected_claim_on_a_live_lease_leaves_the_owner_instance_unchanged():
    story = {
        "dispatch_lease_expires_at": LIVE_EXPIRY,
        "dispatch_lease_owner_pid": os.getpid(),
        "dispatch_lease_owner_instance": "other-instance",
    }

    assert dispatch_lease.claim_dispatch_lease(story, now=NOW) is False

    assert story["dispatch_lease_owner_instance"] == "other-instance"


def test_claim_with_a_malformed_instance_id_raises_and_leaves_the_lease_unwritten(monkeypatch):
    monkeypatch.setenv(instance.ENV_VAR, "BAD ID!")
    instance.reset_for_tests()
    story = {}

    with pytest.raises(ValueError):
        dispatch_lease.claim_dispatch_lease(story, now=NOW)

    assert story == {}


def test_dispatch_claim_persists_the_owner_instance_in_the_manifest(server_store):
    server_store.save_manifest(PLAN, {"stories": {STORY: {"status": "todo"}}})

    claimed = advance_ready_dispatch._claim_for_dispatch(PLAN, STORY)
    assert claimed is not None
    bound_records.put_manifest(server_store, PLAN, claimed)

    story = server_store.get_manifest(PLAN)["stories"][STORY]
    assert story["dispatch_lease_owner_pid"] == os.getpid()
    assert story["dispatch_lease_owner_instance"] == INSTANCE


# ---------------------------------------------------------------------------
# Clearing: zombie reap, escalation
# ---------------------------------------------------------------------------


def test_zombie_reap_removes_the_pid_instance_with_the_pid(server_store):
    server_store.save_manifest(PLAN, {"stories": {STORY: {
        "status": "in_progress",
        "pid": _exited_pid(),
        "pid_instance": INSTANCE,
    }}})

    assert concurrency._reap_zombie_in_progress_stories() == 1

    story = server_store.get_manifest(PLAN)["stories"][STORY]
    assert story["status"] == "todo"
    for field in PID_FIELDS:
        assert field not in story


class _FakeSubprocess:
    """Stand-in for the git boundary the escalation resets shell out to."""

    def run(self, cmd, **kwargs):
        return None


@pytest.fixture
def escalation_store(plan_dir, monkeypatch):
    monkeypatch.setattr(escalation, "subprocess", _FakeSubprocess())
    monkeypatch.setattr(pr, "_resolve_story_branch", lambda worktree, key: f"agent/{key}")
    return p._store


def _failed_manifest() -> dict:
    return {
        "plan_name": PLAN,
        "repo_root": "",
        "local_model_fallback": FALLBACK_MODEL,
        "stories": {STORY: {
            "id": STORY,
            "status": "failed",
            "backend": "local",
            "model": "qwen",
            "worktree": "",
            "log": "/tmp/agent.log",
            "pid": 4321,
            "pid_instance": INSTANCE,
            "dispatch_attempts": 2,
            "dispatch_error": "boom",
            "agent_instructions": "make the test pass",
        }},
    }


@pytest.mark.parametrize(
    "escalate",
    [
        lambda manifest: escalation._escalate_to_claude(manifest, PLAN, STORY),
        lambda manifest: escalation._escalate_to_local_fallback_model(manifest, PLAN, STORY, FALLBACK_MODEL),
    ],
    ids=["to-claude", "to-fallback-model"],
)
def test_escalation_removes_the_pid_instance_with_the_pid(escalation_store, escalate):
    escalate(_failed_manifest())

    story = escalation_store.get_manifest(PLAN)["stories"][STORY]
    assert story["status"] == "todo"
    for field in PID_FIELDS:
        assert field not in story


# ---------------------------------------------------------------------------
# Manifests written before this change
# ---------------------------------------------------------------------------


def test_manifest_written_before_this_change_loads_and_saves_unchanged(server_store):
    legacy = {"stories": {STORY: {
        "status": "in_progress",
        "pid": 4242,
        "dispatched_at": NOW.isoformat(),
    }}}
    server_store.save_manifest(PLAN, legacy)

    bound_records.put_manifest(server_store, PLAN, server_store.get_manifest(PLAN))

    assert server_store.get_manifest(PLAN)["stories"] == legacy["stories"]


def test_legacy_pid_without_an_instance_is_reaped_as_before(server_store):
    server_store.save_manifest(PLAN, {"stories": {STORY: {
        "status": "in_progress",
        "pid": _exited_pid(),
    }}})

    assert concurrency._reap_zombie_in_progress_stories() == 1

    story = server_store.get_manifest(PLAN)["stories"][STORY]
    assert story["status"] == "todo"
    assert "pid" not in story
