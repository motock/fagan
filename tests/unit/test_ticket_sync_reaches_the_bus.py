"""A story finishing in a GitHub-issue plan reaches the GitHub sync through the scan.

This is the path that was missing: the sync subscribed to ``story_done`` but
nothing published it, so the done comment and label never appeared. The test
runs the real ``scan_all_plans`` and the real subscription from ``build_bus``.
Only the store (manifests), the settings read and the GitHub client are stubbed.
"""

from __future__ import annotations

import copy

import pytest

import pipeline.server  # noqa: F401 - breaks a pre-existing import cycle
from pipeline import github_issues_sync, manifest_source, settings_store, watchers
from pipeline.actor import current_namespace
from pipeline.event_wiring import build_bus
from pipeline.store_records import DEFAULT_NAMESPACE

PLAN = "gh-widget-12"
REPO_URL = "https://github.com/acme/widget"
DONE = "All Fagan stories are done. Ready for review."


class RecordingGitHub:
    """The subset of the GitHub client the sync calls; records every write."""

    def __init__(self) -> None:
        self.comments: list[dict] = []
        self.labels: list[str] = []
        self._next_id = 100

    def list_comments(self, number: int, max_results: int) -> list[dict]:
        return [dict(comment) for comment in self.comments]

    def add_comment(self, number: int, text: str, link: str | None = None) -> int:
        self._next_id += 1
        self.comments.append({"id": self._next_id, "body": text})
        return self._next_id

    def update_comment(self, comment_id: int, text: str) -> None:
        for comment in self.comments:
            if comment["id"] == comment_id:
                comment["body"] = text

    def add_labels(self, number: int, labels: list[str]) -> None:
        self.labels.extend(labels)

    def get_issue(self, number: int) -> dict:
        return {"labels": []}

    def remove_label(self, number: int, label: str) -> None:
        pass

    def posted(self) -> list[str]:
        return [comment["body"] for comment in self.comments]


@pytest.fixture()
def github(monkeypatch, tmp_path) -> RecordingGitHub:
    client = RecordingGitHub()
    manifests: dict[str, dict] = {}
    setting = {
        "enabled": True,
        "repo_url": REPO_URL,
        "label": "fagan",
        "poll_seconds": 300,
        "token_ref": "",
    }

    def read_plan_names(*, fallback_on_error, plans_root=None):
        return sorted(manifests) if current_namespace() == DEFAULT_NAMESPACE else []

    def read_plan_manifest(plan_name, *, fallback_on_error, plans_root=None):
        manifest = manifests.get(plan_name)
        return copy.deepcopy(manifest) if manifest is not None else None

    def effective_setting(key, *, namespace, team, repo, org=""):
        return {"value": setting, "source": "test", "team": team, "repo": repo}

    monkeypatch.setattr(manifest_source, "read_plan_names", read_plan_names)
    monkeypatch.setattr(manifest_source, "read_plan_manifest", read_plan_manifest)
    monkeypatch.setattr(settings_store, "effective_setting", effective_setting)
    monkeypatch.setattr(github_issues_sync, "_client_for", lambda namespace, setting: client)
    monkeypatch.setattr(watchers, "_PREVIOUS_STATUS", {})
    monkeypatch.setattr(github_issues_sync, "_LOGGED", set())
    monkeypatch.setenv("PIPELINE_GITHUB_ISSUES_ENABLED", "1")
    monkeypatch.setenv("PIPELINE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("PIPELINE_EVENT_BUS", raising=False)
    manifests[PLAN] = {
        "plan": PLAN,
        "stories": {
            "S1": {"summary": "Story one", "status": "done"},
            "S2": {"summary": "Story two", "status": "pr_open"},
        },
    }
    return client, manifests


def test_last_story_done_reaches_the_github_sync_through_the_scan(github):
    client, manifests = github
    bus = build_bus()

    watchers.scan_all_plans(bus)
    manifests[PLAN]["stories"]["S2"]["status"] = "done"
    watchers.scan_all_plans(bus)

    assert client.posted().count(DONE) == 1
    assert client.labels == ["fagan-done"]
