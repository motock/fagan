"""A launched agent's in_progress record must survive a stale save, or the agent is stopped.

The dispatch writes ``in_progress`` and the pid only after the agent is already
running. A refused save there cannot be reported as an ordinary dispatch
failure, because the story would stay ``todo`` while the agent works. The
record is retried against a fresh read (at most three attempts, applying only
this story's launch fields). If every attempt is refused the agent is stopped
and the refusal is re-raised.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import threading

import pytest

# ``pipeline.server`` must be imported before the dispatch modules: a pre-existing
# import cycle requires it.
from pipeline import server  # noqa: F401
from pipeline.dispatch_spawn import _save_launch_record
from pipeline.manifest_revision import StaleManifestError
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_plugin import PluginStore

PLAN = "launch-plan"
STORY = "S1"
LAUNCH_FIELDS = {"status": "in_progress", "pid": 4242, "dispatched_at": "2026-12-01T00:00:00+00:00"}


@pytest.fixture()
def store():
    store = PluginStore(InMemoryRecordStore())
    store.save_manifest(PLAN, {"stories": {STORY: {"status": "todo", "retry_count": 0}}})
    return store


@pytest.fixture()
def sleeper():
    """A real child process standing in for the launched agent."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield proc
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=5)


def _launch_copy(store):
    """The copy the dispatch holds: loaded before the agent launched."""
    return store.get_manifest(PLAN)


def test_launch_record_is_saved_when_the_copy_is_current(store):
    manifest = _launch_copy(store)

    _save_launch_record(store, PLAN, STORY, manifest, dict(LAUNCH_FIELDS), pid=4242)

    story = store.get_manifest(PLAN)["stories"][STORY]
    assert story["status"] == "in_progress"
    assert story["pid"] == 4242


def test_stale_launch_record_is_reapplied_on_a_fresh_read_and_keeps_the_operator_write(store):
    manifest = _launch_copy(store)
    store.update_story(PLAN, STORY, {"retry_count": 2})

    _save_launch_record(store, PLAN, STORY, manifest, dict(LAUNCH_FIELDS), pid=4242)

    story = store.get_manifest(PLAN)["stories"][STORY]
    assert story["status"] == "in_progress"
    assert story["pid"] == 4242
    assert story["retry_count"] == 2


def test_launch_record_refused_on_every_attempt_stops_the_agent_and_logs_an_error(store, sleeper, caplog):
    manifest = _launch_copy(store)
    held = threading.Event()
    release = threading.Event()

    def hold_the_plan():
        with store.transaction(PLAN) as acquired:
            assert acquired
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold_the_plan)
    holder.start()
    try:
        assert held.wait(10)
        with caplog.at_level(logging.ERROR, logger="pipeline"), pytest.raises(StaleManifestError):
            _save_launch_record(store, PLAN, STORY, manifest, dict(LAUNCH_FIELDS), pid=sleeper.pid)
    finally:
        release.set()
        holder.join(10)

    assert sleeper.wait(timeout=10) is not None, "the launched agent was left running"
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert PLAN in errors[0].getMessage()
    assert STORY in errors[0].getMessage()


def test_launch_record_refused_once_is_not_an_error_and_the_agent_keeps_running(store, sleeper, caplog):
    manifest = _launch_copy(store)
    store.update_story(PLAN, STORY, {"retry_count": 1})

    with caplog.at_level(logging.ERROR, logger="pipeline"):
        _save_launch_record(store, PLAN, STORY, manifest, dict(LAUNCH_FIELDS), pid=sleeper.pid)

    assert sleeper.poll() is None
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]
