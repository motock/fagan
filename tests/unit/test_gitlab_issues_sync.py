"""Tests for pipeline.gitlab_issues_sync: a GitLab-issue plan's progress as one note.

The GitLab client is a fake that records each write, so nothing reaches the
network. The manifest and settings reads are patched because they are storage,
not the behaviour under test. Events are delivered straight to ``sync_event``
or through a bus built by ``build_bus``.
"""

from __future__ import annotations

import logging

import pytest

from pipeline import gitlab_issues_sync, manifest_source, settings_store
from pipeline.event_wiring import build_bus
from pipeline.gitlab_issues_client import GitLabIssuesError

PLAN = "gl-widget-12"
REPO_URL = "https://gitlab.com/acme/widget"
MARKER = "<!-- fagan-stories -->"
PARKED = "Parked: S1 needs a decision in Fagan."
DONE = "All Fagan stories are done. Ready for review."
DONE_LABEL = "fagan-done"
GUIDANCE_LABEL = "fagan-needs-guidance"
RESOLVED = "Questions answered in Fagan. The plan is waiting for approval."
# Shaped like a GitLab personal access token, built here so no real-looking literal is committed.
FAKE_TOKEN = "glpat-" + "0" * 20


class FakeGitLab:
    """Records writes. ``failures`` maps an operation name to the exception it raises.

    ``issue_labels`` are plain strings, as GitLab's issue document gives them.
    """

    def __init__(self) -> None:
        self.notes: list[dict] = []
        self.labels: list[str] = []
        self.issue_labels: list[str] = []
        self.removed: list[str] = []
        self.failures: dict[str, BaseException] = {}
        self._next_id = 100

    def _check(self, operation: str) -> None:
        if operation in self.failures:
            raise self.failures[operation]

    def list_notes(self, iid: int, max_results: int) -> list[dict]:
        self._check("list_notes")
        return [dict(note) for note in self.notes]

    def add_note(self, iid: int, text: str, link: str | None = None) -> int:
        self._check("add_note")
        self._next_id += 1
        self.notes.append({"id": self._next_id, "body": text})
        return self._next_id

    def update_note(self, iid: int, note_id: int, text: str) -> None:
        self._check("update_note")
        for note in self.notes:
            if note["id"] == note_id:
                note["body"] = text

    def add_labels(self, iid: int, labels: list[str]) -> None:
        self._check("add_labels")
        self.labels.extend(labels)

    def get_issue(self, iid: int) -> dict:
        self._check("get_issue")
        return {"labels": list(self.issue_labels)}

    def remove_label(self, iid: int, label: str) -> None:
        self._check("remove_label")
        self.removed.append(label)
        self.issue_labels.remove(label)

    def bodies(self) -> list[str]:
        return [note["body"] for note in self.notes]


def _story(summary: str, status: str = "todo", **extra) -> dict:
    return {"summary": summary, "status": status, **extra}


def _approved(plan: str = PLAN) -> dict:
    return {"type": "notification", "plan": plan, "payload": {"event": "plan_approved"}}


def _event(event_type: str, story_key: str | None = None, plan: str = PLAN) -> dict:
    return {"type": event_type, "plan": plan, "story_key": story_key}


def _resolved(plan: str = PLAN) -> dict:
    return {
        "type": "plan_guidance_resolved",
        "plan": plan,
        "payload": {"status": "resolved"},
    }


def _setting(**overrides) -> dict:
    value = {
        "enabled": True,
        "repo_url": REPO_URL,
        "label": "fagan",
        "poll_seconds": 300,
        "token_ref": "",
    }
    value.update(overrides)
    return value


@pytest.fixture(autouse=True)
def _reset_logged_failures():
    gitlab_issues_sync._LOGGED.clear()
    yield
    gitlab_issues_sync._LOGGED.clear()


@pytest.fixture()
def client() -> FakeGitLab:
    return FakeGitLab()


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch, client: FakeGitLab):
    """A two-story plan whose team has GitLab issues enabled for this project."""
    state = {
        "manifest": {
            "plan": PLAN,
            "stories": {"S1": _story("Story one"), "S2": _story("Story two")},
        },
        "setting": _setting(),
        "clients_built": 0,
    }

    def fake_setting(key, *, namespace, team, repo, org=""):
        assert key == "gitlab_issues"
        return {"value": state["setting"], "source": "test", "team": team, "repo": repo}

    def fake_client_for(namespace, setting):
        state["clients_built"] += 1
        return client

    monkeypatch.setattr(
        manifest_source, "read_plan_manifest", lambda plan, **kwargs: state["manifest"]
    )
    monkeypatch.setattr(settings_store, "effective_setting", fake_setting)
    monkeypatch.setattr(gitlab_issues_sync, "_client_for", fake_client_for)
    return state


def _set_story(world: dict, key: str, **fields) -> None:
    world["manifest"]["stories"][key].update(fields)


# ---------------------------------------------------------------------------
# Subscription
# ---------------------------------------------------------------------------


def test_build_bus_subscribes_the_sync_handler_when_enabled(monkeypatch):
    monkeypatch.setenv("PIPELINE_GITLAB_ISSUES_ENABLED", "1")
    monkeypatch.delenv("PIPELINE_EVENT_BUS", raising=False)

    bus = build_bus()

    for event_type in gitlab_issues_sync.SUBSCRIBED_EVENT_TYPES:
        assert gitlab_issues_sync.sync_event in bus._handlers[event_type]


def test_build_bus_subscribes_nothing_new_when_unset(monkeypatch):
    monkeypatch.delenv("PIPELINE_GITLAB_ISSUES_ENABLED", raising=False)
    monkeypatch.delenv("PIPELINE_EVENT_BUS", raising=False)

    bus = build_bus()

    for handlers in bus._handlers.values():
        assert gitlab_issues_sync.sync_event not in handlers


@pytest.mark.parametrize("value", ["true", "0", "", " 1"])
def test_build_bus_subscribes_nothing_new_unless_exactly_one(monkeypatch, value):
    monkeypatch.setenv("PIPELINE_GITLAB_ISSUES_ENABLED", value)
    monkeypatch.delenv("PIPELINE_EVENT_BUS", raising=False)

    bus = build_bus()

    for handlers in bus._handlers.values():
        assert gitlab_issues_sync.sync_event not in handlers


# ---------------------------------------------------------------------------
# Checklist note: approval, rewrites and idempotence
# ---------------------------------------------------------------------------


def test_plan_approved_creates_the_checklist_note(world, client):
    gitlab_issues_sync.sync_event(_approved())

    assert client.bodies() == [
        f"{MARKER}\n- [ ] S1: Story one (waiting)\n- [ ] S2: Story two (waiting)"
    ]


def test_story_status_change_updates_the_same_note(world, client):
    gitlab_issues_sync.sync_event(_approved())
    note_id = client.notes[0]["id"]
    _set_story(world, "S1", status="in_progress")

    gitlab_issues_sync.sync_event(_event("agent_dispatched", "S1"))

    assert len(client.notes) == 1
    assert client.notes[0]["id"] == note_id
    assert "- [ ] S1: Story one (in progress)" in client.notes[0]["body"]


def test_replayed_approval_posts_no_second_checklist_note(world, client):
    gitlab_issues_sync.sync_event(_approved())
    gitlab_issues_sync.sync_event(_approved())

    assert len(client.notes) == 1


def test_parked_story_adds_one_note_once(world, client):
    gitlab_issues_sync.sync_event(_approved())

    gitlab_issues_sync.sync_event(_event("parked", "S1"))
    gitlab_issues_sync.sync_event(_event("parked", "S1"))

    assert client.bodies().count(PARKED) == 1
    assert len(client.notes) == 2


def test_last_finished_story_adds_done_note_and_label_once(world, client):
    gitlab_issues_sync.sync_event(_approved())
    _set_story(world, "S1", status="done")
    _set_story(world, "S2", status="done")

    gitlab_issues_sync.sync_event(_event("story_done", "S2"))
    gitlab_issues_sync.sync_event(_event("story_done", "S2"))

    assert client.labels == [DONE_LABEL]
    assert client.bodies().count(DONE) == 1


def test_story_done_with_a_story_remaining_adds_no_label_or_done_note(world, client):
    gitlab_issues_sync.sync_event(_approved())
    _set_story(world, "S1", status="done")

    gitlab_issues_sync.sync_event(_event("story_done", "S1"))

    assert client.labels == []
    assert DONE not in client.bodies()


def test_resolved_guidance_removes_the_label_and_comments_once(world, client):
    client.issue_labels = ["fagan", GUIDANCE_LABEL]

    gitlab_issues_sync.sync_event(_resolved())
    gitlab_issues_sync.sync_event(_resolved())

    assert client.removed == [GUIDANCE_LABEL]
    assert client.bodies().count(RESOLVED) == 1


def test_story_text_is_cleaned_to_one_checklist_line(world, client):
    _set_story(world, "S1", summary="Use `x` | <b>y</b>\nthen z")

    gitlab_issues_sync.sync_event(_approved())

    assert "- [ ] S1: Use x by/b then z (waiting)" in client.bodies()[0].splitlines()


def test_story_summary_is_capped_at_120_characters(world, client):
    _set_story(world, "S1", summary="a" * 200)

    gitlab_issues_sync.sync_event(_approved())

    assert f"- [ ] S1: {'a' * 120} (waiting)" in client.bodies()[0].splitlines()


# ---------------------------------------------------------------------------
# Negative cases: nothing is sent when the plan or the team does not qualify
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "plan", ["gh-widget-12", "gl-gadget-12", "gl-widget-0", "gl-widget"]
)
def test_plan_not_matching_this_project_makes_no_client_call(world, client, plan):
    gitlab_issues_sync.sync_event(_approved(plan))

    assert world["clients_built"] == 0
    assert client.notes == []


def test_team_with_gitlab_issues_disabled_makes_no_client_call(world, client):
    world["setting"] = _setting(enabled=False)

    gitlab_issues_sync.sync_event(_approved())

    assert world["clients_built"] == 0
    assert client.notes == []


def test_non_approval_notification_makes_no_client_call(world, client):
    gitlab_issues_sync.sync_event(
        {"type": "notification", "plan": PLAN, "payload": {"event": "something_else"}}
    )

    assert world["clients_built"] == 0


def test_missing_manifest_makes_no_client_call(monkeypatch, world, client):
    monkeypatch.setattr(
        manifest_source, "read_plan_manifest", lambda plan, **kwargs: None
    )

    gitlab_issues_sync.sync_event(_approved())

    assert world["clients_built"] == 0


def test_repository_on_another_host_yields_no_client(monkeypatch):
    setting = _setting()
    monkeypatch.setattr(
        gitlab_issues_sync, "origin_for", lambda namespace: "https://gitlab.example.net"
    )

    assert gitlab_issues_sync._client_for("default", setting) is None


def test_client_auth_error_is_logged_once_without_the_project(world, client, caplog):
    client.failures["list_notes"] = GitLabIssuesError("auth", 401)

    with caplog.at_level(logging.WARNING, logger="pipeline.gitlab_issues_sync"):
        gitlab_issues_sync.sync_event(_approved())

    records = [r for r in caplog.records if r.name == "pipeline.gitlab_issues_sync"]
    assert len(records) == 1
    assert records[0].error_kind == "auth"
    assert "widget" not in caplog.text
    assert "acme" not in caplog.text


def test_client_error_is_logged_once_per_plan_and_kind(world, client, caplog):
    client.failures["list_notes"] = GitLabIssuesError("unavailable", 503)

    with caplog.at_level(logging.WARNING, logger="pipeline.gitlab_issues_sync"):
        gitlab_issues_sync.sync_event(_approved())
        gitlab_issues_sync.sync_event(_event("agent_dispatched", "S1"))

    records = [r for r in caplog.records if r.name == "pipeline.gitlab_issues_sync"]
    assert len(records) == 1


def test_unexpected_failure_is_logged_by_exception_type_and_never_raised(
    world, client, caplog
):
    client.failures["add_note"] = RuntimeError("boom")

    with caplog.at_level(logging.WARNING, logger="pipeline.gitlab_issues_sync"):
        assert gitlab_issues_sync.sync_event(_approved()) is None

    records = [r for r in caplog.records if r.name == "pipeline.gitlab_issues_sync"]
    assert len(records) == 1
    assert records[0].error_kind == "RuntimeError"
    assert "boom" not in caplog.text


def test_failure_on_a_parked_note_never_propagates(world, client):
    gitlab_issues_sync.sync_event(_approved())
    client.failures["add_note"] = RuntimeError("boom")

    assert gitlab_issues_sync.sync_event(_event("parked", "S1")) is None


def test_token_shaped_story_text_is_redacted_before_it_is_written(world, client):
    _set_story(world, "S1", summary=f"Deploy with {FAKE_TOKEN} today")

    gitlab_issues_sync.sync_event(_approved())
    gitlab_issues_sync.sync_event(_event("parked", FAKE_TOKEN))

    assert all(FAKE_TOKEN not in body for body in client.bodies())
    assert "Deploy with [redacted] today" in client.bodies()[0]
