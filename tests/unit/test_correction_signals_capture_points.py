"""Correction signals at the two capture points (ADR 0018, decision 2 rows 1 and 4).

A reviewer send-back with blocking findings, and a merge-gate CI failure that
routes a story to rework, each record one signal. Both tests drive the real
functions; only notifications, the store and the feature setting are stubbed.
Capture never changes the story, the notification or the control flow.
"""

from __future__ import annotations

import pytest

from pipeline import advance as advance_pkg
from pipeline import advance_merge_gate_failure as gate_failure
from pipeline import correction_signals, persistence, review_approve_path
from pipeline.scope_gate import SCOPE_GATE_HEADER
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_records import DEFAULT_NAMESPACE

PLAN = "csc-plan"
STORY = "story-1"
MANIFEST = {
    "team": "acme",
    "repo_url": "https://github.com/acme/widgets.git",
    "stories": {STORY: {"status": "in_progress"}},
}
TWO_BLOCKING = (
    "REQUEST_CHANGES\n"
    "Blocking: src/a.py: the retry loop never stops\n"
    "Suggestion: src/b.py: rename the helper\n"
    "Blocking: src/a.py: the timeout is not applied\n"
)
GATE_ERROR = "FAILED tests/test_x.py::test_y - AssertionError"


class _Store(InMemoryRecordStore):
    """The in-memory store, exposed the way the server's store exposes its record view."""

    def records(self):
        return self


class _FailingAppend(_Store):
    def append_correction_signal(self, namespace, record):
        raise RuntimeError("disk full while writing the signal text")


class _RoutingSettings:
    """Stands in for the merge gate's SettingsContext: only ``value`` is read here."""

    def value(self, key):
        return True if key == "rework_on_ci_fail" else None


class _Notices:
    def __init__(self):
        self.calls: list[tuple] = []

    def __call__(self, plan, message, **kwargs):
        self.calls.append((plan, message, kwargs))


@pytest.fixture
def notices(monkeypatch):
    spy = _Notices()
    monkeypatch.setattr(persistence, "_notify_user", spy)
    monkeypatch.setattr(advance_pkg, "_notify_user", spy)
    return spy


@pytest.fixture
def feature_on(seed_merge_gate):
    seed_merge_gate(rule_proposals_enabled=True)


def _store(cls=_Store):
    store = cls()
    store.records().put_manifest(DEFAULT_NAMESPACE, PLAN, MANIFEST)
    return store


def _use_store(monkeypatch, store):
    monkeypatch.setattr(correction_signals, "_server_store", lambda: store)
    return store


def _signals(store):
    return store.list_correction_signals(DEFAULT_NAMESPACE)


def _send_back(reviewer_output, *, story=None):
    story = {"status": "in_progress"} if story is None else story
    review_approve_path.finish_rework(
        "REQUEST_CHANGES", reviewer_output,
        plan_name=PLAN, story_key=STORY, story=story, manifest=MANIFEST,
        worktree=None, before_sha=None, rework_kwargs={},
    )
    return story


def _ci_rework(story):
    summary = {"notify": []}
    routed = gate_failure._route_ci_rework(
        PLAN, STORY, story, GATE_ERROR, True, _RoutingSettings(), summary,
    )
    return routed, story


# ---------- reviewer send-back (finish_rework) ----------


def test_send_back_records_one_review_signal_with_only_the_blocking_lines(
    monkeypatch, notices, feature_on
):
    store = _use_store(monkeypatch, _store())

    _send_back(TWO_BLOCKING)

    [signal] = _signals(store)
    assert signal["source"] == "review"
    assert signal["originator"] == "reviewer"
    assert signal["files"] == ["src/a.py"]
    assert signal["excerpt"] == (
        "Blocking: src/a.py: the retry loop never stops\n"
        "Blocking: src/a.py: the timeout is not applied"
    )


def test_send_back_from_scope_gate_records_no_signal(
    monkeypatch, notices, feature_on
):
    store = _use_store(monkeypatch, _store())

    _send_back(SCOPE_GATE_HEADER + "\nBlocking: src/a.py: outside the declared files")

    assert _signals(store) == []


def test_send_back_without_a_blocking_line_records_no_signal(
    monkeypatch, notices, feature_on
):
    store = _use_store(monkeypatch, _store())

    _send_back("REQUEST_CHANGES\nSuggestion: src/b.py: rename the helper\n")

    assert _signals(store) == []


def test_send_back_is_unchanged_when_the_feature_is_off(monkeypatch, notices):
    store = _use_store(monkeypatch, _store())
    with_capture = _send_back(TWO_BLOCKING)
    with_capture_notices = list(notices.calls)
    notices.calls.clear()
    monkeypatch.setattr(
        correction_signals, "capture_review_send_back", lambda *a, **k: None
    )

    without_capture = _send_back(TWO_BLOCKING)

    assert _signals(store) == []
    assert with_capture == without_capture
    assert with_capture_notices == notices.calls
    assert with_capture["review_feedback"] == without_capture["review_feedback"]


def test_send_back_completes_and_notifies_when_the_store_append_raises(
    monkeypatch, notices, feature_on
):
    _use_store(monkeypatch, _store(_FailingAppend))

    story = _send_back(TWO_BLOCKING)

    assert story["status"] == "changes_requested"
    assert [call[2]["event"] for call in notices.calls] == ["review_changes_requested"]


# ---------- merge-gate CI rework (_route_ci_rework) ----------


def test_ci_rework_records_one_ci_signal_naming_the_failing_test(
    monkeypatch, notices, feature_on
):
    store = _use_store(monkeypatch, _store())

    routed, _ = _ci_rework({"status": "pr_open"})

    assert routed is True
    [signal] = _signals(store)
    assert signal["source"] == "ci"
    assert signal["originator"] == "ci"
    assert signal["files"] == []
    assert signal["excerpt"].startswith("failing tests: tests/test_x.py::test_y")


def test_ci_rework_is_unchanged_when_the_feature_is_off(monkeypatch, notices):
    store = _use_store(monkeypatch, _store())
    routed, with_capture = _ci_rework({"status": "pr_open"})
    with_capture_notices = list(notices.calls)
    notices.calls.clear()
    monkeypatch.setattr(
        correction_signals, "capture_ci_rework", lambda *a, **k: None
    )

    routed_without, without_capture = _ci_rework({"status": "pr_open"})

    assert _signals(store) == []
    assert routed == routed_without
    assert with_capture == without_capture
    assert with_capture_notices == notices.calls


def test_ci_rework_completes_and_notifies_when_the_store_append_raises(
    monkeypatch, notices, feature_on
):
    _use_store(monkeypatch, _store(_FailingAppend))

    routed, story = _ci_rework({"status": "pr_open"})

    assert routed is True
    assert story["status"] == "changes_requested"
    assert [c[2]["event"] for c in notices.calls] == ["merge_ci_rework"]
