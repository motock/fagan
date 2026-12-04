"""The scheduler publishes pr_open, story_done and parked when a story reaches them.

The GitHub Issues and Jira syncs subscribe to these three event types, but
nothing published them until the scan did: a plan's checklist and sub-tasks
stayed where the last dispatch left them. ``scan_all_plans`` now compares each
plan's statuses with the previous pass and publishes one event per story that
changed into one of the three statuses.

The store is a stub: manifests live in a dict keyed by namespace and plan name,
and each read returns a copy, as a real store would. The bus records publishes.
"""

from __future__ import annotations

import copy
import logging

import pytest

import pipeline.server  # noqa: F401 - breaks a pre-existing import cycle
from pipeline import manifest_source, watchers
from pipeline.actor import bind_namespace, current_namespace
from pipeline.store_records import DEFAULT_NAMESPACE

LIFECYCLE_TYPES = {"pr_open", "story_done", "parked"}


class RecordingBus:
    def __init__(self) -> None:
        self.published: list[dict] = []

    def publish(self, event: dict) -> None:
        self.published.append(event)

    def lifecycle(self) -> list[dict]:
        return [event for event in self.published if event["type"] in LIFECYCLE_TYPES]


class StubStore:
    """Manifests keyed by ``(namespace, plan name)``; reads return copies."""

    def __init__(self) -> None:
        self.manifests: dict[tuple[str, str], dict] = {}

    def put(self, plan: str, manifest: dict, namespace: str = DEFAULT_NAMESPACE) -> None:
        self.manifests[(namespace, plan)] = copy.deepcopy(manifest)

    def set_status(self, plan: str, story_key: str, status: str, namespace: str = DEFAULT_NAMESPACE) -> None:
        self.manifests[(namespace, plan)]["stories"][story_key]["status"] = status


@pytest.fixture()
def store(monkeypatch, tmp_path) -> StubStore:
    stub = StubStore()

    def read_plan_names(*, fallback_on_error, plans_root=None):
        namespace = current_namespace()
        return sorted(plan for ns, plan in stub.manifests if ns == namespace)

    def read_plan_manifest(plan_name, *, fallback_on_error, plans_root=None):
        manifest = stub.manifests.get((current_namespace(), plan_name))
        return copy.deepcopy(manifest) if manifest is not None else None

    monkeypatch.setattr(manifest_source, "read_plan_names", read_plan_names)
    monkeypatch.setattr(manifest_source, "read_plan_manifest", read_plan_manifest)
    monkeypatch.setenv("PIPELINE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(watchers, "_PREVIOUS_STATUS", {})
    return stub


def _plan(**stories: str) -> dict:
    return {"stories": {key: {"status": status} for key, status in stories.items()}}


def _scan(bus: RecordingBus) -> list[dict]:
    return watchers.scan_all_plans(bus)


# ---------------------------------------------------------------------------
# One event per transition into pr_open, done or parked
# ---------------------------------------------------------------------------


def test_in_progress_to_pr_open_publishes_one_pr_open_event(store):
    store.put("alpha", _plan(S1="in_progress"))
    bus = RecordingBus()
    _scan(bus)

    store.set_status("alpha", "S1", "pr_open")
    _scan(bus)

    assert [(e["type"], e["story_key"], e["payload"]) for e in bus.lifecycle()] == [
        ("pr_open", "S1", {"previous_status": "in_progress"}),
    ]


def test_pr_open_to_done_publishes_one_story_done_event(store):
    store.put("alpha", _plan(S1="pr_open"))
    bus = RecordingBus()
    _scan(bus)

    store.set_status("alpha", "S1", "done")
    _scan(bus)

    assert [(e["type"], e["story_key"], e["payload"]) for e in bus.lifecycle()] == [
        ("story_done", "S1", {"previous_status": "pr_open"}),
    ]


def test_in_progress_to_parked_publishes_one_parked_event(store):
    store.put("alpha", _plan(S1="in_progress"))
    bus = RecordingBus()
    _scan(bus)

    store.set_status("alpha", "S1", "parked")
    _scan(bus)

    assert [(e["type"], e["story_key"], e["payload"]) for e in bus.lifecycle()] == [
        ("parked", "S1", {"previous_status": "in_progress"}),
    ]


def test_lifecycle_event_is_published_on_the_bus_and_returned_by_the_scan(store):
    store.put("alpha", _plan(S1="in_progress"))
    bus = RecordingBus()
    _scan(bus)

    store.set_status("alpha", "S1", "pr_open")
    returned = _scan(bus)

    assert [e["type"] for e in returned] == ["pr_open"]
    assert [e["type"] for e in bus.lifecycle()] == ["pr_open"]


# ---------------------------------------------------------------------------
# Negative cases: no change, first sight, paused, other statuses
# ---------------------------------------------------------------------------


def test_unchanged_status_publishes_nothing_on_the_next_pass(store):
    store.put("alpha", _plan(S1="in_progress"))
    bus = RecordingBus()
    _scan(bus)
    store.set_status("alpha", "S1", "pr_open")
    _scan(bus)
    published_before = len(bus.lifecycle())

    _scan(bus)

    assert len(bus.lifecycle()) == published_before


def test_first_pass_over_a_plan_publishes_none_of_the_three(store):
    store.put(
        "alpha",
        _plan(S1="pr_open", S2="done", S3="parked"),
    )
    bus = RecordingBus()

    _scan(bus)

    assert bus.lifecycle() == []


def test_paused_plan_publishes_nothing(store):
    store.put("alpha", _plan(S1="in_progress"))
    bus = RecordingBus()
    _scan(bus)

    store.put("alpha", {**_plan(S1="pr_open"), "paused": True})
    _scan(bus)

    assert bus.lifecycle() == []


def test_change_to_a_status_outside_the_three_publishes_none(store):
    store.put("alpha", _plan(S1="todo"))
    bus = RecordingBus()
    _scan(bus)

    store.set_status("alpha", "S1", "in_progress")
    _scan(bus)

    assert bus.lifecycle() == []


# ---------------------------------------------------------------------------
# Several stories in one pass
# ---------------------------------------------------------------------------


def test_two_stories_changing_in_one_pass_publish_one_event_each_in_manifest_order(store):
    store.put("alpha", _plan(S2="in_progress", S1="in_progress"))
    bus = RecordingBus()
    _scan(bus)

    store.set_status("alpha", "S2", "pr_open")
    store.set_status("alpha", "S1", "pr_open")
    _scan(bus)

    assert [e["story_key"] for e in bus.lifecycle()] == ["S2", "S1"]


def test_story_passing_through_two_statuses_publishes_for_the_current_one_only(store):
    store.put("alpha", _plan(S1="in_progress"))
    bus = RecordingBus()
    _scan(bus)

    store.set_status("alpha", "S1", "pr_open")
    store.set_status("alpha", "S1", "done")
    _scan(bus)

    assert [(e["type"], e["payload"]) for e in bus.lifecycle()] == [
        ("story_done", {"previous_status": "in_progress"}),
    ]


# ---------------------------------------------------------------------------
# Namespaces
# ---------------------------------------------------------------------------


def test_event_in_a_non_default_namespace_is_stamped_with_it(store):
    store.put("alpha", _plan(S1="in_progress"), namespace="team-b")
    bus = RecordingBus()
    with bind_namespace("team-b"):
        _scan(bus)
        store.set_status("alpha", "S1", "pr_open", namespace="team-b")
        _scan(bus)

    assert [e["namespace"] for e in bus.lifecycle()] == ["team-b"]


def test_event_in_the_default_namespace_has_no_namespace_key(store):
    store.put("alpha", _plan(S1="in_progress"))
    bus = RecordingBus()
    _scan(bus)
    store.set_status("alpha", "S1", "pr_open")
    _scan(bus)

    assert len(bus.lifecycle()) == 1
    assert "namespace" not in bus.lifecycle()[0]


def test_same_plan_name_in_two_namespaces_publishes_nothing_when_neither_changed(store):
    # The default namespace's "alpha" is in_progress and team-b's is pr_open.
    # Keyed by plan name alone, the second namespace would read the first's
    # map and report a false pr_open on every pass.
    store.put("alpha", _plan(S1="in_progress"))
    store.put("alpha", _plan(S1="pr_open"), namespace="team-b")
    bus = RecordingBus()

    for _ in range(2):
        _scan(bus)
        with bind_namespace("team-b"):
            _scan(bus)

    assert bus.lifecycle() == []


# ---------------------------------------------------------------------------
# A failing detection never stops the sweep
# ---------------------------------------------------------------------------


def test_failing_detection_logs_one_warning_and_the_scan_returns_its_other_events(
    store, monkeypatch, tmp_path, caplog
):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    store.put("alpha", _plan(S1="in_progress"))
    store.put("beta", {"stories": {"B1": {"status": "in_progress", "worktree": str(worktree)}}})
    bus = RecordingBus()
    _scan(bus)

    # beta's done marker appears after the first pass, so only the next pass
    # publishes agent_done for it.
    (worktree / ".agent_done").write_text('{"status": "tests_passed"}')
    real = watchers.lifecycle_events

    def broken_for_alpha(plan, previous, manifest):
        if plan == "alpha":
            raise RuntimeError("secret-detail")
        return real(plan, previous, manifest)

    monkeypatch.setattr(watchers, "lifecycle_events", broken_for_alpha)
    store.set_status("alpha", "S1", "pr_open")
    caplog.set_level(logging.WARNING, logger="pipeline.watchers")

    returned = _scan(bus)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "RuntimeError" in warnings[0].getMessage()
    assert "secret-detail" not in caplog.text
    assert "agent_done" in [e["type"] for e in returned]
