"""Staged completion callback for local dispatch launches.

A dispatch that is armed (``PIPELINE_SCAN_SIGNALS_AT_SOURCE=1`` with its
prerequisites and a loopback ``PIPELINE_AGENT_CALLBACK_URL``) mints a one-time
token, writes it to an owner-only file and stages it. ``spawn_harness`` then
starts a local agent under the exit wrapper, which reads and removes that file.
The story keeps only the token's SHA-256, attempt and expiry.

``spawn_local`` is patched to a recorder, so no process starts. The file store
and the real plan lock run against a tmp plan dir.
"""

from __future__ import annotations

import hashlib
import json
import logging
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import agent_callback_launch as launch_mod
from pipeline import agent_callback_token as act

# ``pipeline.server`` must be imported before the dispatch modules: a pre-existing
# import cycle requires it.
from pipeline import (
    dispatch_spawn,
    execution,
    host_state,
    server,  # noqa: F401
)
from pipeline import persistence as ppers
from pipeline.actor import current_namespace
from pipeline.dispatch_spawn import _save_launch_record
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_plugin import PluginStore

PLAN = "callback-plan"
STORY = "S1"
ATTEMPT = 2
URL = "http://127.0.0.1:8000/agent-callback/v1/done"
AGENT = ["agent", "run", "--flag"]
WRAPPER = Path(launch_mod.__file__).with_name("agent_exit_wrapper.py")


@pytest.fixture(autouse=True)
def _clean_launch_env(monkeypatch):
    monkeypatch.delenv("PIPELINE_SCAN_SIGNALS_AT_SOURCE", raising=False)
    monkeypatch.delenv("PIPELINE_EVENT_BUS", raising=False)
    monkeypatch.delenv("PIPELINE_ADVANCE_MODE", raising=False)
    monkeypatch.delenv("PIPELINE_AGENT_CALLBACK_URL", raising=False)
    monkeypatch.delenv("PIPELINE_COMMAND_WRAP_PLUGIN", raising=False)
    monkeypatch.delenv("PIPELINE_SANDBOX", raising=False)
    monkeypatch.delenv("PIPELINE_EXEC_DISPATCH", raising=False)
    monkeypatch.setattr(launch_mod, "_warned_invalid_url", False)


@pytest.fixture
def host_root(tmp_path, monkeypatch):
    root = tmp_path / "host"
    monkeypatch.setattr(host_state, "_ROOT", root)
    return root


@pytest.fixture
def armed(host_root, monkeypatch):
    """Prerequisites met and a loopback callback URL: a launch is armed."""
    monkeypatch.setenv("PIPELINE_SCAN_SIGNALS_AT_SOURCE", "1")
    monkeypatch.setenv("PIPELINE_EVENT_BUS", "nats")
    monkeypatch.setenv("PIPELINE_ADVANCE_MODE", "queue")
    monkeypatch.setenv("PIPELINE_AGENT_CALLBACK_URL", URL)
    return host_root


@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    d = tmp_path / "plans"
    d.mkdir()
    monkeypatch.setattr("pipeline.store.PLAN_DIR", d)
    monkeypatch.setattr(ppers, "PLAN_DIR", d)
    return d


@pytest.fixture
def spawn_capture(monkeypatch):
    """Record what ``spawn_local`` would have started, and what env it would have used."""
    captured = []

    def fake_spawn_local(
        cmd, *, cwd, log_path, append, env=None, line_filter=None, _fd_redirect=False
    ):
        captured.append({"cmd": list(cmd), "env": env})
        return SimpleNamespace(pid=4242, model="")

    monkeypatch.setattr(execution, "spawn_local", fake_spawn_local)
    return captured


def _wrap(**overrides):
    options = {"role": "dispatch", "mode": "local", "sandbox": "none", "wrapped": False}
    options.update(overrides)
    return launch_mod.wrap_command(list(AGENT), **options)


# ---------------------------------------------------------------------------
# staged(): when a launch is armed
# ---------------------------------------------------------------------------


def test_staged_is_none_when_the_setting_is_off(host_root, monkeypatch):
    monkeypatch.setenv("PIPELINE_AGENT_CALLBACK_URL", URL)

    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        assert launch is None


def test_staged_is_none_when_the_url_is_unset(armed, monkeypatch):
    monkeypatch.delenv("PIPELINE_AGENT_CALLBACK_URL")

    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        assert launch is None


def test_staged_is_none_for_a_remote_http_url_and_warns_naming_the_variable(
    armed, monkeypatch, caplog
):
    monkeypatch.setenv(
        "PIPELINE_AGENT_CALLBACK_URL", "http://example.com/agent-callback/v1/done"
    )

    with (
        caplog.at_level(logging.WARNING, logger="pipeline.agent_callback_launch"),
        launch_mod.staged(PLAN, STORY, ATTEMPT) as launch,
    ):
        assert launch is None

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "PIPELINE_AGENT_CALLBACK_URL" in warnings[0].getMessage()


def test_invalid_url_warning_is_logged_once_per_process(armed, monkeypatch, caplog):
    monkeypatch.setenv(
        "PIPELINE_AGENT_CALLBACK_URL", "http://example.com/agent-callback/v1/done"
    )

    with caplog.at_level(logging.WARNING, logger="pipeline.agent_callback_launch"):
        with launch_mod.staged(PLAN, STORY, ATTEMPT):
            pass
        with launch_mod.staged(PLAN, STORY, ATTEMPT):
            pass

    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_warning_never_contains_the_callback_url_value(armed, monkeypatch, caplog):
    monkeypatch.setenv("PIPELINE_AGENT_CALLBACK_URL", "https://example.com/secret-path")

    with (
        caplog.at_level(logging.DEBUG, logger="pipeline.agent_callback_launch"),
        launch_mod.staged(PLAN, STORY, ATTEMPT),
    ):
        pass

    assert "example.com" not in caplog.text
    assert "secret-path" not in caplog.text


def test_staged_is_none_for_a_remote_https_url(armed, monkeypatch):
    monkeypatch.setenv(
        "PIPELINE_AGENT_CALLBACK_URL", "https://example.com/agent-callback/v1/done"
    )

    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        assert launch is None


def test_armed_token_file_lives_in_the_agent_callback_directory(armed):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        assert launch.token_file.parent == armed / "agent_callback"


def test_armed_token_directory_is_owner_only(armed):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        assert stat.S_IMODE(launch.token_file.parent.stat().st_mode) == 0o700


def test_armed_token_file_is_owner_read_write_only(armed):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        assert stat.S_IMODE(launch.token_file.stat().st_mode) == 0o600


def test_token_file_holds_the_token_whose_sha256_is_the_record_digest(armed):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        token = launch.token_file.read_text(encoding="ascii")

        assert hashlib.sha256(token.encode()).hexdigest() == launch.record["sha256"]


def test_record_holds_only_digest_attempt_and_expiry(armed):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        assert set(launch.record) == {"sha256", "attempt", "expires_at"}


def test_record_carries_the_attempt(armed):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        assert launch.record["attempt"] == ATTEMPT


def test_token_file_is_removed_on_exit_when_the_launch_was_not_wrapped(armed):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        token_file = launch.token_file

    assert not token_file.exists()


def test_token_file_is_removed_when_the_launch_raises(armed):
    with (
        pytest.raises(RuntimeError, match="spawn failed"),
        launch_mod.staged(PLAN, STORY, ATTEMPT) as launch,
    ):
        token_file = launch.token_file
        raise RuntimeError("spawn failed")

    assert not token_file.exists()


def test_token_file_is_kept_after_a_wrapped_launch_for_the_wrapper_to_read(armed):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        _wrap()
        token_file = launch.token_file

    assert token_file.exists()


def test_staging_is_cleared_on_exit(armed):
    with launch_mod.staged(PLAN, STORY, ATTEMPT):
        pass

    assert _wrap() == AGENT


def test_staged_is_none_when_the_token_directory_cannot_be_created(armed):
    armed.mkdir(parents=True)
    (armed / "agent_callback").write_text("a file, not a directory")

    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        assert launch is None


# ---------------------------------------------------------------------------
# wrap_command()
# ---------------------------------------------------------------------------


def test_wrap_command_starts_the_agent_under_the_exit_wrapper(armed):
    with launch_mod.staged(PLAN, STORY, ATTEMPT):
        argv = _wrap()

    assert argv[:3] == [sys.executable, "-I", str(WRAPPER)]


def test_wrap_command_passes_the_callback_options_and_the_agent_after_the_separator(
    armed,
):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        argv = _wrap()

    assert argv == [
        sys.executable,
        "-I",
        str(WRAPPER),
        "--token-file",
        str(launch.token_file),
        "--url",
        URL,
        "--namespace",
        current_namespace(),
        "--plan",
        PLAN,
        "--story",
        STORY,
        "--attempt",
        str(ATTEMPT),
        "--",
        *AGENT,
    ]


def test_wrap_command_argv_never_contains_the_token(armed):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        argv = _wrap()
        token = launch.token_file.read_text(encoding="ascii")

    assert token not in " ".join(argv)


def test_wrap_command_marks_the_launch_used(armed):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        _wrap()

    assert launch.used is True


@pytest.mark.parametrize(
    "declined",
    [
        {"role": "review"},
        {"mode": "ssh"},
        {"sandbox": "docker"},
        {"wrapped": True},
    ],
    ids=["review-role", "ssh-mode", "docker-sandbox", "tenant-wrapped"],
)
def test_wrap_command_leaves_the_command_unchanged_when_the_launch_is_not_a_local_dispatch(
    armed, declined
):
    with launch_mod.staged(PLAN, STORY, ATTEMPT):
        argv = _wrap(**declined)

    assert argv == AGENT


def test_wrap_command_leaves_the_command_unchanged_when_nothing_is_staged(host_root):
    assert _wrap() == AGENT


# ---------------------------------------------------------------------------
# Integration through execution.spawn_harness
# ---------------------------------------------------------------------------


def test_spawn_harness_launches_the_wrapper_when_staged(armed, spawn_capture, tmp_path):
    with launch_mod.staged(PLAN, STORY, ATTEMPT):
        execution.spawn_harness(
            list(AGENT), cwd=tmp_path, log_path=tmp_path / "agent.log", append=False
        )

    assert spawn_capture[0]["cmd"][:3] == [sys.executable, "-I", str(WRAPPER)]
    assert spawn_capture[0]["cmd"][-len(AGENT) :] == AGENT


def test_spawn_harness_leaves_the_command_unchanged_when_nothing_is_staged(
    armed, spawn_capture, tmp_path
):
    execution.spawn_harness(
        list(AGENT), cwd=tmp_path, log_path=tmp_path / "agent.log", append=False
    )

    assert spawn_capture[0]["cmd"] == AGENT


def test_spawn_harness_child_env_carries_no_token(armed, spawn_capture, tmp_path):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        execution.spawn_harness(
            list(AGENT), cwd=tmp_path, log_path=tmp_path / "agent.log", append=False
        )
        token = launch.token_file.read_text(encoding="ascii")

    assert token not in repr(spawn_capture[0]["env"])


# ---------------------------------------------------------------------------
# Integration through dispatch_spawn.spawn_agent
# ---------------------------------------------------------------------------


class _SpawnThroughHarness:
    """Stands in for the dispatch backend: it launches through the real spawn seam."""

    def dispatch(self, **kwargs):
        return execution.spawn_harness(
            list(AGENT),
            cwd=kwargs["cwd"],
            log_path=kwargs["log_path"],
            append=kwargs["append"],
        )


@pytest.fixture
def dispatch_seams(plan_dir, monkeypatch):
    from app import backend
    from pipeline import event_wiring

    monkeypatch.setattr(
        backend, "get_backend", lambda role, name=None: _SpawnThroughHarness()
    )
    monkeypatch.setattr(
        event_wiring, "get_bus", lambda: SimpleNamespace(publish=lambda event: None)
    )
    return plan_dir


def _write_manifest(plan_dir, story):
    (plan_dir / f"{PLAN}.manifest.json").write_text(
        json.dumps({"stories": {STORY: story}})
    )


def _saved_story(plan_dir):
    manifest = json.loads((plan_dir / f"{PLAN}.manifest.json").read_text())
    return manifest["stories"][STORY]


def _spawn_agent(plan_dir, story, tmp_path):
    worktree = tmp_path / "worktree"
    worktree.mkdir(exist_ok=True)
    log = worktree / "agent.log"
    manifest = {"stories": {STORY: story}}
    _write_manifest(plan_dir, story)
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


def _todo_story(**extra):
    story = {"status": "todo", "summary": "build it", "dispatch_attempts": ATTEMPT}
    story.update(extra)
    return story


def test_spawn_agent_records_the_callback_when_the_launch_was_wrapped(
    dispatch_seams, armed, spawn_capture, tmp_path
):
    _spawn_agent(dispatch_seams, _todo_story(), tmp_path)

    record = _saved_story(dispatch_seams)[act.STORY_FIELD]
    assert set(record) == {"sha256", "attempt", "expires_at"}
    assert record["attempt"] == ATTEMPT


def test_spawn_agent_stores_no_callback_record_when_the_launch_was_not_wrapped(
    dispatch_seams, spawn_capture, tmp_path
):
    _spawn_agent(dispatch_seams, _todo_story(), tmp_path)

    assert act.STORY_FIELD not in _saved_story(dispatch_seams)


def test_spawn_agent_removes_an_older_callback_record_on_an_unwrapped_relaunch(
    dispatch_seams, spawn_capture, tmp_path
):
    older = {
        "sha256": "a" * 64,
        "attempt": ATTEMPT - 1,
        "expires_at": "2026-12-01T00:00:00+00:00",
    }

    _spawn_agent(dispatch_seams, _todo_story(**{act.STORY_FIELD: older}), tmp_path)

    assert act.STORY_FIELD not in _saved_story(dispatch_seams)


# ---------------------------------------------------------------------------
# _save_launch_record: a fresh re-read must not keep an older attempt's record
# ---------------------------------------------------------------------------


def test_launch_record_re_read_drops_a_callback_record_the_launch_did_not_produce():
    store = PluginStore(InMemoryRecordStore())
    stale_record = {
        "sha256": "b" * 64,
        "attempt": ATTEMPT - 1,
        "expires_at": "2026-12-01T00:00:00+00:00",
    }
    store.save_manifest(
        PLAN, {"stories": {STORY: {"status": "todo", act.STORY_FIELD: stale_record}}}
    )
    manifest = store.get_manifest(PLAN)
    store.update_story(PLAN, STORY, {"retry_count": 1})

    _save_launch_record(
        store,
        PLAN,
        STORY,
        manifest,
        {"status": "in_progress", "pid": 4242},
        pid=4242,
    )

    assert act.STORY_FIELD not in store.get_manifest(PLAN)["stories"][STORY]


# ---------------------------------------------------------------------------
# End to end: the minted token is the one consume accepts
# ---------------------------------------------------------------------------


def test_token_minted_at_launch_is_accepted_by_consume_once(armed, plan_dir):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        token = launch.token_file.read_text(encoding="ascii")
        _write_manifest(
            plan_dir, {"status": "in_progress", act.STORY_FIELD: launch.record}
        )

    assert act.consume(PLAN, STORY, ATTEMPT, token) == "accepted"


def test_a_token_from_another_mint_is_refused_by_consume(armed, plan_dir):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        _write_manifest(
            plan_dir, {"status": "in_progress", act.STORY_FIELD: launch.record}
        )
    other_token, _ = act.mint(ATTEMPT, datetime.now(UTC))

    assert act.consume(PLAN, STORY, ATTEMPT, other_token) == "refused"
