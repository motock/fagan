"""GitHub intake end to end: the configuring subject becomes the plan's delegate.

The real ``ingest_plan`` runs, so ownership is resolved by the same code a
scheduler tick reaches. Only the GitHub client, the decomposer, the clone and
the ticket provider are stubbed; the plan files are written under ``tmp_path``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.identity import LOCAL_OPERATOR

# pipeline.server must load before pipeline.ingest (see
# tests/unit/test_ingest_keyless_reingest.py for the import-cycle note).
from pipeline import github_issues_intake, repo_clone, server, service
from pipeline import ingest as ingest_mod
from pipeline.store_records import DEFAULT_NAMESPACE
from pipeline.workspace import ALLOWED_REPO_ROOTS_ENV

ENABLE_ENV = "PIPELINE_GITHUB_ISSUES_ENABLED"
APPROVAL_ENV = "PIPELINE_PLAN_APPROVAL"
REPO_URL = "https://github.com/acme/widget"
LABEL = "fagan"
CONFIGURER = (
    "https://idp.example.test/realms/pipeline#11111111-2222-3333-4444-555555555555"
)
PLAN_NAME = "gh-widget-5"


class _RecordingProvider:
    def create_epic(self, summary: str):
        return None

    def create_story(self, summary, description, epic_id, agent):
        return None


class _FakeGitHubClient:
    """The three GitHub calls a planned issue makes; no network."""

    def __init__(self) -> None:
        self.labels: list[list[str]] = []
        self.comments: list[str] = []

    def list_open_issues(self, label, limit):
        return [
            {
                "number": 5,
                "title": "Add login",
                "body": "Users log in.",
                "labels": [{"name": LABEL}],
            }
        ]

    def add_labels(self, number, labels):
        self.labels.append(list(labels))

    def add_comment(self, number, body, link=None):
        self.comments.append(body)


@pytest.fixture()
def intake(plan_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    plans = plan_dir
    monkeypatch.setenv(ENABLE_ENV, "1")
    monkeypatch.setenv(APPROVAL_ENV, "1")
    monkeypatch.setenv("PIPELINE_BACKEND_DISPATCH", "claude")
    root = tmp_path / "repos"
    root.mkdir()
    monkeypatch.setenv(ALLOWED_REPO_ROOTS_ENV, str(root))
    monkeypatch.setenv("PIPELINE_REPOS_ROOT", str(root))
    monkeypatch.setenv("PIPELINE_REPO_URL_HOSTS", "github.com")

    managed = root / "widget"
    managed.mkdir()
    # README-only: no ecosystem marker, so ingest accepts the repo root.
    (managed / "README.md").write_text("hello\n")
    monkeypatch.setattr(repo_clone, "ensure_clone", lambda url, *a, **k: managed)

    plan = {
        "epics": [
            {
                "summary": "Login",
                "stories": [
                    {
                        "summary": "Form",
                        "agent_instructions": "Build the form.",
                    }
                ],
            }
        ]
    }
    monkeypatch.setattr(
        service,
        "_run_decompose_detailed",
        lambda request_text, repo_root=None, layer_routing=None: (
            json.dumps(plan),
            None,
        ),
    )
    provider = _RecordingProvider()
    monkeypatch.setattr("pipeline.ticketing.get_ticket_provider", lambda: provider)
    monkeypatch.setattr(ingest_mod, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr(service.wake, "after", lambda name, reason, result: result)

    client = _FakeGitHubClient()
    monkeypatch.setattr(github_issues_intake, "_make_client", lambda *a: client)
    monkeypatch.setattr(
        github_issues_intake, "token_source_for", lambda namespace, ref: lambda: "t"
    )
    github_issues_intake._LAST_RUN.clear()
    yield {"plans": plans, "client": client}
    github_issues_intake._LAST_RUN.clear()


def _seed_team(configured_by: str | None) -> None:
    setting = {
        "enabled": True,
        "repo_url": REPO_URL,
        "label": LABEL,
        "poll_seconds": 300,
        "token_ref": "",
    }
    if configured_by is not None:
        setting["configured_by"] = configured_by
    server._store.records().put_settings(
        DEFAULT_NAMESPACE,
        "team",
        "alpha",
        "",
        {"github_issues": setting},
        [],
        "ops",
        None,
    )


def _manifest(plans: Path) -> dict:
    return json.loads((plans / f"{PLAN_NAME}.manifest.json").read_text())


def test_ingested_plan_is_owned_by_the_deployment_with_the_configurer_as_delegate(
    intake,
):
    _seed_team(CONFIGURER)

    counts = github_issues_intake.run_github_issues_intake(1000.0)

    assert counts == {"planned": 1, "existing": 0, "failed": 0}
    manifest = _manifest(intake["plans"])
    assert manifest["owner"] == LOCAL_OPERATOR.subject
    assert manifest["delegates"] == [CONFIGURER]


def test_ingest_without_a_configurer_leaves_the_plan_with_no_delegate(intake):
    _seed_team(None)

    counts = github_issues_intake.run_github_issues_intake(1000.0)

    assert counts == {"planned": 1, "existing": 0, "failed": 0}
    assert _manifest(intake["plans"])["delegates"] == []
