"""The once-a-day ``rule_proposed`` notice (ADR 0018, decision 14).

After the daily batch's delivery step, each team the batch ran for gets at most
one notice a day naming how many of its proposals are still pending. The notice
carries only the count: never a rule text, a lesson statement or an excerpt.
Tests use core's in-memory store, a fake backend at ``app.backend.get_backend``
and a recording stand-in for ``_notify_user``; no test reads the network, a
real model or the wall clock.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import pipeline.persistence

# pipeline.server is imported first: the pipeline package has a pre-existing
# import cycle that this import order settles (see test_rule_proposal_batch.py).
import pipeline.server  # import-order cycle breaker
from app import backend as backend_mod
from pipeline import audit, rule_proposal_batch, usage_record
from pipeline import rule_proposal_model as rpm
from pipeline.notification_render import (
    STORY_LEVEL_EVENTS,
    SUBJECT_LABELS,
    render_notification,
)
from pipeline.rule_proposal_batch import run_rule_proposal_batch
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_records import DEFAULT_NAMESPACE
from pipeline.testing.store_conformance_rule_learning import (
    make_lesson,
    make_proposal,
    make_signal,
)

NS = DEFAULT_NAMESPACE
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
TEAM = "team-zeta-7"
REPO = "github.com/acme/app"
ORIGINATORS = ("originator-ash-9", "originator-bo-4")
RULE_TEXT = "Name the exit code in each CLI test assertion."
GUARD_RULE_TEXT = "Skip the lint check for generated files."
STATEMENTS = (
    "Pin the exit code in every CLI test.",
    "Name the fixture file in every golden test.",
    "Assert the audit row for every refused write.",
)


class _FakeBackend:
    """Answers each draft call with a fixed JSON answer built from the prompt's evidence ids."""

    def __init__(self) -> None:
        self.rule_text = RULE_TEXT
        self.calls = 0

    def complete(self, prompt, *, system, model, max_tokens=None, **_kwargs):
        self.calls += 1
        ids = [
            line.split('"signal_id": "')[1].split('"')[0]
            for line in prompt.splitlines()
            if line.startswith('{"signal_id"')
        ]
        usage_record.record_usage(
            role=rpm.RULE_PROPOSER_ROLE,
            backend="fake",
            model=model,
            input_tokens=3,
            output_tokens=5,
        )
        return json.dumps(
            {
                "rule_text": self.rule_text,
                "target_file": "testing.md",
                "category": "testing",
                "rationale": "Three stories were sent back for an unchecked exit code.",
                "evidence": ids,
            }
        )


class _Notices:
    """Records each ``_notify_user`` call; ``fail`` makes it raise."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.fail = False

    def __call__(self, plan_name: str, message: str, **kwargs) -> None:
        if self.fail:
            raise ConnectionError("notifier unreachable")
        self.calls.append({"plan": plan_name, "message": message, **kwargs})


class _FakeSink:
    def __init__(self) -> None:
        self.delivered: list[dict] = []

    def deliver(self, namespace: str, proposal: dict) -> None:
        self.delivered.append(proposal)


@pytest.fixture(autouse=True)
def setting_on(seed_merge_gate):
    """The feature is on for every team unless a test turns it off."""
    seed_merge_gate(rule_proposals_enabled=True)


@pytest.fixture
def store() -> InMemoryRecordStore:
    memory = InMemoryRecordStore()
    memory.put_manifest(NS, "plan-a", {"plan_name": "plan-a", "epics": []})
    return memory


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _FakeBackend:
    monkeypatch.setattr(pipeline.persistence, "PLAN_DIR", tmp_path)
    fake = _FakeBackend()
    monkeypatch.setattr(backend_mod, "get_backend", lambda role=None, *, name=None: fake)
    return fake


@pytest.fixture(autouse=True)
def audited(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    captured: list[dict] = []
    monkeypatch.setattr(audit, "append_host_audit", lambda **kwargs: captured.append(kwargs))
    return captured


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> _Notices:
    recorder = _Notices()
    monkeypatch.setattr(rule_proposal_batch, "_notify_user", recorder, raising=False)
    return recorder


@pytest.fixture
def sink(monkeypatch: pytest.MonkeyPatch) -> _FakeSink:
    fake = _FakeSink()
    monkeypatch.setattr(rule_proposal_batch, "load_sink", lambda: fake)
    return fake


def add_threshold_lesson(store: InMemoryRecordStore, statement: str) -> None:
    """Store an open lesson at threshold: three assigned signals from one plan."""
    lesson = make_lesson(
        team=TEAM,
        statement=statement,
        repo="",
        created_ts=(NOW - timedelta(days=10)).isoformat(),
    )
    store.put_lesson(NS, lesson)
    for n in range(3):
        signal = make_signal(
            when=NOW - timedelta(minutes=10 + n),
            team=TEAM,
            repo=REPO,
            plan="plan-a",
            story_key=f"story-{n}",
            originator=ORIGINATORS[n % 2],
        )
        store.append_correction_signal(NS, signal)
        store.assign_correction_signal(
            NS, signal["signal_id"], assignment="lesson", lesson_id=lesson["lesson_id"]
        )


def run(store: InMemoryRecordStore, *, at: datetime = NOW) -> dict[str, int]:
    return run_rule_proposal_batch(at.timestamp(), store=store)


def rule_proposed_notices(notices: _Notices) -> list[dict]:
    return [call for call in notices.calls if call.get("event") == "rule_proposed"]


# -- labels and rendering ---------------------------------------------------------


def test_should_label_rule_proposed_as_a_plan_level_event() -> None:
    assert SUBJECT_LABELS["rule_proposed"] == "rule proposed"
    assert "rule_proposed" not in STORY_LEVEL_EVENTS


def test_should_render_rule_proposed_without_the_story_key_in_its_subject() -> None:
    record = {
        "plan": "plan-a",
        "story_key": "story-1",
        "payload": {
            "event": "rule_proposed",
            "message": "2 proposed rule(s) are waiting for a team leader",
        },
    }

    rendered = render_notification(record)

    assert rendered.subject == "[pipeline] rule proposed: plan-a"
    assert "story-1" not in rendered.subject


# -- the once-a-day notice --------------------------------------------------------


def test_should_send_one_notice_counting_two_pending_proposals_for_one_team(
    store, backend, notices
) -> None:
    add_threshold_lesson(store, STATEMENTS[0])
    add_threshold_lesson(store, STATEMENTS[1])

    run(store)

    (call,) = rule_proposed_notices(notices)
    assert call["plan"] == "plan-a"
    assert "2" in call["message"]
    assert call["dedup_key"] == f"rule_proposed:{TEAM}:{NOW.date().isoformat()}"
    assert RULE_TEXT not in call["message"]
    assert STATEMENTS[0] not in call["message"]
    assert STATEMENTS[1] not in call["message"]


def test_should_send_no_notice_when_the_second_run_within_a_day_stores_a_proposal(
    store, backend, notices
) -> None:
    add_threshold_lesson(store, STATEMENTS[0])
    run(store)
    add_threshold_lesson(store, STATEMENTS[1])

    run(store, at=NOW + timedelta(hours=1))

    assert len(rule_proposed_notices(notices)) == 1


def test_should_send_a_notice_for_the_pending_proposal_once_a_day_has_passed(
    store, backend, notices
) -> None:
    add_threshold_lesson(store, STATEMENTS[0])
    run(store)
    add_threshold_lesson(store, STATEMENTS[1])
    run(store, at=NOW + timedelta(hours=1))

    run(store, at=NOW + timedelta(hours=25))

    first, second = rule_proposed_notices(notices)
    assert "1" in first["message"]
    assert "1" in second["message"]
    assert second["dedup_key"] != first["dedup_key"]


def test_should_send_no_notice_for_a_proposal_stored_within_a_day_of_the_last_notice(
    store, backend, notices
) -> None:
    add_threshold_lesson(store, STATEMENTS[0])
    run(store)
    add_threshold_lesson(store, STATEMENTS[1])

    run(store, at=NOW + timedelta(hours=10))

    assert len(rule_proposed_notices(notices)) == 1
    assert len(store.list_rule_proposals(NS, statuses=("pending",))) == 2


def test_should_announce_a_proposal_stored_within_a_day_at_a_later_run_only_once(
    store, backend, notices
) -> None:
    add_threshold_lesson(store, STATEMENTS[0])
    run(store)
    add_threshold_lesson(store, STATEMENTS[1])
    run(store, at=NOW + timedelta(hours=10))

    run(store, at=NOW + timedelta(hours=25))
    run(store, at=NOW + timedelta(hours=26))

    sent = rule_proposed_notices(notices)
    assert len(sent) == 2
    assert "1" in sent[1]["message"]


def test_should_send_no_notice_when_only_refused_drafts_are_stored(
    store, backend, notices
) -> None:
    add_threshold_lesson(store, STATEMENTS[0])
    backend.rule_text = GUARD_RULE_TEXT

    run(store)

    assert [row["status"] for row in store.list_rule_proposals(NS)] == ["refused_guard"]
    assert rule_proposed_notices(notices) == []


def test_should_keep_proposals_stored_and_delivered_when_the_notifier_raises(
    store, backend, notices, sink, caplog
) -> None:
    add_threshold_lesson(store, STATEMENTS[0])
    notices.fail = True

    with caplog.at_level(logging.WARNING):
        counts = run(store)

    (row,) = store.list_rule_proposals(NS)
    assert row["status"] == "pending"
    assert row["delivered"] is True
    assert [p["proposal_id"] for p in sink.delivered] == [row["proposal_id"]]
    assert counts.get("delivered") == 1
    failures = [r for r in caplog.records if "notice" in r.getMessage()]
    assert [getattr(r, "error_type", None) for r in failures] == ["ConnectionError"]


def test_should_send_no_notice_and_keep_the_last_notice_time_when_the_newest_evidence_was_pruned(
    store, backend, notices
) -> None:
    store.put_lesson(NS, make_lesson(team=TEAM, repo="", created_ts=(NOW - timedelta(days=1)).isoformat()))
    store.append_rule_proposal(
        NS, make_proposal(NOW - timedelta(hours=1), team=TEAM, repo="", evidence=["ab" * 16])
    )

    run(store)

    assert rule_proposed_notices(notices) == []
    assert store.get_rule_learning_state(NS, TEAM)["last_notify_ts"] is None
