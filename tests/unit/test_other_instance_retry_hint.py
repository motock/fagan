"""A refusal for an agent recorded by another instance says when to call again.

While another instance's lease is not yet judged gone, its recorded agent
counts as running for ``unblock_story`` and ``interrupt_story``. Both refusals
now carry ``retry_after_seconds``: the grace the instance watch uses, after
which the same call succeeds. Refusals for an agent on this instance, or for a
story with no recorded instance, keep their existing reply exactly.

The lease store is the real one with only its ``shared`` answer replaced, so
the watch reads an absent lease for the other instance on its first ask and
judges it not yet dead.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

# Must precede every other ``pipeline`` import: a pre-existing import cycle
# requires ``pipeline.server`` to be imported first.
import pipeline.server  # noqa: F401  - imported first, per the pipeline test convention
from app.identity import LOCAL_OPERATOR
from pipeline import instance as instance_identity
from pipeline import instance_heartbeat, leases, plan_approval
from pipeline import server as service_mod
from pipeline import server_tools_lifecycle as lifecycle
from pipeline.actor import bind_principal

PLAN = "retry-hint"
STORY = "S-1"
THIS = "rth-this-instance"
OTHER = "rth-other-instance"
DEFAULT_GRACE_S = instance_heartbeat.GRACE_FACTOR * instance_heartbeat.DEFAULT_TTL_S

needs_proc = pytest.mark.skipif(
    not os.path.isdir("/proc/self"), reason="cwd probe needs /proc"
)


class _SharedAnswer:
    """The real lease store, with only its ``shared`` answer replaced."""

    def __init__(self, store):
        self._store = store
        self.shared = True

    def __getattr__(self, name):
        return getattr(self._store, name)


@pytest.fixture(autouse=True)
def shared_lease_store(monkeypatch):
    proxy = _SharedAnswer(leases.lease_store())
    monkeypatch.setattr(leases, "lease_store", lambda: proxy)
    monkeypatch.delenv(instance_heartbeat.ENV_VAR, raising=False)
    monkeypatch.setenv(instance_identity.ENV_VAR, THIS)
    instance_identity.reset_for_tests()
    instance_heartbeat.reset_for_tests()
    yield
    instance_heartbeat.reset_for_tests()
    instance_identity.reset_for_tests()


@pytest.fixture
def worktree(tmp_path):
    path = tmp_path / "wt"
    path.mkdir()
    return path


@pytest.fixture
def spawned():
    procs: list[subprocess.Popen] = []
    yield procs
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


@pytest.fixture
def quiet_unblock(monkeypatch):
    monkeypatch.setattr(plan_approval, "approval_enabled", lambda: False)


def _write_manifest(plan_dir, story: dict) -> None:
    import json

    manifest = {"repo_root": "/tmp/repo", "version": 3, "stories": {STORY: story}}
    (plan_dir / f"{PLAN}.manifest.json").write_text(json.dumps(manifest))


def _parked_story(worktree, pid: int, **extra) -> dict:
    story = {
        "summary": "s",
        "status": "parked",
        "worktree": str(worktree),
        "pid": pid,
        "dispatched_at": "2026-01-01T00:00:00+00:00",
        "agent_instructions": "Do the thing.",
        "files": ["a.py"],
        "parked_reason": "x",
    }
    story.update(extra)
    return story


def _spawn_in(cwd, spawned) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], cwd=str(cwd)
    )
    spawned.append(proc)
    return proc


# --- grace_seconds ------------------------------------------------------------


def test_grace_seconds_is_three_times_the_configured_ttl(monkeypatch):
    monkeypatch.setenv(instance_heartbeat.ENV_VAR, "60")
    instance_heartbeat.reset_for_tests()

    assert instance_heartbeat.grace_seconds() == 3 * 60


def test_grace_seconds_falls_back_to_the_default_when_the_watch_cannot_be_built(monkeypatch):
    def _unbuildable():
        raise RuntimeError("lease store unavailable")

    monkeypatch.setattr(instance_heartbeat, "_built", _unbuildable)

    assert instance_heartbeat.grace_seconds() == 90


# --- interrupt_story ----------------------------------------------------------


def test_interrupt_of_a_story_owned_by_another_instance_carries_retry_after(
    plan_dir, worktree, spawned
):
    _write_manifest(
        plan_dir,
        _parked_story(worktree, _spawn_in(worktree, spawned).pid, pid_instance=OTHER),
    )

    with bind_principal(LOCAL_OPERATOR):
        result = service_mod.PipelineService().interrupt_story(PLAN, STORY)

    assert result == {
        "ok": False,
        "error": "Agent is running on another instance; not interrupted",
        "reason": "owned_by_another_instance",
        "retry_after_seconds": DEFAULT_GRACE_S,
    }


# --- unblock_story ------------------------------------------------------------


@needs_proc
def test_unblock_of_a_story_recorded_by_another_instance_carries_reason_and_retry_after(
    plan_dir, worktree, spawned, quiet_unblock
):
    _write_manifest(
        plan_dir,
        _parked_story(worktree, _spawn_in(worktree, spawned).pid, pid_instance=OTHER),
    )

    with bind_principal(LOCAL_OPERATOR):
        result = lifecycle.unblock_story(PLAN, STORY, [], status="interrupted")

    assert result == {
        "ok": False,
        "error": "agent_running",
        "reason": "owned_by_another_instance",
        "retry_after_seconds": DEFAULT_GRACE_S,
    }


@needs_proc
def test_unblock_of_a_story_whose_agent_runs_on_this_instance_keeps_the_two_key_reply(
    plan_dir, worktree, spawned, quiet_unblock
):
    _write_manifest(
        plan_dir,
        _parked_story(worktree, _spawn_in(worktree, spawned).pid, pid_instance=THIS),
    )

    with bind_principal(LOCAL_OPERATOR):
        result = lifecycle.unblock_story(PLAN, STORY, [], status="interrupted")

    assert result == {"ok": False, "error": "agent_running"}


@needs_proc
def test_unblock_of_a_story_with_no_recorded_instance_keeps_the_two_key_reply(
    plan_dir, worktree, spawned, quiet_unblock
):
    _write_manifest(plan_dir, _parked_story(worktree, _spawn_in(worktree, spawned).pid))

    with bind_principal(LOCAL_OPERATOR):
        result = lifecycle.unblock_story(PLAN, STORY, [], status="interrupted")

    assert result == {"ok": False, "error": "agent_running"}
