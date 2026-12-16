"""The draft plan that proposes an update to a repository's agent instructions.

Filing goes through the real ``save_plan`` and ``ingest_plan`` path, so the
approval gate and ownership resolution run as they do for any plan. Only the
clone boundary is stubbed: ``read_root_kwargs`` names a directory the test
writes, and ``repo_clone.ensure_clone`` puts a README-only repository where
ingest looks for it.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.identity import Principal
from pipeline import ingest as ingest_mod

# pipeline.server must load before pipeline.ingest (see
# tests/unit/test_intake_plan_delegate.py for the import-cycle note).
from pipeline import repo_clone, server, service
from pipeline import repo_instructions_plan as rip
from pipeline.actor import bind_principal
from pipeline.repo_read_access import RepoReadRefused, RepoUrlNotAllowed
from pipeline.repo_structure import REASONS
from pipeline.settings_registry import LAYERS, REGISTRY
from pipeline.store_records import DEFAULT_NAMESPACE
from pipeline.workspace import ALLOWED_REPO_ROOTS_ENV

TEAM = "alpha"
TEAM_NAMESPACE = "acme/beta"
REPO_URL = "https://github.com/acme/widget"
IDENTITY = "github.com/acme/widget"
OTHER_IDENTITY = "github.com/acme/other"
TODAY = datetime(2026, 12, 16, 9, 30, tzinfo=UTC)
YESTERDAY = "20261215"
PREFIX = rip.proposal_prefix(IDENTITY)
TODAY_NAME = PREFIX + "20261216"
APPROVAL_ENV = "PIPELINE_PLAN_APPROVAL"


class _RecordingProvider:
    def create_epic(self, summary: str):
        return None

    def create_story(self, summary, description, epic_id, agent):
        return None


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
    monkeypatch.setattr(ingest_mod, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr(service.wake, "after", lambda name, reason, result: result)
    monkeypatch.setattr(
        "pipeline.ticketing.get_ticket_provider", lambda: _RecordingProvider()
    )
    return managed


def _records():
    return server._store.records()


def _seed(
    namespace: str, name: str, manifest: dict, *, completed: bool = False
) -> None:
    records = _records()
    records.put_manifest(namespace, name, manifest)
    if completed:
        records.mark_plan_completed(namespace, name)


class _Namespaces:
    """The store reads ``open_proposal`` makes, across several namespaces."""

    def __init__(self, plans: dict[str, dict[str, dict]], completed=()):
        self._plans = plans
        self._completed = set(completed)

    def list_namespaces(self) -> list[str]:
        return list(self._plans)

    def list_plans(self, namespace: str) -> list[str]:
        return list(self._plans.get(namespace, {}))

    def get_manifest(self, namespace: str, name: str) -> dict | None:
        return self._plans.get(namespace, {}).get(name)

    def is_plan_completed(self, namespace: str, name: str) -> bool:
        return (namespace, name) in self._completed


def _manifest(name: str) -> dict:
    manifest = _records().get_manifest(DEFAULT_NAMESPACE, name)
    assert manifest is not None
    return manifest


def _update_plan(**overrides) -> dict:
    options = {
        "files": ("CLAUDE.md",),
        "source_plan": "gh-widget-5",
        "reasons": ["package_added"],
        "paths": ["services/api/"],
        "team": TEAM,
        "repo": {"repo_url": REPO_URL},
        "owner": None,
    }
    options.update(overrides)
    return rip.build_update_plan(**options)


def _instructions(plan: dict) -> str:
    return plan["epics"][0]["stories"][0]["agent_instructions"]


def _path_lines(plan: dict) -> list[str]:
    return [line for line in _instructions(plan).splitlines() if line.startswith("- ")]


def _read_root(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    monkeypatch.setattr(rip, "read_root_kwargs", lambda repo_url: {"root": str(root)})


# Registry ---------------------------------------------------------------


def test_should_register_repo_instructions_proposals_as_an_off_by_default_bool_pref():
    key = REGISTRY["repo_instructions_proposals"]
    assert (key.kind, key.type, key.safe_value, key.legacy_env) == (
        "pref",
        "bool",
        False,
        "",
    )


def test_should_accept_the_key_at_every_layer():
    assert set(REGISTRY["repo_instructions_proposals"].allowed_layers) == set(LAYERS)


def test_should_refuse_a_non_bool_value():
    key = REGISTRY["repo_instructions_proposals"]
    assert key.accepts(True) is True
    assert key.accepts("on") is False
    assert key.accepts(1) is False


# Plan builders ----------------------------------------------------------


def test_should_build_an_update_plan_whose_only_file_is_claude_md():
    plan = _update_plan()

    story = plan["epics"][0]["stories"][0]
    assert story["files"] == ["CLAUDE.md"]
    assert "AGENTS.md" not in _instructions(plan)
    assert story["summary"] == (
        "Update CLAUDE.md after plan gh-widget-5 changed the repository's structure"
    )


def test_should_list_both_files_when_both_exist():
    plan = _update_plan(files=("CLAUDE.md", "AGENTS.md"))

    story = plan["epics"][0]["stories"][0]
    assert story["files"] == ["CLAUDE.md", "AGENTS.md"]
    assert "Edit only CLAUDE.md, AGENTS.md; change no other file." in _instructions(
        plan
    )


def test_should_drop_unknown_reason_tokens():
    plan = _update_plan(reasons=["package_added", "made_up_reason"])

    text = _instructions(plan)
    assert "a package was added." in text
    assert "made_up_reason" not in text


def test_should_remove_backticks_and_control_characters_from_paths():
    plan = _update_plan(paths=["src/`x`\n\x07end/"])

    assert _path_lines(plan) == ["- src/xend/"]


def test_should_cut_each_path_at_200_characters():
    plan = _update_plan(paths=["a" * 250])

    assert _path_lines(plan) == ["- " + "a" * 200]


def test_should_cap_paths_at_20():
    plan = _update_plan(paths=[f"dir{n}/" for n in range(25)])

    assert len(_path_lines(plan)) == 20


def test_should_omit_owner_when_none():
    plan = _update_plan(owner=None)

    assert "owner" not in plan
    assert plan["delegates"] == []
    assert plan["team"] == TEAM
    assert plan["repo_url"] == REPO_URL


def test_should_record_the_owner_when_one_is_given():
    plan = _update_plan(owner="alice")

    assert plan["owner"] == "alice"


def test_should_name_every_reason_the_structure_module_reports():
    assert set(rip.REASON_TEXT) == set(REASONS)


def test_should_build_a_first_draft_plan_for_agents_md_only():
    plan = rip.build_first_draft_plan(
        team=TEAM, repo={"repo_url": REPO_URL}, owner=None
    )

    story = plan["epics"][0]["stories"][0]
    assert story["files"] == ["AGENTS.md"]
    assert story["summary"] == "Write a first AGENTS.md for this repository"
    assert "AGENTS.md" in story["agent_instructions"]
    assert "CLAUDE.md" not in story["agent_instructions"]


def test_should_never_name_claude_md_in_a_first_draft_plan():
    plan = rip.build_first_draft_plan(
        team=TEAM, repo={"repo_url": REPO_URL}, owner=None
    )

    assert "CLAUDE.md" not in json.dumps(plan)


# Filing -----------------------------------------------------------------


def test_should_file_a_pending_approval_plan_when_the_approval_gate_is_on(clone):
    plan = rip.build_first_draft_plan(
        team=TEAM, repo={"repo_url": REPO_URL}, owner=None
    )

    result = rip.propose(plan, IDENTITY, records=_records(), now=TODAY)

    assert result == {"ok": True, "outcome": "proposed", "plan": TODAY_NAME}
    assert _manifest(TODAY_NAME)["approval"]["status"] == "pending_approval"


def test_should_answer_proposal_open_when_another_namespace_holds_an_open_proposal_for_the_repo(
    monkeypatch: pytest.MonkeyPatch,
):
    other_team = {TEAM_NAMESPACE: {PREFIX + "20261210": {"repo_url": REPO_URL}}}
    plan = rip.build_first_draft_plan(
        team=TEAM, repo={"repo_url": REPO_URL}, owner=None
    )

    result = rip.propose(plan, IDENTITY, records=_Namespaces(other_team), now=TODAY)

    assert result == {"ok": True, "outcome": "proposal_open"}


def test_should_not_count_another_repositorys_proposal_as_open():
    other_repo = {TEAM_NAMESPACE: {rip.proposal_prefix(OTHER_IDENTITY) + YESTERDAY: {}}}

    assert rip.open_proposal(_Namespaces(other_repo), IDENTITY) is None


def test_should_allow_a_new_proposal_after_the_last_one_completed(clone):
    _seed(DEFAULT_NAMESPACE, PREFIX + YESTERDAY, {}, completed=True)
    plan = rip.build_first_draft_plan(
        team=TEAM, repo={"repo_url": REPO_URL}, owner=None
    )

    result = rip.propose(plan, IDENTITY, records=_records(), now=TODAY)

    assert result == {"ok": True, "outcome": "proposed", "plan": TODAY_NAME}


def test_should_allow_a_new_proposal_after_changes_were_requested(clone):
    _seed(
        DEFAULT_NAMESPACE,
        PREFIX + YESTERDAY,
        {"approval": {"status": "changes_requested"}},
    )
    plan = rip.build_first_draft_plan(
        team=TEAM, repo={"repo_url": REPO_URL}, owner=None
    )

    result = rip.propose(plan, IDENTITY, records=_records(), now=TODAY)

    assert result["outcome"] == "proposed"


def test_should_answer_proposal_exists_today(clone):
    _seed(DEFAULT_NAMESPACE, TODAY_NAME, {}, completed=True)
    plan = rip.build_first_draft_plan(
        team=TEAM, repo={"repo_url": REPO_URL}, owner=None
    )

    result = rip.propose(plan, IDENTITY, records=_records(), now=TODAY)

    assert result == {"ok": True, "outcome": "proposal_exists_today"}


def test_should_report_the_failed_save_stage_without_echoing_the_error(
    clone, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        service.PipelineService,
        "save_plan",
        lambda self, name, plan_json: {"ok": False, "error": "leaked-detail-xyz"},
    )
    plan = rip.build_first_draft_plan(
        team=TEAM, repo={"repo_url": REPO_URL}, owner=None
    )

    result = rip.propose(plan, IDENTITY, records=_records(), now=TODAY)

    assert result == {"ok": False, "outcome": "failed", "stage": "save"}
    assert "leaked-detail-xyz" not in repr(result)


def test_should_report_the_failed_ingest_stage_without_echoing_the_error(
    clone, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        service.PipelineService,
        "ingest_plan",
        lambda self, name, *a, **k: {"ok": False, "error": "leaked-detail-xyz"},
    )
    plan = rip.build_first_draft_plan(
        team=TEAM, repo={"repo_url": REPO_URL}, owner=None
    )

    result = rip.propose(plan, IDENTITY, records=_records(), now=TODAY)

    assert result == {"ok": False, "outcome": "failed", "stage": "ingest"}
    assert "leaked-detail-xyz" not in repr(result)


def test_should_return_the_open_proposal_name_from_another_namespace():
    other_team = {TEAM_NAMESPACE: {PREFIX + "20261210": {}}}

    assert rip.open_proposal(_Namespaces(other_team), IDENTITY) == PREFIX + "20261210"


# propose_first_draft ----------------------------------------------------


def test_should_answer_already_present_when_claude_md_exists(
    clone, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "CLAUDE.md").write_text("rules\n")
    _read_root(monkeypatch, tmp_path)

    result = rip.propose_first_draft(
        repo_url=REPO_URL, team=TEAM, records=_records(), now=TODAY
    )

    assert result == {"ok": True, "outcome": "already_present", "files": ["CLAUDE.md"]}


def test_should_answer_already_present_when_only_agents_md_exists(
    clone, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "AGENTS.md").write_text("rules\n")
    _read_root(monkeypatch, tmp_path)

    result = rip.propose_first_draft(
        repo_url=REPO_URL, team=TEAM, records=_records(), now=TODAY
    )

    assert result == {"ok": True, "outcome": "already_present", "files": ["AGENTS.md"]}


def test_should_answer_already_present_when_claude_md_is_oversized(
    clone, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "CLAUDE.md").write_text("x" * (32 * 1024 + 1))
    _read_root(monkeypatch, tmp_path)

    result = rip.propose_first_draft(
        repo_url=REPO_URL, team=TEAM, records=_records(), now=TODAY
    )

    assert result == {"ok": True, "outcome": "already_present", "files": ["CLAUDE.md"]}
    assert _records().list_plans(DEFAULT_NAMESPACE) == []


@pytest.mark.parametrize("refusal", [RepoReadRefused, RepoUrlNotAllowed])
def test_should_answer_access_refused_when_the_read_is_refused(
    clone, monkeypatch: pytest.MonkeyPatch, refusal
):
    def refuse(repo_url):
        raise refusal

    monkeypatch.setattr(rip, "read_root_kwargs", refuse)

    result = rip.propose_first_draft(
        repo_url=REPO_URL, team=TEAM, records=_records(), now=TODAY
    )

    assert result == {"ok": False, "outcome": "access_refused"}


def test_should_answer_not_available_without_a_clone(
    clone, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _read_root(monkeypatch, tmp_path / "missing")

    result = rip.propose_first_draft(
        repo_url=REPO_URL, team=TEAM, records=_records(), now=TODAY
    )

    assert result == {"ok": False, "outcome": "not_available"}


def test_should_answer_invalid_repository_for_a_malformed_url(clone):
    result = rip.propose_first_draft(
        repo_url="https://github.com/acme", team=TEAM, records=_records(), now=TODAY
    )

    assert result == {"ok": False, "outcome": "invalid_repository"}


def test_should_file_a_first_draft_owned_by_the_calling_principal(
    clone, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _read_root(monkeypatch, tmp_path)

    with bind_principal(Principal(subject="alice", auth_method="token")):
        result = rip.propose_first_draft(
            repo_url=REPO_URL, team=TEAM, records=_records(), now=TODAY
        )

    assert result == {"ok": True, "outcome": "proposed", "plan": TODAY_NAME}
    manifest = _manifest(TODAY_NAME)
    assert manifest["owner"] == "alice"
    assert manifest["delegates"] == []


# proposals_enabled ------------------------------------------------------


def test_should_enable_proposals_when_a_team_layer_turns_them_on(clone):
    _records().put_settings(
        DEFAULT_NAMESPACE,
        "team",
        TEAM,
        "",
        {"repo_instructions_proposals": True},
        [],
        "ops",
        None,
    )

    assert rip.proposals_enabled({"team": TEAM, "repo_url": REPO_URL}) is True


def test_should_leave_proposals_off_by_default(clone):
    assert rip.proposals_enabled({"team": TEAM, "repo_url": REPO_URL}) is False


def test_should_fail_closed_when_the_settings_read_raises(
    clone, monkeypatch: pytest.MonkeyPatch
):
    def unreadable(*args, **kwargs):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr("pipeline.ci.effective_setting", unreadable)

    assert rip.proposals_enabled({"team": TEAM, "repo_url": REPO_URL}) is False
