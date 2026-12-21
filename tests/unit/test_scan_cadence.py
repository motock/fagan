"""sigsrc-02: the signals-at-source scan cadence.

* ``signals_at_source_enabled`` reads ``PIPELINE_SCAN_SIGNALS_AT_SOURCE`` and
  its two prerequisites, and warns once when the switch is set without them.
* ``build_scan_fn`` returns the full scan unchanged when the switch is off, and
  otherwise runs the light pass each tick and the full scan every 60 seconds.
* ``watchers.publish_requested_wakes`` is the operator-wake block that the
  light pass runs; ``scheduler_scan_namespaces.scan_all_namespaces`` takes a
  ``scan_other`` for the other namespaces.
* ``scheduler_daemon.run_daemon`` wires the cadence into its ``scan_fn``.
"""

from __future__ import annotations

import logging

import pytest

from pipeline import (
    advance_runtime,
    scan_cadence,
    scheduler_daemon,
    scheduler_scan_namespaces,
    wake,
    watchers,
)
from pipeline.actor import current_namespace
from pipeline.advance_runtime import ADVANCE_MODE_ENV
from pipeline.event_wiring import EVENT_BUS_ENV
from pipeline.scheduler_scope import ONLY_VAR, SKIP_VAR

SIGNALS = scan_cadence.SIGNALS_AT_SOURCE_ENV
CADENCE_LOGGER = "pipeline.scan_cadence"
WATCHERS_LOGGER = "pipeline.watchers"


class FakeClock:
    """A monotonic clock the test advances by hand."""

    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeBus:
    """Records the events a scan publishes."""

    def __init__(self):
        self.events = []

    def publish(self, event):
        self.events.append(event)


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    for name in (SIGNALS, EVENT_BUS_ENV, ADVANCE_MODE_ENV, ONLY_VAR, SKIP_VAR):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(scan_cadence, "_warned_missing_prerequisite", False)


def _recording_scans():
    """Return (calls, full_scan, light_scan) where each records its own name."""
    calls = []

    def full_scan():
        calls.append("full")

    def light_scan():
        calls.append("light")

    return calls, full_scan, light_scan


def _nats_and_queue(monkeypatch):
    monkeypatch.setenv(EVENT_BUS_ENV, "nats")
    monkeypatch.setenv(ADVANCE_MODE_ENV, "queue")


def _cadence_warnings(caplog):
    return [
        r for r in caplog.records if r.name == CADENCE_LOGGER and r.levelno == logging.WARNING
    ]


# --------------------------------------------------------------------------- #
# signals_at_source_enabled
# --------------------------------------------------------------------------- #


def test_one_with_nats_bus_and_queue_mode_enables_the_switch(monkeypatch):
    _nats_and_queue(monkeypatch)

    assert scan_cadence.signals_at_source_enabled(environ={SIGNALS: "1"}) is True


def test_one_without_nats_bus_is_disabled_and_warns_naming_event_bus(monkeypatch, caplog):
    monkeypatch.setenv(ADVANCE_MODE_ENV, "queue")

    with caplog.at_level(logging.WARNING, logger=CADENCE_LOGGER):
        enabled = scan_cadence.signals_at_source_enabled(environ={SIGNALS: "1"})

    assert enabled is False
    warnings = _cadence_warnings(caplog)
    assert len(warnings) == 1
    assert SIGNALS in warnings[0].getMessage()
    assert "event_bus" in warnings[0].getMessage()


def test_one_without_queue_mode_is_disabled_and_warns_naming_advance_mode(monkeypatch, caplog):
    monkeypatch.setenv(EVENT_BUS_ENV, "nats")

    with caplog.at_level(logging.WARNING, logger=CADENCE_LOGGER):
        enabled = scan_cadence.signals_at_source_enabled(environ={SIGNALS: "1"})

    assert enabled is False
    warnings = _cadence_warnings(caplog)
    assert len(warnings) == 1
    assert SIGNALS in warnings[0].getMessage()
    assert "advance_mode" in warnings[0].getMessage()


@pytest.mark.parametrize("value", ["true", "0", "", " 2 "])
def test_values_other_than_one_are_disabled_without_a_warning(monkeypatch, caplog, value):
    _nats_and_queue(monkeypatch)

    with caplog.at_level(logging.WARNING, logger=CADENCE_LOGGER):
        enabled = scan_cadence.signals_at_source_enabled(environ={SIGNALS: value})

    assert enabled is False
    assert _cadence_warnings(caplog) == []


def test_invalid_event_bus_value_is_treated_as_not_nats_without_raising(monkeypatch):
    monkeypatch.setenv(EVENT_BUS_ENV, "not-a-bus")
    monkeypatch.setenv(ADVANCE_MODE_ENV, "queue")

    assert scan_cadence.signals_at_source_enabled(environ={SIGNALS: "1"}) is False


# --------------------------------------------------------------------------- #
# build_scan_fn
# --------------------------------------------------------------------------- #


def test_unset_setting_returns_the_full_scan_itself():
    _calls, full_scan, light_scan = _recording_scans()

    assert scan_cadence.build_scan_fn(full_scan, light_scan) is full_scan


def test_first_tick_runs_only_the_full_scan():
    calls, full_scan, light_scan = _recording_scans()
    scan = scan_cadence.build_scan_fn(full_scan, light_scan, enabled=True, clock=FakeClock())

    scan()

    assert calls == ["full"]


def test_tick_59_9_seconds_after_the_full_scan_runs_only_the_light_scan():
    clock = FakeClock()
    calls, full_scan, light_scan = _recording_scans()
    scan = scan_cadence.build_scan_fn(full_scan, light_scan, enabled=True, clock=clock)
    scan()
    clock.now = 59.9
    calls.clear()

    scan()

    assert calls == ["light"]


def test_tick_exactly_60_seconds_after_the_full_scan_runs_the_full_scan():
    clock = FakeClock()
    calls, full_scan, light_scan = _recording_scans()
    scan = scan_cadence.build_scan_fn(full_scan, light_scan, enabled=True, clock=clock)
    scan()
    clock.now = 60.0
    calls.clear()

    scan()

    assert calls == ["full"]


def test_full_scan_tick_logs_one_info_record_with_elapsed_seconds(caplog):
    clock = FakeClock()

    def full_scan():
        clock.now += 2.5

    scan = scan_cadence.build_scan_fn(full_scan, lambda: None, enabled=True, clock=clock)

    with caplog.at_level(logging.INFO, logger=CADENCE_LOGGER):
        scan()

    infos = [r for r in caplog.records if r.name == CADENCE_LOGGER and r.levelno == logging.INFO]
    assert len(infos) == 1
    assert infos[0].elapsed_s == 2.5


def test_raising_full_scan_propagates_and_is_not_retried_on_the_next_tick():
    clock = FakeClock()
    calls = []

    def full_scan():
        calls.append("full")
        raise RuntimeError("boom")

    def light_scan_recording():
        calls.append("light")

    scan = scan_cadence.build_scan_fn(full_scan, light_scan_recording, enabled=True, clock=clock)
    with pytest.raises(RuntimeError, match="boom"):
        scan()
    clock.now = 1.0
    calls.clear()

    scan()

    assert calls == ["light"]


# --------------------------------------------------------------------------- #
# watchers.publish_requested_wakes / light_pass
# --------------------------------------------------------------------------- #


def test_requested_wake_publishes_one_reconcile_event_per_claimed_plan(monkeypatch):
    monkeypatch.setattr(wake, "claim_wakes", lambda: ["p1"])
    bus = FakeBus()

    events = watchers.publish_requested_wakes(bus)

    assert events == bus.events
    assert len(events) == 1
    assert events[0]["type"] == "reconcile"
    assert events[0]["plan"] == "p1"
    assert events[0]["payload"] == {"reason": "requested"}


def test_failing_wake_claim_returns_no_events_and_logs_the_exception_class(monkeypatch, caplog):
    def claim_wakes():
        raise RuntimeError("marker path /secret/location")

    monkeypatch.setattr(wake, "claim_wakes", claim_wakes)
    bus = FakeBus()

    with caplog.at_level(logging.WARNING, logger=WATCHERS_LOGGER):
        events = watchers.publish_requested_wakes(bus)

    assert events == []
    assert bus.events == []
    warnings = [r for r in caplog.records if r.name == WATCHERS_LOGGER]
    assert len(warnings) == 1
    assert "RuntimeError" in warnings[0].getMessage()
    assert "/secret/location" not in warnings[0].getMessage()


# --------------------------------------------------------------------------- #
# scan_all_namespaces(scan_other=...)
# --------------------------------------------------------------------------- #


@pytest.fixture()
def other_namespaces(monkeypatch):
    """Stub the in-scope non-default namespaces the record store would enumerate."""
    monkeypatch.setattr(
        scheduler_scan_namespaces, "_in_scope_others", lambda scope: ["acme/web", "beta/api"]
    )


def test_scan_other_runs_for_each_other_namespace_under_its_binding(other_namespaces):
    other_calls = []

    def scan_other(bus):
        other_calls.append(current_namespace())
        return []

    scheduler_scan_namespaces.scan_all_namespaces(list, FakeBus(), scan_other=scan_other)

    assert other_calls == ["acme/web", "beta/api"]


def test_scan_other_replaces_scan_all_plans_for_other_namespaces(other_namespaces, monkeypatch):
    plan_scans = []
    monkeypatch.setattr(watchers, "scan_all_plans", lambda bus: plan_scans.append(bus) or [])

    scheduler_scan_namespaces.scan_all_namespaces(list, FakeBus(), scan_other=lambda bus: [])

    assert plan_scans == []


# --------------------------------------------------------------------------- #
# scheduler_daemon.run_daemon wiring
# --------------------------------------------------------------------------- #


@pytest.fixture()
def cadence_daemon_env(tmp_path, monkeypatch):
    """Patch the collaborators run_daemon() wires up, mirroring test_scheduler_daemon.py."""
    instances = []

    class _Daemon:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            instances.append(self)

        def run_forever(self, stop_event):
            return None

    monkeypatch.setenv("PIPELINE_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(scheduler_daemon, "SchedulerDaemon", _Daemon)
    sentinel_bus = object()
    monkeypatch.setattr(scheduler_daemon, "build_bus", lambda: sentinel_bus)

    scan_all_plans_calls = []
    monkeypatch.setattr(
        scheduler_daemon, "scan_all_plans", lambda bus: scan_all_plans_calls.append(bus)
    )
    # Queue mode would start advance workers on the bus; the cadence is what is under test.
    monkeypatch.setattr(advance_runtime, "build_runtime", lambda bus, reconcile: (lambda: None, lambda: None))
    monkeypatch.delenv("PIPELINE_SCHEDULER_INTERVAL_S", raising=False)
    monkeypatch.delenv("PIPELINE_SCHEDULER_HEALTH_PATH", raising=False)

    return {
        "instances": instances,
        "sentinel_bus": sentinel_bus,
        "scan_all_plans_calls": scan_all_plans_calls,
    }


def _daemon_scan_fn(env):
    assert scheduler_daemon.run_daemon() == 0
    return env["instances"][0].kwargs["scan_fn"]


def test_cadence_enabled_first_tick_runs_the_full_scan(cadence_daemon_env, monkeypatch):
    _nats_and_queue(monkeypatch)
    monkeypatch.setenv(SIGNALS, "1")
    scan_fn = _daemon_scan_fn(cadence_daemon_env)

    scan_fn()

    assert cadence_daemon_env["scan_all_plans_calls"] == [cadence_daemon_env["sentinel_bus"]]


def test_cadence_enabled_next_tick_runs_only_the_light_pass(cadence_daemon_env, monkeypatch):
    _nats_and_queue(monkeypatch)
    monkeypatch.setenv(SIGNALS, "1")
    light_calls = []
    real_light_pass = watchers.light_pass

    def spy_light_pass(bus):
        light_calls.append(bus)
        return real_light_pass(bus)

    monkeypatch.setattr(watchers, "light_pass", spy_light_pass)
    scan_fn = _daemon_scan_fn(cadence_daemon_env)
    scan_fn()

    scan_fn()

    assert light_calls == [cadence_daemon_env["sentinel_bus"]]
    assert len(cadence_daemon_env["scan_all_plans_calls"]) == 1


def test_cadence_disabled_runs_scan_all_plans_on_every_tick(cadence_daemon_env):
    scan_fn = _daemon_scan_fn(cadence_daemon_env)

    scan_fn()
    scan_fn()

    assert cadence_daemon_env["scan_all_plans_calls"] == [
        cadence_daemon_env["sentinel_bus"],
        cadence_daemon_env["sentinel_bus"],
    ]
