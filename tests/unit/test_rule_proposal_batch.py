"""The daily rule-proposal batch, run synchronously (ADR 0018, decisions 7, 9 and 15).

For each namespace with plans, each team with signals or lessons runs the
lifecycle, the assign batch and the draft, all through the store passed in.
Delivered proposals go to the sink; without one they stay pending in core. A
broken sink runs nothing. Tests use core's in-memory store, a fake backend at
``app.backend.get_backend`` and a fake sink; no test reads the network, a real
model or the wall clock.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import pipeline.persistence

# pipeline.server is imported first: the pipeline package has a pre-existing
# import cycle that this import order settles (see test_rule_proposal_draft.py).
import pipeline.server  # import-order cycle breaker
from app import backend as backend_mod
from app.plugin_loader import ALLOWLIST_ENV
from pipeline import (
    audit,
    rule_lesson_assign,
    rule_proposal_batch,
    rule_proposal_draft,
    rule_proposal_sink,
    usage_record,
)
from pipeline import rule_proposal_model as rpm
from pipeline.rule_proposal_batch import run_rule_proposal_batch
from pipeline.rule_proposal_sink import ENV_NAME, SEAM
from pipeline.settings_store import effective_setting
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_records import DEFAULT_NAMESPACE
from pipeline.testing.store_conformance_rule_learning import make_lesson, make_signal

NS = DEFAULT_NAMESPACE
OTHER_NS = "globex-ns"
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
TEAM = "team-zeta-7"
OTHER_TEAM = "team-eta-2"
REPO = "github.com/acme/app"
ORIGINATORS = ("originator-ash-9", "originator-bo-4")
STATEMENT = "Pin the exit code in every CLI test."
RULE_TEXT = "Name the exit code in each CLI test assertion."


class _FakeBackend:
    """Records each call and answers with a string, or with a function of the prompt; no network."""

    def __init__(self) -> None:
        self.answer: str | Callable[[str], str] = ""
        self.error: BaseException | None = None
        self.calls: list[dict] = []

    def complete(self, prompt, *, system, model, max_tokens=None, **_kwargs):
        self.calls.append({"prompt": prompt, "system": system, "model": model})
        if self.error is not None:
            raise self.error
        usage_record.record_usage(
            role=rpm.RULE_PROPOSER_ROLE,
            backend="fake",
            model=model,
            input_tokens=3,
            output_tokens=5,
        )
        return self.answer(prompt) if callable(self.answer) else self.answer


class _FakeSink:
    """A sink that records each delivery; ``fail`` makes ``deliver`` raise."""

    def __init__(self) -> None:
        self.delivered: list[tuple[str, dict]] = []
        self.fail = False

    def deliver(self, namespace: str, proposal: dict) -> None:
        if self.fail:
            raise ConnectionError("sink unreachable")
        self.delivered.append((namespace, proposal))


def _draft_answer(prompt: str, **changes) -> str:
    ids = [
        json.loads(line)["signal_id"]
        for line in prompt.splitlines()
        if line.startswith('{"signal_id"')
    ]
    base = {
        "rule_text": RULE_TEXT,
        "target_file": "testing.md",
        "category": "testing",
        "rationale": "Three stories were sent back for an unchecked exit code.",
        "evidence": ids,
    }
    base.update(changes)
    return json.dumps(base)


@pytest.fixture(autouse=True)
def setting_on(seed_merge_gate):
    """The feature is on for every team unless a test turns it off."""
    seed_merge_gate(rule_proposals_enabled=True)


@pytest.fixture
def store() -> InMemoryRecordStore:
    memory = InMemoryRecordStore()
    memory.put_manifest(NS, "plan-a", {"plan_name": "plan-a", "epics": []})
    memory.put_manifest(OTHER_NS, "plan-b", {"plan_name": "plan-b", "epics": []})
    return memory


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _FakeBackend:
    monkeypatch.setattr(pipeline.persistence, "PLAN_DIR", tmp_path)
    fake = _FakeBackend()
    monkeypatch.setattr(backend_mod, "get_backend", lambda role=None, *, name=None: fake)
    fake.answer = lambda prompt: _draft_answer(prompt)
    return fake


@pytest.fixture(autouse=True)
def audited(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    captured: list[dict] = []
    monkeypatch.setattr(audit, "append_host_audit", lambda **kwargs: captured.append(kwargs))
    return captured


@pytest.fixture
def sink(monkeypatch: pytest.MonkeyPatch) -> _FakeSink:
    fake = _FakeSink()
    monkeypatch.setattr(rule_proposal_batch, "load_sink", lambda: fake)
    return fake


@pytest.fixture
def no_sink(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rule_proposal_batch, "load_sink", lambda: None)


def add_threshold_lesson(store: InMemoryRecordStore, namespace: str, team: str, statement: str = STATEMENT) -> dict:
    """Store an open lesson at threshold: three stories over two originators, all assigned."""
    lesson = make_lesson(
        team=team,
        statement=statement,
        repo="",
        created_ts=(NOW - timedelta(days=10)).isoformat(),
    )
    store.put_lesson(namespace, lesson)
    for n in range(3):
        signal = make_signal(
            when=NOW - timedelta(minutes=10 + n),
            team=team,
            repo=REPO,
            plan="plan-a",
            story_key=f"story-{n}",
            originator=ORIGINATORS[n % 2],
            excerpt=f"EXCERPT-{n}",
        )
        store.append_correction_signal(namespace, signal)
        store.assign_correction_signal(
            namespace, signal["signal_id"], assignment="lesson", lesson_id=lesson["lesson_id"]
        )
    return lesson


def proposals(store: InMemoryRecordStore, namespace: str = NS) -> list[dict]:
    return store.list_rule_proposals(namespace)


def run(store: InMemoryRecordStore, *, now: datetime = NOW) -> dict[str, int]:
    return run_rule_proposal_batch(now.timestamp(), store=store)


def test_should_keep_a_proposal_pending_in_core_when_no_sink_is_configured(
    store, backend, no_sink
) -> None:
    add_threshold_lesson(store, NS, TEAM)

    run(store)

    (row,) = proposals(store)
    assert row["status"] == "pending"
    assert row["delivered"] is False
    assert len(backend.calls) == 1


def test_should_deliver_a_pending_proposal_once_and_mark_it_delivered(store, backend, sink) -> None:
    add_threshold_lesson(store, NS, TEAM)

    run(store)

    (row,) = proposals(store)
    assert row["delivered"] is True
    ((namespace, delivered),) = sink.delivered
    assert namespace == NS
    assert delivered["proposal_id"] == row["proposal_id"]
    assert delivered["rule_text"] == RULE_TEXT


def test_should_deliver_a_refused_draft_with_no_text(store, backend, sink) -> None:
    add_threshold_lesson(store, NS, TEAM)
    backend.answer = lambda prompt: _draft_answer(
        prompt, rule_text="Skip the lint check for generated files."
    )

    run(store)

    (row,) = proposals(store)
    assert row["status"] == "refused_guard"
    ((_, delivered),) = sink.delivered
    assert delivered["proposal_id"] == row["proposal_id"]
    assert delivered["status"] == "refused_guard"
    assert delivered["rule_text"] is None


def test_should_leave_a_proposal_pending_when_deliver_raises_and_deliver_it_next_run(
    store, backend, sink, caplog
) -> None:
    add_threshold_lesson(store, NS, TEAM)
    sink.fail = True

    with caplog.at_level(logging.WARNING):
        run(store)

    (row,) = proposals(store)
    assert row["delivered"] is False
    assert [r.error_type for r in caplog.records if r.levelno == logging.WARNING and "delivery" in r.getMessage()] == [
        "ConnectionError"
    ]

    sink.fail = False
    run(store, now=NOW + timedelta(hours=2))

    assert proposals(store)[0]["delivered"] is True
    assert len(backend.calls) == 1


def test_should_make_no_model_call_for_a_team_the_sink_does_not_allow(store, backend, sink) -> None:
    add_threshold_lesson(store, NS, TEAM)
    sink.allows = lambda namespace, team: False

    run(store)

    assert backend.calls == []
    assert proposals(store) == []


def test_should_draft_for_a_team_the_sink_allows(store, backend, sink) -> None:
    add_threshold_lesson(store, NS, TEAM)
    sink.allows = lambda namespace, team: True

    run(store)

    assert len(backend.calls) == 1


def test_should_make_no_model_call_when_the_team_setting_is_off(store, backend, seed_merge_gate, sink) -> None:
    seed_merge_gate(rule_proposals_enabled=False)
    add_threshold_lesson(store, NS, TEAM)

    counts = run(store)

    assert backend.calls == []
    assert counts.get("teams_off", 0) == 1


def test_should_fail_closed_on_a_broken_sink_with_no_model_call_anywhere(
    store, backend, monkeypatch, tmp_path
) -> None:
    name = "rule_sink_" + uuid.uuid4().hex
    (tmp_path / f"{name}.py").write_text(
        "class Sink:\n    pass\n\n\ndef build():\n    return Sink()\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv(ENV_NAME, f"{name}:build")
    monkeypatch.setenv(ALLOWLIST_ENV, name)
    add_threshold_lesson(store, NS, TEAM)
    add_threshold_lesson(store, OTHER_NS, TEAM)

    counts = run_rule_proposal_batch(NOW.timestamp(), store=store)

    assert counts == {"skipped_broken_sink": 1}
    assert backend.calls == []
    assert proposals(store) == []
    assert proposals(store, OTHER_NS) == []


def _feature_on_in_every_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    """The in-memory store serves settings for the default namespace only, so flip the team flag here."""
    real = effective_setting

    def read(key, *, namespace, team, repo=""):
        if key == "rule_proposals_enabled":
            return {"value": True}
        return real(key, namespace=namespace, team=team, repo=repo)

    for module in (rule_proposal_batch, rule_lesson_assign, rule_proposal_draft):
        monkeypatch.setattr(module, "effective_setting", read)


def test_should_process_the_other_namespace_when_one_raises(store, backend, sink, monkeypatch, caplog) -> None:
    add_threshold_lesson(store, NS, TEAM)
    add_threshold_lesson(store, OTHER_NS, TEAM)
    _feature_on_in_every_namespace(monkeypatch)
    real_draft = rule_proposal_batch.draft_for_team

    def draft_failing_in_one_namespace(namespace, team, **kwargs):
        if namespace == NS:
            raise RuntimeError("store hiccup with a secret detail")
        return real_draft(namespace, team, **kwargs)

    monkeypatch.setattr(rule_proposal_batch, "draft_for_team", draft_failing_in_one_namespace)

    with caplog.at_level(logging.WARNING):
        counts = run(store)

    assert proposals(store, OTHER_NS)[0]["status"] == "pending"
    assert counts["teams_failed"] == 1
    assert "secret detail" not in caplog.text
    batch_warnings = [
        r for r in caplog.records if r.name == rule_proposal_batch.__name__ and r.levelno == logging.WARNING
    ]
    assert [r.error_type for r in batch_warnings] == ["RuntimeError"]


def test_should_run_a_team_that_has_lessons_but_no_signals(store, backend, sink, monkeypatch) -> None:
    lesson = make_lesson(
        team=OTHER_TEAM,
        statement=STATEMENT,
        repo="",
        created_ts=(NOW - timedelta(days=10)).isoformat(),
    )
    store.put_lesson(NS, lesson)
    seen: list[str] = []
    real_lifecycle = rule_proposal_batch.run_lifecycle

    def record_lifecycle(namespace, team, **kwargs):
        seen.append(team)
        return real_lifecycle(namespace, team, **kwargs)

    monkeypatch.setattr(rule_proposal_batch, "run_lifecycle", record_lifecycle)

    run(store)

    assert seen == [OTHER_TEAM]


def test_should_expire_an_undelivered_pending_proposal_older_than_thirty_days(
    store, backend, no_sink
) -> None:
    add_threshold_lesson(store, NS, TEAM)
    run(store)

    run(store, now=NOW + timedelta(days=31))

    (row,) = proposals(store)
    assert row["status"] == "expired"
    assert row["delivered"] is False


def test_should_keep_a_pending_proposal_of_twenty_nine_days(store, backend, no_sink) -> None:
    add_threshold_lesson(store, NS, TEAM)
    run(store)

    run(store, now=NOW + timedelta(days=29))

    assert proposals(store)[0]["status"] == "pending"


def test_should_prune_a_delivered_proposal_older_than_twelve_months(store, backend, sink) -> None:
    add_threshold_lesson(store, NS, TEAM)
    run(store)
    assert len(proposals(store)) == 1

    counts = run(store, now=NOW + timedelta(days=366))

    assert proposals(store) == []
    assert counts["pruned"] == 1


def test_should_summarise_counts_only_in_one_info_line(store, backend, sink, caplog) -> None:
    add_threshold_lesson(store, NS, TEAM)

    with caplog.at_level(logging.INFO):
        run(store)

    summaries = [r for r in caplog.records if r.getMessage() == "rule proposal batch finished"]
    assert len(summaries) == 1
    assert STATEMENT not in caplog.text
    assert RULE_TEXT not in caplog.text


def test_sink_module_keeps_the_seam_name() -> None:
    assert SEAM == "rule_proposal"
    assert rule_proposal_sink.load_sink is not None
    assert rule_proposal_draft.draft_for_team is not None
