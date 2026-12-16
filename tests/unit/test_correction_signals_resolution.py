"""A human resolution becomes a correction signal (ADR 0018, decision 2 rows 2 and 3, decision 6).

A resolution with a non-empty rationale is a ``human_guidance`` signal. A
resolution whose human action disagrees with the overlord's ruling is an
``overturned_ruling`` signal. Both come from the resolution record, and an
inferred backfill resolution is never a signal. Only the store, the team's
setting and the capture seam are stubbed; the resolution writer is real.
"""

from __future__ import annotations

import pytest

import pipeline.server  # noqa: F401  (pre-existing import cycle: load server first)
from pipeline import correction_signals, decision_log
from pipeline import triage_outcomes as to
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_records import DEFAULT_NAMESPACE

NS = DEFAULT_NAMESPACE
PLAN = "resolution-signal-plan"
STORY = "story-1"
DECIDED = "2026-12-10T10:00:00+00:00"
PARK = "park_for_human"
MANIFEST = {
    "team": "acme",
    "repo_url": "https://github.com/acme/widgets.git",
    "stories": {STORY: {"status": "parked"}},
}


class _Store(InMemoryRecordStore):
    """The in-memory store, exposed the way the server's store exposes its record view."""

    def records(self):
        return self


@pytest.fixture
def store(seed_merge_gate, monkeypatch):
    """Signals go to an in-memory store through the capture seam; the decisions stay on the real one."""
    memory = _Store()
    monkeypatch.setattr(correction_signals, "_server_store", lambda: memory)
    memory.put_manifest(NS, PLAN, MANIFEST)
    return memory


@pytest.fixture
def feature_on(store, seed_merge_gate):
    seed_merge_gate(rule_proposals_enabled=True)


def _seed_ruling() -> None:
    decision_log.append_decision(PLAN, {
        "question": "failure triage",
        "story_key": STORY,
        "action": PARK,
        "park_class": "rework",
        "decided_by": "overlord-triage",
        "decided_at": DECIDED,
    })


def _signals(memory: _Store) -> list[dict]:
    return list(memory.list_correction_signals(NS))


def _resolutions() -> list[dict]:
    return [r for r in decision_log.read_decisions(PLAN) if r.get("question") == "human resolution"]


def test_rationale_with_agreeing_action_records_one_human_guidance_signal(
    store, feature_on
) -> None:
    _seed_ruling()

    to.record_human_resolution(
        PLAN, STORY, human_action="park", new_status="parked", principal="op",
        rationale="use the fixture factory", files_added=("tests/a.py",),
    )

    signals = _signals(store)
    assert len(signals) == 1
    assert signals[0]["source"] == "human_guidance"
    assert signals[0]["originator"] == "op"
    assert signals[0]["excerpt"] == "use the fixture factory"
    assert signals[0]["files"] == ["tests/a.py"]
    assert signals[0]["ruling_ref"] == DECIDED


def test_disagreeing_action_without_rationale_records_one_overturned_ruling_signal(
    store, feature_on
) -> None:
    _seed_ruling()

    to.record_human_resolution(
        PLAN, STORY, human_action="retry", new_status="in_progress", principal="op",
    )

    signals = _signals(store)
    assert len(signals) == 1
    assert signals[0]["source"] == "overturned_ruling"
    assert signals[0]["originator"] == "op"
    assert signals[0]["excerpt"] == f"overlord ruled {PARK}; person chose retry"
    assert signals[0]["ruling_ref"] == DECIDED


def test_disagreeing_action_with_rationale_records_two_signals(store, feature_on) -> None:
    _seed_ruling()

    to.record_human_resolution(
        PLAN, STORY, human_action="retry", new_status="in_progress", principal="op",
        rationale="the lint job was flaky",
    )

    signals = _signals(store)
    assert sorted(signal["source"] for signal in signals) == ["human_guidance", "overturned_ruling"]
    overturned = next(s for s in signals if s["source"] == "overturned_ruling")
    assert overturned["excerpt"] == (
        f"overlord ruled {PARK}; person chose retry\nthe lint job was flaky"
    )
    assert all(signal["ruling_ref"] == DECIDED for signal in signals)


def test_rationale_without_ruling_records_guidance_with_no_ruling_ref(store, feature_on) -> None:
    to.record_human_resolution(
        PLAN, STORY, human_action="retry", new_status="in_progress", principal="op",
        rationale="check the cache first",
    )

    signals = _signals(store)
    assert len(signals) == 1
    assert signals[0]["source"] == "human_guidance"
    assert signals[0]["ruling_ref"] is None


def test_inferred_backfill_resolution_records_no_signal(store, feature_on) -> None:
    _seed_ruling()

    to.record_human_resolution(
        PLAN, STORY, human_action="retry", new_status="in_progress", principal="op",
        inferred=True, source="backfill", rationale="x",
    )

    assert _signals(store) == []
    assert len(_resolutions()) == 1


def test_agreeing_action_without_rationale_records_no_signal(store, feature_on) -> None:
    _seed_ruling()

    to.record_human_resolution(
        PLAN, STORY, human_action="park", new_status="parked", principal="op",
    )

    assert _signals(store) == []


def test_no_ruling_and_no_rationale_records_no_signal(store, feature_on) -> None:
    to.record_human_resolution(
        PLAN, STORY, human_action="retry", new_status="in_progress", principal="op",
    )

    assert _signals(store) == []


def test_setting_off_records_no_signal_and_returns_the_same_record(store, monkeypatch) -> None:
    _seed_ruling()
    monkeypatch.setattr(
        correction_signals, "capture_resolution", lambda plan_name, record: None, raising=False
    )
    baseline = to.record_human_resolution(
        PLAN, STORY, human_action="retry", new_status="in_progress", principal="op",
        rationale="use the fixture factory",
    )

    captured = to.record_human_resolution(
        PLAN, STORY, human_action="retry", new_status="in_progress", principal="op",
        rationale="use the fixture factory",
    )

    assert _signals(store) == []
    assert {k: v for k, v in captured.items() if k != "decided_at"} == {
        k: v for k, v in baseline.items() if k != "decided_at"
    }


def test_capture_raising_still_returns_the_record_and_appends_the_decision(
    store, feature_on, monkeypatch
) -> None:
    _seed_ruling()

    def _boom(*args, **kwargs):
        raise RuntimeError("signal store unavailable")

    monkeypatch.setattr(correction_signals, "capture_signal", _boom)

    record = to.record_human_resolution(
        PLAN, STORY, human_action="retry", new_status="in_progress", principal="op",
        rationale="use the fixture factory",
    )

    assert record["human_action"] == "retry"
    assert record["ruling_ref"] == DECIDED
    assert _resolutions() == [record]
