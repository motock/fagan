"""The scheduler-side repository instructions proposals (rip-04).

A completed plan that landed a structural change is offered to a process-local
queue by ``plan_completion``. ``run`` drains the queue from the scheduler tick,
decides one outcome per entry and files a proposal through the real
``save_plan`` and ``ingest_plan`` path. Only the clone boundary
(``read_root_kwargs``) and the managed clone that ingest reads are stubbed; the
instruction files are real files under ``tmp_path``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from pipeline import (
    github_issues_intake,
    intake_plugins,
    jira_intake,
    plan_completion,
    repo_clone,
    scheduler_tick,
    server,
    service,
)
from pipeline import repo_instructions_plan as rip
from pipeline import repo_instructions_proposals as rip_props
from pipeline.repo_read_access import RepoReadRefused, RepoUrlNotAllowed
from pipeline.store_records import DEFAULT_NAMESPACE
from pipeline.workspace import ALLOWED_REPO_ROOTS_ENV

TEAM = "alpha"
REPO_URL = "https://github.com/acme/widget"
IDENTITY = "github.com/acme/widget"
PLAN = "gh-widget-5"
NOW = datetime(2026, 12, 16, 9, 30, tzinfo=UTC)
NOW_TS = NOW.timestamp()
PREFIX = rip.proposal_prefix(IDENTITY)
TODAY_NAME = PREFIX + "20261216"
APPROVAL_ENV = "PIPELINE_PLAN_APPROVAL"
ENABLED = {"repo_instructions_proposals": True}


class _RecordingProvider:
    def create_epic(self, summary: str):
        return None

    def create_story(self, summary, description, epic_id, agent):
        return None


def _records():
    return server._store.records()


def _structural(*reasons: str, paths=("services/",)) -> dict:
    return {"reasons": list(reasons), "paths": list(paths)}


def _manifest(*, stories=None, repo=None, team=TEAM) -> dict:
    if stories is None:
        stories = {"S1": {"status": "done", "structure_changes": _structural("top_level_directory_added")}}
    manifest = {"team": team, "stories": stories}
    manifest.update({"repo_url": REPO_URL} if repo is None else repo)
    return manifest


def _seed_source(manifest: dict, name: str = PLAN) -> None:
    _records().put_manifest(DEFAULT_NAMESPACE, name, manifest)


def _enable_team(values: dict = ENABLED) -> None:
    _records().put_settings(
        DEFAULT_NAMESPACE, "team", TEAM, "", values, [], "ops", None
    )


def _offer_and_run(plan_name: str = PLAN) -> dict[str, int]:
    rip_props.offer(DEFAULT_NAMESPACE, plan_name)
    return rip_props.run(NOW_TS)


def _filed(prefix: str = PREFIX) -> list[str]:
    return [n for n in _records().list_plans(DEFAULT_NAMESPACE) if n.startswith(prefix)]


def _story_files(name: str) -> list[str]:
    manifest = _records().get_manifest(DEFAULT_NAMESPACE, name)
    assert manifest is not None
    (story,) = manifest["stories"].values()
    return story["files"]


@pytest.fixture(autouse=True)
def _empty_queue():
    rip_props._QUEUE.clear()
    yield
    rip_props._QUEUE.clear()


@pytest.fixture()
def clone(plan_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A managed README-only clone, and the environment that lets ingest accept it."""
    monkeypatch.setenv(APPROVAL_ENV, "on")
    monkeypatch.setenv("PIPELINE_BACKEND_DISPATCH", "claude")
    root = tmp_path / "repos"
    root.mkdir()
    monkeypatch.setenv(ALLOWED_REPO_ROOTS_ENV, str(root))
    monkeypatch.setenv("PIPELINE_REPOS_ROOT", str(root))
    monkeypatch.setenv("PIPELINE_REPO_URL_HOSTS", "github.com")
    managed = root / "widget"
    managed.mkdir()
    (managed / "README.md").write_text("hello\n")
    monkeypatch.setattr(repo_clone, "ensure_clone", lambda url, *a, **k: managed)
    monkeypatch.setattr(service.wake, "after", lambda name, reason, result: result)
    monkeypatch.setattr(
        "pipeline.ticketing.get_ticket_provider", lambda: _RecordingProvider()
    )
    return managed


@pytest.fixture()
def checkout(clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The repository root ``read_root_kwargs`` names: an empty directory under tmp_path.

    The team setting is left unset, so a test that needs proposals on enables it.
    """
    root = tmp_path / "checkout"
    root.mkdir()
    monkeypatch.setattr(
        rip_props, "read_root_kwargs", lambda repo_url: {"root": str(root)}
    )
    return root


@pytest.fixture()
def repo(checkout: Path) -> Path:
    """A checkout with proposals turned on at the team layer."""
    _enable_team()
    return checkout


# Filing ----------------------------------------------------------------


def test_should_file_an_update_proposal_when_a_completed_plan_added_a_top_level_directory(
    repo: Path, clone: Path
):
    (repo / "CLAUDE.md").write_text("rules\n")
    _seed_source(_manifest())

    counts = _offer_and_run()

    assert counts == {"proposed": 1}
    (filed,) = _filed()
    assert _story_files(filed) == ["CLAUDE.md"]
    assert _records().get_manifest(DEFAULT_NAMESPACE, filed)["approval"]["status"] == (
        "pending_approval"
    )


def test_should_list_both_files_when_both_are_readable(repo: Path, clone: Path):
    (repo / "CLAUDE.md").write_text("rules\n")
    (repo / "AGENTS.md").write_text("agents\n")
    _seed_source(_manifest())

    _offer_and_run()

    (filed,) = _filed()
    assert _story_files(filed) == ["CLAUDE.md", "AGENTS.md"]


def test_should_file_a_first_draft_when_the_repo_has_no_instructions_file(
    repo: Path, clone: Path
):
    _seed_source(_manifest())

    counts = _offer_and_run()

    assert counts == {"proposed": 1}
    (filed,) = _filed()
    assert _story_files(filed) == ["AGENTS.md"]


def test_should_not_propose_for_a_plan_that_only_edited_files_in_place(repo: Path, clone: Path):
    _seed_source(_manifest(stories={"S1": {"status": "done"}}))

    assert _offer_and_run() == {"no_structure_change": 1}
    assert _filed() == []


def test_should_not_propose_while_another_proposal_for_the_repo_is_open(repo: Path, clone: Path):
    _records().put_manifest(DEFAULT_NAMESPACE, PREFIX + "20261210", {})
    _seed_source(_manifest())

    assert _offer_and_run() == {"proposal_open": 1}


# Refusals --------------------------------------------------------------


def test_should_not_propose_when_the_setting_is_off_by_default(checkout: Path, clone: Path):
    (checkout / "CLAUDE.md").write_text("rules\n")
    _seed_source(_manifest())

    assert _offer_and_run() == {"disabled": 1}
    assert _filed() == []


def test_should_not_propose_when_the_settings_read_fails(repo: Path, clone: Path, monkeypatch):
    def unreadable(*args, **kwargs):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr("pipeline.ci.effective_setting", unreadable)
    _seed_source(_manifest())

    assert _offer_and_run() == {"disabled": 1}
    assert _filed() == []


def test_should_not_propose_when_the_instructions_file_is_oversized(repo: Path, clone: Path):
    (repo / "CLAUDE.md").write_text("x" * (32 * 1024 + 1))
    _seed_source(_manifest())

    assert _offer_and_run() == {"instructions_unreadable": 1}
    assert _filed() == []


def test_should_not_propose_when_the_instructions_file_is_binary(repo: Path, clone: Path):
    (repo / "CLAUDE.md").write_bytes(b"rules\x00\x01")
    _seed_source(_manifest())

    assert _offer_and_run() == {"instructions_unreadable": 1}
    assert _filed() == []


def test_should_not_propose_when_repository_read_access_is_refused(clone: Path, monkeypatch):
    def refuse(repo_url):
        raise RepoReadRefused

    monkeypatch.setattr(rip_props, "read_root_kwargs", refuse)
    _enable_team()
    _seed_source(_manifest())

    assert _offer_and_run() == {"access_refused": 1}
    assert _filed() == []


def test_should_not_propose_when_the_url_is_not_allowed(clone: Path, monkeypatch):
    def refuse(repo_url):
        raise RepoUrlNotAllowed

    monkeypatch.setattr(rip_props, "read_root_kwargs", refuse)
    _enable_team()
    _seed_source(_manifest())

    assert _offer_and_run() == {"access_refused": 1}


def test_should_not_propose_without_a_clone(clone: Path, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        rip_props, "read_root_kwargs", lambda repo_url: {"root": str(tmp_path / "missing")}
    )
    _enable_team()
    _seed_source(_manifest())

    assert _offer_and_run() == {"not_available": 1}
    assert _filed() == []


def test_should_not_propose_for_a_plan_with_no_repository(repo: Path, clone: Path):
    _seed_source(_manifest(repo={"repo_url": ""}))

    assert _offer_and_run() == {"no_repository": 1}


def test_should_not_propose_for_a_plan_that_is_missing_from_the_store(repo: Path, clone: Path):
    assert _offer_and_run("gh-never-saved") == {"plan_missing": 1}


# Queue -----------------------------------------------------------------


def test_should_ignore_an_offer_for_a_proposal_plan(repo: Path, clone: Path):
    rip_props.offer(DEFAULT_NAMESPACE, TODAY_NAME)

    assert rip_props.run(NOW_TS) == {}


def test_should_drop_the_oldest_offer_when_the_queue_is_full(repo: Path, clone: Path, caplog):
    for n in range(rip_props._QUEUE.maxlen + 1):
        rip_props.offer(DEFAULT_NAMESPACE, f"plan-{n}")

    with caplog.at_level(logging.INFO):
        counts = rip_props.run(NOW_TS)

    assert counts == {"plan_missing": 5}
    considered = [r.plan for r in caplog.records if r.getMessage() == "repo instructions proposal considered"]
    assert considered == ["plan-1", "plan-2", "plan-3", "plan-4", "plan-5"]
    assert any(r.getMessage() == "repo instructions queue full" for r in caplog.records)


def test_should_consider_at_most_five_entries_per_run(repo: Path, clone: Path):
    for n in range(7):
        rip_props.offer(DEFAULT_NAMESPACE, f"plan-{n}")

    first = rip_props.run(NOW_TS)
    second = rip_props.run(NOW_TS)

    assert sum(first.values()) == rip_props.MAX_PER_TICK == 5
    assert sum(second.values()) == 2


def test_should_continue_after_one_entry_raises(repo: Path, clone: Path, tmp_path: Path, monkeypatch, caplog):
    secret = "/srv/private/path-should-not-leak"
    missing = str(tmp_path / "absent")

    def read(repo_url):
        if repo_url.endswith("/boom"):
            raise RuntimeError(secret)
        return {"root": missing}

    monkeypatch.setattr(rip_props, "read_root_kwargs", read)
    _seed_source(_manifest(repo={"repo_url": "https://github.com/acme/boom"}), "gh-boom")
    _seed_source(_manifest(repo={"repo_url": "https://github.com/acme/absent"}), "gh-absent")
    rip_props.offer(DEFAULT_NAMESPACE, "gh-boom")
    rip_props.offer(DEFAULT_NAMESPACE, "gh-absent")

    with caplog.at_level(logging.INFO):
        counts = rip_props.run(NOW_TS)

    assert counts == {"failed": 1, "not_available": 1}
    failed = [r for r in caplog.records if r.getMessage() == "repo instructions proposal failed"]
    assert [r.error_type for r in failed] == ["RuntimeError"]
    assert secret not in caplog.text


# Completion wiring -----------------------------------------------------


@pytest.fixture()
def completion(plan_dir: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(plan_completion, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr(plan_completion, "format_plan_summary", lambda *a, **k: "SUMMARY")
    offered: list[tuple[str, str]] = []
    monkeypatch.setattr(
        rip_props, "offer", lambda namespace, name: offered.append((namespace, name))
    )
    return offered


def _completed_manifest() -> dict:
    return {"stories": {"S1": {"status": "done"}}}


def test_should_offer_once_when_a_plan_completes(completion):
    manifest = _completed_manifest()

    assert plan_completion.notify_if_plan_completed(PLAN, manifest) is True
    assert plan_completion.notify_if_plan_completed(PLAN, manifest) is False

    assert completion == [(DEFAULT_NAMESPACE, PLAN)]


def test_should_not_offer_when_the_plan_was_already_completed(completion):
    _records().mark_plan_completed(DEFAULT_NAMESPACE, PLAN)

    assert plan_completion.notify_if_plan_completed(PLAN, _completed_manifest()) is False
    assert completion == []


def test_should_still_return_true_when_offer_raises(completion, monkeypatch, caplog):
    def boom(namespace, name):
        raise RuntimeError("queue broke")

    monkeypatch.setattr(rip_props, "offer", boom)

    with caplog.at_level(logging.WARNING):
        result = plan_completion.notify_if_plan_completed(PLAN, _completed_manifest())

    assert result is True
    assert any(r.error_type == "RuntimeError" for r in caplog.records if r.levelno == logging.WARNING)


# Tick wiring -----------------------------------------------------------


@pytest.fixture()
def intake_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(jira_intake, "run_jira_intake", lambda now: calls.append("jira"))
    monkeypatch.setattr(
        github_issues_intake, "run_github_issues_intake", lambda now: calls.append("github")
    )
    monkeypatch.setattr(intake_plugins, "run_intake_plugins", lambda now: calls.append("plugins"))
    return calls


def test_should_run_proposals_during_the_intake_phases(monkeypatch, intake_calls):
    monkeypatch.setattr(rip_props, "run", lambda now: intake_calls.append("proposals") or {})

    scheduler_tick.run_intake_phases()

    assert intake_calls == ["jira", "github", "plugins", "proposals"]


def test_should_keep_the_tick_running_when_proposals_raise(monkeypatch, intake_calls):
    def boom(now):
        raise RuntimeError("proposal store down")

    monkeypatch.setattr(rip_props, "run", boom)

    scheduler_tick.run_intake_phases()

    assert intake_calls == ["jira", "github", "plugins"]
