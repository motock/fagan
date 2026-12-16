"""The scheduler's CI rollup refresh runs only for GitHub repositories (gfc-07).

ADR 0016 decision 13: there is no GitLab CI cache in v1. The GitHub GraphQL
rollup must not be fetched for a repository whose forge is not the GitHub
adapter, so no ``gh`` call is made and no "CI rollup refresh failed" warning
is logged every interval for it.

``pipeline.server`` is imported first: the package has a pre-existing import
cycle and every new test module that imports ``pipeline.*`` must break it the
same way (see ``tests/unit/test_watchers_wakes.py``).
"""

from __future__ import annotations

import logging

import pytest

import pipeline.server  # noqa: F401 - breaks a pre-existing import cycle
from app.plugin_loader import PluginError
from pipeline import ci_rollup, forge, forge_github, forge_gitlab, watchers

GITHUB_ROOT = "/repos/github-team"
GITLAB_ROOT = "/repos/gitlab-team"
PLUGIN_ROOT = "/repos/plugin-team"
NOW = 1_000_000.0


class FakeBus:
    """Records published events; enough surface for ``_refresh_ci_rollups``."""

    def __init__(self) -> None:
        self.published: list[dict] = []

    def publish(self, event: dict) -> None:
        self.published.append(event)


class PluginAdapter:
    """A forge adapter that is neither the GitHub nor the GitLab class."""


def _pending_manifest(repo_root: str, plan: str) -> dict:
    return {
        "repo_root": repo_root,
        "stories": {
            f"{plan}-story": {"status": "pr_open", "ci_pending_sha": "a" * 40},
        },
    }


@pytest.fixture
def scheduler(monkeypatch):
    """Fresh rollup state, a fixed clock, and recorded rollup fetches/stores."""
    monkeypatch.setattr(watchers, "_LAST_ROLLUP_REFRESH", {})
    monkeypatch.setattr(watchers, "_PREVIOUS_CI_STATE", {})
    monkeypatch.setattr(watchers, "_ci_rollup_now", lambda: NOW)
    fetched: list[str] = []
    stored: list[str] = []

    def fake_fetch(repo_root: str) -> dict:
        fetched.append(repo_root)
        return {}

    def fake_store(repo_root: str, rollup, state_root) -> None:
        stored.append(repo_root)

    monkeypatch.setattr(ci_rollup, "fetch_rollup", fake_fetch)
    monkeypatch.setattr(ci_rollup, "store_rollup", fake_store)
    return {"fetched": fetched, "stored": stored}


def _patch_forges(monkeypatch, forges: dict[str, object]) -> None:
    """Route ``forge.get_forge`` by repo root; a value that is an exception raises."""

    def fake_get_forge(repo_root: str):
        result = forges[repo_root]
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(forge, "get_forge", fake_get_forge)


def _manifests() -> dict[str, dict]:
    return {
        "gitlab-plan": _pending_manifest(GITLAB_ROOT, "gitlab-plan"),
        "github-plan": _pending_manifest(GITHUB_ROOT, "github-plan"),
    }


def test_should_not_fetch_rollup_for_gitlab_repository(monkeypatch, scheduler, caplog):
    _patch_forges(
        monkeypatch,
        {
            GITLAB_ROOT: forge_gitlab.GitLabForge(),
            GITHUB_ROOT: forge_github.GitHubForge(),
        },
    )
    bus = FakeBus()
    events: list[dict] = []
    caplog.set_level(logging.WARNING)

    watchers._refresh_ci_rollups(
        {"gitlab-plan": _pending_manifest(GITLAB_ROOT, "gitlab-plan")}, bus, events
    )

    assert scheduler["fetched"] == []
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert events == []
    assert bus.published == []


def test_should_fetch_rollup_once_for_github_repository_in_same_scan(
    monkeypatch, scheduler
):
    _patch_forges(
        monkeypatch,
        {
            GITLAB_ROOT: forge_gitlab.GitLabForge(),
            GITHUB_ROOT: forge_github.GitHubForge(),
        },
    )

    watchers._refresh_ci_rollups(_manifests(), FakeBus(), [])

    assert scheduler["fetched"] == [GITHUB_ROOT]
    assert scheduler["stored"] == [GITHUB_ROOT]


def test_should_skip_repository_whose_adapter_is_neither_github_nor_gitlab(
    monkeypatch, scheduler
):
    _patch_forges(monkeypatch, {PLUGIN_ROOT: PluginAdapter()})
    manifests = {"plugin-plan": _pending_manifest(PLUGIN_ROOT, "plugin-plan")}

    watchers._refresh_ci_rollups(manifests, FakeBus(), [])

    assert scheduler["fetched"] == []


@pytest.mark.parametrize("error", [ValueError("no adapter"), PluginError("bad plugin")])
def test_should_skip_repository_whose_forge_does_not_resolve_and_log_at_debug(
    monkeypatch, scheduler, caplog, error
):
    _patch_forges(
        monkeypatch,
        {GITLAB_ROOT: error, GITHUB_ROOT: forge_github.GitHubForge()},
    )
    caplog.set_level(logging.DEBUG)

    watchers._refresh_ci_rollups(_manifests(), FakeBus(), [])

    assert scheduler["fetched"] == [GITHUB_ROOT]
    skipped = [r for r in caplog.records if "CI rollup skipped" in r.getMessage()]
    assert len(skipped) == 1
    assert skipped[0].levelno == logging.DEBUG
    assert type(error).__name__ in skipped[0].getMessage()
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
