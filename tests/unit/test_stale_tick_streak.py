"""A plan whose ticks keep abandoned on a stale save is announced and slowed.

The clock is faked by replacing ``time.monotonic``, so no test sleeps. The
notifier and the wake writer are replaced at their call sites in
``pipeline.advance`` and ``pipeline.persistence``. Each test uses its own plan
name, so the in-process streak state cannot leak between tests.
"""

from __future__ import annotations

import importlib
import time
import uuid

import pytest

# ``pipeline.server`` must be imported before the advance modules: a pre-existing
# import cycle requires it.
from pipeline import advance, config, persistence
from pipeline.actor import bind_namespace
from pipeline.manifest_revision import StaleManifestError
from pipeline.notification_render import render_notification
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_plugin import PluginStore

STORY = "S1"
LIVELOCK_EVENT = "tick_livelock"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(time, "monotonic", fake)
    return fake


@pytest.fixture()
def plan():
    return f"tick-{uuid.uuid4().hex[:10]}"


@pytest.fixture()
def notices(monkeypatch):
    recorded: list[dict] = []

    def fake_notify(plan_name, message, **kwargs):
        recorded.append({"plan": plan_name, "message": message, **kwargs})

    monkeypatch.setattr(persistence, "_notify_user", fake_notify)
    return recorded


@pytest.fixture()
def wakes(monkeypatch):
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(advance, "request_wake", lambda plan_name, reason: recorded.append((plan_name, reason)))
    return recorded


@pytest.fixture()
def reload_config(monkeypatch):
    """Re-read ``pipeline.config`` after a test sets a streak setting in the env."""
    yield
    monkeypatch.undo()
    importlib.reload(config)


def _abandon(plan_name, loaded=48, stored=49):
    advance._abandon_stale_tick(plan_name, StaleManifestError(plan_name, loaded, stored))


def _abandon_times(plan_name, times):
    for _ in range(times):
        _abandon(plan_name)


def _livelock(notices):
    return [n for n in notices if n.get("event") == LIVELOCK_EVENT]


# --- threshold -------------------------------------------------------------


def test_nineteen_consecutive_abandons_send_no_notification(plan, notices, wakes):
    _abandon_times(plan, 19)

    assert _livelock(notices) == []


def test_nineteen_consecutive_abandons_each_request_a_wake(plan, notices, wakes):
    _abandon_times(plan, 19)

    assert wakes == [(plan, "manifest changed during tick")] * 19


def test_twentieth_abandon_sends_exactly_one_tick_livelock_warning(plan, notices, wakes):
    _abandon_times(plan, 20)

    livelock = _livelock(notices)
    assert len(livelock) == 1
    assert livelock[0]["severity"] == "warning"


def test_livelock_warning_uses_the_per_plan_dedup_key(plan, notices, wakes):
    _abandon_times(plan, 20)

    assert _livelock(notices)[0]["dedup_key"] == f"tick_livelock:{plan}"


def test_livelock_warning_names_plan_count_and_both_revisions(plan, notices, wakes):
    _abandon_times(plan, 19)
    _abandon(plan, loaded=48, stored=49)

    assert _livelock(notices)[0]["message"] == (
        f"plan {plan} abandoned 20 ticks in a row (loaded revision 48, stored revision 49); "
        "a save inside the tick is stale. Automatic retries are slowed until a tick completes."
    )


def test_livelock_warning_contains_no_manifest_content(plan, notices, wakes):
    store = PluginStore(InMemoryRecordStore())
    store.save_manifest(plan, {"stories": {STORY: {"status": "todo", "summary": "SECRET-BRIEF-TEXT"}}})

    _abandon_times(plan, 20)

    assert "SECRET-BRIEF-TEXT" not in _livelock(notices)[0]["message"]


def test_only_the_twentieth_abandon_sends_the_warning_not_later_ones(plan, notices, wakes):
    _abandon_times(plan, 25)

    assert len(_livelock(notices)) == 1


# --- backoff ---------------------------------------------------------------


def test_abandons_21_to_40_in_the_backoff_period_send_no_further_notification(plan, notices, wakes, clock):
    _abandon_times(plan, 20)
    clock.now += 1
    _abandon_times(plan, 20)

    assert len(_livelock(notices)) == 1


def test_abandons_21_to_40_in_the_backoff_period_request_no_wake(plan, notices, wakes, clock):
    _abandon_times(plan, 20)
    wakes.clear()
    clock.now += 1
    _abandon_times(plan, 20)

    assert wakes == []


def test_first_abandon_after_the_backoff_period_requests_a_wake(plan, notices, wakes, clock):
    _abandon_times(plan, 20)
    wakes.clear()
    clock.now += 60
    _abandon(plan)

    assert wakes == [(plan, "manifest changed during tick")]


# --- reset -----------------------------------------------------------------


def _completed_tick(monkeypatch, plan):
    for sweep in ("run_triage_sweep", "run_park_options_sweep", "run_wedge_scan", "run_stall_scan"):
        monkeypatch.setattr(advance, sweep, lambda plan_name: None)
    monkeypatch.setattr(advance, "_impl_ref", lambda plan_name: {"ok": True})
    return advance._advance_pipeline_locked(plan)


def test_completed_tick_resets_the_streak_so_the_next_abandon_wakes_at_once(plan, notices, wakes, clock, monkeypatch):
    _abandon_times(plan, 19)
    _completed_tick(monkeypatch, plan)
    wakes.clear()
    _abandon(plan)

    assert wakes == [(plan, "manifest changed during tick")]


def test_a_new_streak_after_a_completed_tick_can_notify_again(plan, notices, wakes, clock, monkeypatch):
    _abandon_times(plan, 20)
    _completed_tick(monkeypatch, plan)
    _abandon_times(plan, 19)

    assert len(_livelock(notices)) == 1
    _abandon(plan)
    assert len(_livelock(notices)) == 2


# --- separation ------------------------------------------------------------


def test_two_plans_keep_separate_streaks(plan, notices, wakes):
    other = f"{plan}-other"
    _abandon_times(plan, 19)
    _abandon_times(other, 1)
    _abandon(plan)

    assert [n["plan"] for n in _livelock(notices)] == [plan]


def test_the_same_plan_in_two_namespaces_keeps_separate_streaks(plan, notices, wakes):
    with bind_namespace("acme/payments"):
        _abandon_times(plan, 19)
    with bind_namespace("acme/search"):
        _abandon_times(plan, 19)

    assert _livelock(notices) == []


# --- settings --------------------------------------------------------------


@pytest.mark.parametrize("value", ["abc", "0", "-5"])
def test_malformed_zero_or_negative_notify_after_falls_back_to_twenty(
    value, plan, notices, wakes, monkeypatch, reload_config
):
    monkeypatch.setenv("PIPELINE_STALE_TICK_NOTIFY_AFTER", value)
    importlib.reload(config)

    _abandon_times(plan, 19)
    assert _livelock(notices) == []
    _abandon(plan)
    assert len(_livelock(notices)) == 1


@pytest.mark.parametrize("value", ["abc", "0", "-5"])
def test_malformed_zero_or_negative_backoff_falls_back_to_sixty_seconds(
    value, plan, notices, wakes, clock, monkeypatch, reload_config
):
    monkeypatch.setenv("PIPELINE_STALE_TICK_BACKOFF_SECONDS", value)
    importlib.reload(config)

    _abandon_times(plan, 20)
    wakes.clear()
    clock.now += 59
    _abandon(plan)
    assert wakes == []
    clock.now += 1
    _abandon(plan)
    assert wakes == [(plan, "manifest changed during tick")]


# --- registry --------------------------------------------------------------


def test_tick_livelock_renders_a_plan_level_subject():
    record = {"plan": "P", "payload": {"event": LIVELOCK_EVENT, "message": "x"}}

    assert render_notification(record).subject == "[pipeline] tick livelock: P"
