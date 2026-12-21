"""Tests for the host-local watch list of detached job results (sigsrc-03).

A detached job (review, merge re-verify, detached grade) registers its result
path when it starts. Each scheduler tick then stats only those paths and wakes
the owning plan when a result file appears, instead of reading every manifest.
These tests pin the register/poll contract, the three start-site wirings and
the default-namespace gate on ``watchers.light_pass``.
"""

from __future__ import annotations

import json
import logging
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

# isort: off
# pipeline.server is imported first on purpose: pre-existing import cycle
# (tests/unit/test_triage_cap_silent_skip.py uses the same order).
import pipeline.server  # noqa: F401 - loaded for its import-cycle side effect
from pipeline import host_state
from pipeline import job_watch
import pipeline.review_job as rj
import pipeline.merge_reverify as mr
import pipeline.detached_grade as dg
from pipeline import watchers
from pipeline import scan_cadence
# isort: on

from pipeline.actor import bind_namespace

WATCH_DIR = "job_watch"
T0 = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
MAX_ENTRY_BYTES = 4096


class _Bus:
    def __init__(self) -> None:
        self.published: list[dict] = []

    def publish(self, event: dict) -> None:
        self.published.append(event)


@pytest.fixture
def host(tmp_path, monkeypatch):
    """Isolate the host root under tmp_path, enable the switch, and freeze time."""
    root = tmp_path / "plans"
    monkeypatch.setattr(host_state, "_ROOT", root)
    monkeypatch.setattr(scan_cadence, "signals_at_source_enabled", lambda *a, **k: True)
    monkeypatch.setattr(job_watch, "_now", lambda: T0)
    return root


def _entries(host: Path) -> list[Path]:
    return list((host / WATCH_DIR).glob("*.json"))


def _write_raw(host: Path, name: str, payload: bytes) -> Path:
    directory = host / WATCH_DIR
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(payload)
    return path


def _result_file(tmp_path: Path, name: str = "result.json") -> Path:
    path = tmp_path / name
    path.write_text("{}")
    return path


def _reconciles(bus: _Bus) -> list[dict]:
    return [event for event in bus.published if event["type"] == "reconcile"]


# ---------------------------------------------------------------------------
# register
# ---------------------------------------------------------------------------


def test_register_writes_one_private_entry(host, tmp_path):
    result = tmp_path / "result.json"

    job_watch.register("P", "S-1", str(result))

    entries = _entries(host)
    assert len(entries) == 1
    assert stat.S_IMODE(entries[0].stat().st_mode) == 0o600


def test_register_records_the_plan_story_and_result_path(host, tmp_path):
    result = tmp_path / "result.json"

    job_watch.register("P", "S-1", str(result))

    entry = json.loads(_entries(host)[0].read_text())
    assert entry["plan"] == "P"
    assert entry["story"] == "S-1"
    assert entry["result_path"] == str(result)
    assert entry["namespace"] == "default"
    assert entry["registered_at"] == T0.isoformat()


def test_register_is_a_no_op_when_the_switch_is_off(host, tmp_path, monkeypatch):
    monkeypatch.setattr(scan_cadence, "signals_at_source_enabled", lambda *a, **k: False)

    job_watch.register("P", "S-1", str(tmp_path / "result.json"))

    assert _entries(host) == []


def test_register_refuses_a_traversing_plan_without_raising(host, tmp_path):
    job_watch.register("../x", "S-1", str(tmp_path / "result.json"))

    assert _entries(host) == []


def test_register_refuses_a_relative_result_path_without_raising(host):
    job_watch.register("P", "S-1", "relative/result.json")

    assert _entries(host) == []


def test_register_logs_a_refusal_at_warning_without_the_values(host, caplog):
    with caplog.at_level(logging.WARNING, logger="pipeline.job_watch"):
        job_watch.register("../x", "S-1", "/tmp/result.json")

    records = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(records) == 1
    assert "../x" not in records[0].getMessage()


def test_register_swallows_a_write_failure(host, tmp_path, monkeypatch):
    def _broken_replace(src, dst):
        raise OSError("disk full at /secret/path")

    monkeypatch.setattr(job_watch.os, "replace", _broken_replace)

    job_watch.register("P", "S-1", str(tmp_path / "result.json"))

    assert _entries(host) == []


def test_register_stores_the_bound_namespace(host, tmp_path):
    with bind_namespace("team"):
        job_watch.register("P", "S-1", str(tmp_path / "result.json"))

    assert json.loads(_entries(host)[0].read_text())["namespace"] == "team"


# ---------------------------------------------------------------------------
# poll
# ---------------------------------------------------------------------------


def test_poll_publishes_one_reconcile_when_the_result_exists(host, tmp_path):
    job_watch.register("P", "S-1", str(_result_file(tmp_path)))
    bus = _Bus()

    events = job_watch.poll(bus)

    assert len(events) == 1
    assert events[0]["type"] == "reconcile"
    assert events[0]["plan"] == "P"


def test_poll_names_the_job_result_reason_and_the_story(host, tmp_path):
    job_watch.register("P", "S-1", str(_result_file(tmp_path)))
    bus = _Bus()

    job_watch.poll(bus)

    assert _reconciles(bus)[0]["payload"] == {"reason": "job_result", "stories": ["S-1"]}


def test_poll_deletes_the_entry_after_publishing(host, tmp_path):
    job_watch.register("P", "S-1", str(_result_file(tmp_path)))
    assert len(_entries(host)) == 1

    job_watch.poll(_Bus())

    assert _entries(host) == []


def test_poll_publishes_nothing_while_the_result_is_absent(host, tmp_path):
    job_watch.register("P", "S-1", str(tmp_path / "result.json"))
    assert len(_entries(host)) == 1
    bus = _Bus()

    job_watch.poll(bus)

    assert bus.published == []


def test_poll_keeps_the_entry_while_the_result_is_absent(host, tmp_path):
    job_watch.register("P", "S-1", str(tmp_path / "result.json"))

    job_watch.poll(_Bus())

    assert len(_entries(host)) == 1


def test_poll_does_not_treat_a_directory_at_the_result_path_as_a_result(host, tmp_path):
    result_dir = tmp_path / "result.json"
    result_dir.mkdir()
    job_watch.register("P", "S-1", str(result_dir))
    assert len(_entries(host)) == 1
    bus = _Bus()

    job_watch.poll(bus)

    assert bus.published == []


def test_poll_deletes_a_malformed_entry_and_still_publishes_the_next(host, tmp_path):
    _write_raw(host, "0-broken.json", b"{not json")
    job_watch.register("P", "S-1", str(_result_file(tmp_path)))
    bus = _Bus()

    job_watch.poll(bus)

    assert len(_reconciles(bus)) == 1
    assert _entries(host) == []


def test_poll_deletes_an_oversized_entry_without_publishing(host, tmp_path):
    # Otherwise valid, with a result already present: only the size can refuse it.
    padded = {
        "namespace": "default",
        "plan": "P",
        "story": "S-1",
        "result_path": str(_result_file(tmp_path)),
        "registered_at": T0.isoformat(),
        "pad": "x" * MAX_ENTRY_BYTES,
    }
    _write_raw(host, "big.json", json.dumps(padded).encode())
    bus = _Bus()

    job_watch.poll(bus)

    assert bus.published == []
    assert _entries(host) == []


def test_poll_deletes_an_entry_older_than_24_hours_without_publishing(host, tmp_path, monkeypatch):
    job_watch.register("P", "S-1", str(_result_file(tmp_path)))
    assert len(_entries(host)) == 1
    later = T0 + timedelta(hours=24, seconds=1)
    monkeypatch.setattr(job_watch, "_now", lambda: later)
    bus = _Bus()

    job_watch.poll(bus)

    assert bus.published == []
    assert _entries(host) == []


def test_poll_keeps_an_entry_exactly_24_hours_old(host, tmp_path, monkeypatch):
    job_watch.register("P", "S-1", str(tmp_path / "result.json"))
    monkeypatch.setattr(job_watch, "_now", lambda: T0 + timedelta(hours=24))

    job_watch.poll(_Bus())

    assert len(_entries(host)) == 1


def test_poll_publishes_a_namespaced_entry_under_that_namespace(host, tmp_path):
    with bind_namespace("team"):
        job_watch.register("P", "S-1", str(_result_file(tmp_path)))
    bus = _Bus()

    job_watch.poll(bus)

    assert _reconciles(bus)[0]["namespace"] == "team"


def test_poll_publishes_a_default_entry_with_no_namespace_stamp(host, tmp_path):
    job_watch.register("P", "S-1", str(_result_file(tmp_path)))
    bus = _Bus()

    job_watch.poll(bus)

    assert _reconciles(bus)[0].get("namespace") is None


def test_poll_skips_a_directory_that_was_never_created(host):
    assert job_watch.poll(_Bus()) == []


# ---------------------------------------------------------------------------
# Start-site wiring: each job registers its result path when it starts
# ---------------------------------------------------------------------------


class _Proc:
    pid = 4242


def _stub_popen(monkeypatch, module) -> None:
    monkeypatch.setattr(module.subprocess, "Popen", lambda argv, **kwargs: _Proc())


def test_review_job_start_registers_its_result_path(host, tmp_path, monkeypatch):
    _stub_popen(monkeypatch, rj)

    job = rj.start_review_job("P", "S-1", tmp_path / "state")

    entry = json.loads(_entries(host)[0].read_text())
    assert entry["result_path"] == job["result_path"]
    assert entry["story"] == "S-1"


def test_merge_reverify_start_registers_its_result_path(host, tmp_path, monkeypatch):
    _stub_popen(monkeypatch, mr)
    worktree = tmp_path / "wt"
    worktree.mkdir()

    job = mr.start_merge_reverify("P", "S-1", str(worktree), tmp_path / "state")

    entry = json.loads(_entries(host)[0].read_text())
    assert entry["result_path"] == job["result_path"]
    assert entry["plan"] == "P"


def test_detached_grade_start_registers_its_result_path(host, tmp_path):
    started: list[str] = []

    def _starter(cmd, cwd, env, result_path, log_path):
        started.append(result_path)
        return 4321

    worktree = tmp_path / "wt"
    worktree.mkdir()
    story = {"status": "in_progress"}
    inp = dg._GradeInputs(
        story=story,
        story_key="S-1",
        pid=None,
        worktree=str(worktree),
        manifest={},
        plan_name="P",
        test_cmd=["pytest"],
        test_dir=worktree,
        test_env={},
        exports={"start_detached_grade": _starter},
        probe=lambda pid: False,
        count_live=lambda exclude_plan=None: 0,
        grade_cap=lambda: 4,
        grade_workers=lambda manifest: None,
        xdist_cmd=lambda cmd, workers: cmd,
        write_manifest=lambda plan, manifest: None,
        fresh=lambda *args, **kwargs: {},
        keys_at_entry=frozenset(story),
    )

    dg._grade_start(inp)

    entry = json.loads(_entries(host)[0].read_text())
    assert entry["result_path"] == started[0]
    assert entry["plan"] == "P"


# ---------------------------------------------------------------------------
# light_pass: one host-wide poll, in the default namespace only
# ---------------------------------------------------------------------------


def test_light_pass_includes_the_job_event_in_the_default_namespace(host, tmp_path):
    job_watch.register("P", "S-1", str(_result_file(tmp_path)))
    bus = _Bus()

    events = watchers.light_pass(bus)

    assert [event["payload"]["reason"] for event in events] == ["job_result"]


def test_light_pass_skips_the_job_poll_in_another_namespace(host, tmp_path):
    job_watch.register("P", "S-1", str(_result_file(tmp_path)))
    assert len(_entries(host)) == 1
    bus = _Bus()

    with bind_namespace("team"):
        events = watchers.light_pass(bus)

    assert events == []
