"""The rule-proposal batch's worker and its scheduler tick wiring (ADR 0018, decision 7).

A model call has no timeout, so the batch runs in one daemon thread that the
scheduler tick starts and never joins. These tests block the backend on an
Event, bound every wait on an Event, and never sleep. The clock is the module's
monotonic hook, so the hour of pacing is advanced by a fake, not by waiting.
"""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import pipeline.persistence

# pipeline.server is imported first: the pipeline package has a pre-existing
# import cycle that this import order settles (see test_rule_proposal_batch.py).
import pipeline.server  # import-order cycle breaker
from app import backend as backend_mod
from pipeline import (
    audit,
    github_issues_intake,
    gitlab_issues_intake,
    intake_plugins,
    jira_intake,
    repo_instructions_proposals,
    rule_proposal_batch,
    scheduler_tick,
    usage_record,
)
from pipeline import rule_proposal_model as rpm
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_records import DEFAULT_NAMESPACE
from pipeline.testing.store_conformance_rule_learning import make_lesson, make_signal

NS = DEFAULT_NAMESPACE
TEAM = "team-zeta-7"
REPO = "github.com/acme/app"
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
WAIT = 5.0
HOUR = 3600.0


class _BlockingBackend:
    """Signals ``entered`` on the first call and waits on ``release`` before answering."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def complete(self, prompt, *, system, model, max_tokens=None, **_kwargs):
        self.calls += 1
        self.entered.set()
        self.release.wait(WAIT)
        usage_record.record_usage(
            role=rpm.RULE_PROPOSER_ROLE, backend="fake", model=model, input_tokens=1, output_tokens=1
        )
        return ""


@pytest.fixture(autouse=True)
def setting_on(seed_merge_gate):
    seed_merge_gate(rule_proposals_enabled=True)


@pytest.fixture(autouse=True)
def fresh_module_state(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(rule_proposal_batch, "_worker", None)
    monkeypatch.setattr(rule_proposal_batch, "_last_started", None)
    monkeypatch.setattr(rule_proposal_batch, "_stale_logged", False)
    monkeypatch.setattr(rule_proposal_batch, "_worker_started", 0.0)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    now = {"t": 1000.0}
    monkeypatch.setattr(rule_proposal_batch, "_monotonic", lambda: now["t"])
    return now


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> InMemoryRecordStore:
    monkeypatch.setattr(pipeline.persistence, "PLAN_DIR", tmp_path)
    monkeypatch.setattr(audit, "append_host_audit", lambda **kwargs: None)
    memory = InMemoryRecordStore()
    memory.put_manifest(NS, "plan-a", {"plan_name": "plan-a", "epics": []})
    lesson = make_lesson(
        team=TEAM,
        statement="Pin the exit code in every CLI test.",
        repo="",
        created_ts=(NOW - timedelta(days=10)).isoformat(),
    )
    memory.put_lesson(NS, lesson)
    for n in range(3):
        signal = make_signal(
            when=NOW - timedelta(minutes=10 + n),
            team=TEAM,
            repo=REPO,
            plan="plan-a",
            story_key=f"story-{n}",
            originator=("originator-ash-9", "originator-bo-4")[n % 2],
            excerpt=f"EXCERPT-{n}",
        )
        memory.append_correction_signal(NS, signal)
        memory.assign_correction_signal(
            NS, signal["signal_id"], assignment="lesson", lesson_id=lesson["lesson_id"]
        )
    monkeypatch.setattr(rule_proposal_batch, "_server_store", lambda: memory)
    monkeypatch.setattr(rule_proposal_batch, "load_sink", lambda: None)
    return memory


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> _BlockingBackend:
    fake = _BlockingBackend()
    monkeypatch.setattr(backend_mod, "get_backend", lambda role=None, *, name=None: fake)
    return fake


@pytest.fixture
def other_intake_phases_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jira_intake, "run_jira_intake", lambda now: None)
    monkeypatch.setattr(github_issues_intake, "run_github_issues_intake", lambda now: None)
    monkeypatch.setattr(gitlab_issues_intake, "run_gitlab_issues_intake", lambda now: None)
    monkeypatch.setattr(intake_plugins, "run_intake_plugins", lambda now: None)
    monkeypatch.setattr(repo_instructions_proposals, "run", lambda now: None)


def _batch_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == rule_proposal_batch.WORKER_NAME and t.is_alive()]


def test_should_return_from_the_tick_while_the_batch_worker_is_blocked(
    store, backend, other_intake_phases_off
) -> None:
    try:
        scheduler_tick.run_intake_phases()

        worker = rule_proposal_batch._worker
        assert worker is not None
        assert backend.entered.wait(WAIT), "the worker never reached the model call"
        assert worker.is_alive()
        assert len(_batch_threads()) == 1
    finally:
        backend.release.set()
        if rule_proposal_batch._worker is not None:
            rule_proposal_batch._worker.join(WAIT)


def test_should_start_nothing_while_a_previous_worker_is_alive(
    store, backend, clock, other_intake_phases_off
) -> None:
    try:
        assert rule_proposal_batch.start_rule_proposal_batch(NOW.timestamp(), store=store) is True
        assert backend.entered.wait(WAIT)

        clock["t"] += 2 * HOUR
        assert rule_proposal_batch.start_rule_proposal_batch(NOW.timestamp(), store=store) is False

        assert len(_batch_threads()) == 1
        assert backend.calls == 1
    finally:
        backend.release.set()
        rule_proposal_batch._worker.join(WAIT)


def test_should_log_one_warning_per_worker_older_than_an_hour_with_its_age_only(
    store, backend, clock, caplog
) -> None:
    try:
        assert rule_proposal_batch.start_rule_proposal_batch(NOW.timestamp(), store=store) is True
        assert backend.entered.wait(WAIT)

        clock["t"] += 2 * HOUR
        with caplog.at_level(logging.WARNING):
            rule_proposal_batch.start_rule_proposal_batch(NOW.timestamp(), store=store)
            rule_proposal_batch.start_rule_proposal_batch(NOW.timestamp(), store=store)

        stale = [r for r in caplog.records if r.getMessage() == "rule proposal batch worker still running"]
        assert len(stale) == 1
        assert stale[0].age_seconds == 7200
    finally:
        backend.release.set()
        rule_proposal_batch._worker.join(WAIT)


def test_should_start_a_later_worker_once_the_hour_has_passed_and_the_first_has_ended(
    store, backend, clock
) -> None:
    backend.release.set()
    assert rule_proposal_batch.start_rule_proposal_batch(NOW.timestamp(), store=store) is True
    rule_proposal_batch._worker.join(WAIT)
    assert not rule_proposal_batch._worker.is_alive()

    clock["t"] += HOUR - 1
    assert rule_proposal_batch.start_rule_proposal_batch(NOW.timestamp(), store=store) is False

    clock["t"] += 1
    assert rule_proposal_batch.start_rule_proposal_batch(NOW.timestamp(), store=store) is True
    rule_proposal_batch._worker.join(WAIT)


def test_should_log_a_worker_exception_by_type_and_never_raise_out_of_the_thread(
    monkeypatch, caplog
) -> None:
    def boom(now, *, store=None):
        raise RuntimeError("token sk-live-123")

    monkeypatch.setattr(rule_proposal_batch, "run_rule_proposal_batch", boom)

    with caplog.at_level(logging.WARNING):
        assert rule_proposal_batch.start_rule_proposal_batch(NOW.timestamp()) is True
        rule_proposal_batch._worker.join(WAIT)

    failures = [r for r in caplog.records if r.getMessage() == "rule proposal batch worker failed"]
    assert [r.error_type for r in failures] == ["RuntimeError"]
    assert "sk-live-123" not in caplog.text


def test_should_start_at_most_one_batch_per_hour_from_the_tick(
    store, backend, clock, monkeypatch, other_intake_phases_off
) -> None:
    backend.release.set()
    monkeypatch.setattr(rule_proposal_batch, "_server_store", lambda: store)

    scheduler_tick.run_intake_phases()
    rule_proposal_batch._worker.join(WAIT)
    first = rule_proposal_batch._worker

    scheduler_tick.run_intake_phases()

    assert rule_proposal_batch._worker is first


def test_should_keep_the_tick_running_when_the_batch_start_raises(
    monkeypatch, caplog, other_intake_phases_off
) -> None:
    def boom(now):
        raise KeyError("store-secret-name")

    monkeypatch.setattr(rule_proposal_batch, "start_rule_proposal_batch", boom)

    with caplog.at_level(logging.WARNING):
        scheduler_tick.run_intake_phases()

    failures = [r for r in caplog.records if r.getMessage() == "rule proposal batch failed during tick"]
    assert [r.error_type for r in failures] == ["KeyError"]
    assert "store-secret-name" not in caplog.text


def test_should_hand_the_tick_clock_to_the_batch_start(monkeypatch, other_intake_phases_off) -> None:
    seen: list[float] = []
    monkeypatch.setattr(
        rule_proposal_batch, "start_rule_proposal_batch", lambda now: seen.append(now) or False
    )

    scheduler_tick.run_intake_phases()

    assert len(seen) == 1
    assert seen[0] > datetime(2025, 1, 1, tzinfo=UTC).timestamp()


def test_should_run_the_worker_as_the_scheduler_with_a_correlation_id(monkeypatch) -> None:
    # Context variables do not cross into the thread: without an explicit bind the
    # audit events the batch writes would name the local operator, not the scheduler.
    from pipeline.actor import (
        SYSTEM_SCHEDULER,
        current_correlation_id,
        current_principal,
    )

    seen: dict[str, object] = {}
    done = threading.Event()

    def _capture(now, *, store=None):
        seen["principal"] = current_principal()
        seen["correlation_id"] = current_correlation_id()
        done.set()
        return {}

    monkeypatch.setattr(rule_proposal_batch, "run_rule_proposal_batch", _capture)
    try:
        assert rule_proposal_batch.start_rule_proposal_batch(NOW.timestamp(), store=object()) is True
        assert done.wait(WAIT), "the worker never ran the batch"
    finally:
        if rule_proposal_batch._worker is not None:
            rule_proposal_batch._worker.join(WAIT)

    assert seen["principal"] == SYSTEM_SCHEDULER
    assert seen["correlation_id"]
