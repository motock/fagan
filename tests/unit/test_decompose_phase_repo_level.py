"""``decompose`` context phase is honored only in a repository's ``.fagan.json``.

Regression guard for the bug where the validator's allow-list lacked
``decompose``, so every ``.fagan.json`` naming it was refused. ADR 0005
decision 6: decompose runs before a plan exists, so only repo-level
configuration may name the phase.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# pipeline.server must load before pipeline.ingest (circular import order).
import pipeline.server as p
from pipeline import context_sources as ctxsrc
from pipeline import ingest as ingest_mod
from pipeline import org_context_hook, planner
from pipeline import persistence as ppers
from pipeline.repo_config import RepoConfigError, load_repo_config

GOAL = "Build a CLI todo app."
GUIDE = "Repo guidance for decomposition."
REPO_ONLY_ERROR = "is honored only in a repository's .fagan.json"


@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    d = tmp_path / "plans"
    d.mkdir()
    monkeypatch.setattr(p, "PLAN_DIR", d)
    monkeypatch.setattr(ppers, "PLAN_DIR", d)
    monkeypatch.setenv("PIPELINE_BACKEND_DISPATCH", "claude")
    monkeypatch.delenv("PIPELINE_CONTEXT_CONFIG", raising=False)
    wt = tmp_path / "worktrees"
    wt.mkdir()
    monkeypatch.setattr(p, "WORKTREE_ROOT", wt)

    class _Provider:
        enabled = False

        def create_epic(self, summary):
            return None

        def create_story(self, summary, description, epic_id, agent):
            return None

    monkeypatch.setattr("pipeline.ticketing.get_ticket_provider", lambda: _Provider())
    monkeypatch.setattr(ingest_mod, "_notify_user", lambda *a, **k: None)
    return d


def _source(**overrides) -> dict:
    source = {
        "name": "guide",
        "provider": "dir",
        "uri": "/mnt/org/guide",
        "phases": ["dispatch"],
    }
    source.update(overrides)
    return source


def _repo(tmp_path: Path, fagan: dict) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".fagan.json").write_text(json.dumps({"test_cmd": ["true"], **fagan}))
    return repo


def _docs_repo(tmp_path: Path, *, phases=("decompose",), uri=None, required=True) -> Path:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "g.md").write_text(GUIDE)
    source = {
        "name": "guide",
        "provider": "dir",
        "uri": uri or str(docs),
        "phases": list(phases),
        "required": required,
    }
    (tmp_path / ".fagan.json").write_text(json.dumps({"context": {"sources": [source]}}))
    return tmp_path


def _write_plan(plan_dir: Path, repo_root: Path, context=None) -> None:
    story = {"summary": "s1", "agent_instructions": "Do it.", "key": "DP-1"}
    plan = {
        "repo_root": str(repo_root),
        "epics": [{"summary": "E1", "stories": [story]}],
    }
    if context is not None:
        plan["context"] = context
    (plan_dir / "dpplan.json").write_text(json.dumps(plan))


def _ingest() -> dict:
    return ingest_mod._ingest_plan_impl("dpplan", None, False)


def _sources(plan_dir: Path) -> dict:
    manifest = json.loads((plan_dir / "dpplan.manifest.json").read_text())
    return {s["name"]: s for s in manifest["context"]["sources"]}


def _sent_request(**kwargs):
    backend = MagicMock()
    backend.complete.return_value = "{}"
    with patch.object(planner.backend, "get_backend", return_value=backend):
        result = planner._run_decompose_detailed(GOAL, **kwargs)
    return backend, result


# Reproducing tests: these fail on the unfixed tree.


def test_should_load_a_repo_config_whose_source_lists_decompose(tmp_path):
    repo = _docs_repo(tmp_path)

    config = load_repo_config(repo)

    assert config["context"]["sources"][0]["phases"] == ["decompose"]


def test_should_append_a_repo_decompose_source_after_the_goal(tmp_path):
    backend, _ = _sent_request(repo_root=str(_docs_repo(tmp_path)))

    sent = backend.complete.call_args.args[0]
    assert sent.startswith(GOAL)
    assert sent.index(GOAL) < sent.index(GUIDE)


def test_should_ingest_a_plan_for_a_repo_whose_fagan_json_lists_decompose(plan_dir, tmp_path):
    repo = _repo(tmp_path, {"context": {"sources": [_source(phases=["dispatch", "decompose"])]}})
    _write_plan(plan_dir, repo)

    assert _ingest()["ok"] is True


# Behaviour: ingest merges repo sources without the repo-only phase.


def test_should_store_a_merged_repo_source_without_the_decompose_phase(plan_dir, tmp_path):
    repo = _repo(tmp_path, {"context": {"sources": [_source(phases=["dispatch", "decompose"])]}})
    _write_plan(plan_dir, repo)

    assert _ingest()["ok"] is True

    source = _sources(plan_dir)["guide"]
    assert source["phases"] == ["dispatch"]
    assert source["origin"] == "repo"


def test_should_not_store_a_decompose_only_repo_source_in_the_manifest(plan_dir, tmp_path):
    repo = _repo(tmp_path, {"context": {"sources": [_source(phases=["decompose"])]}})
    _write_plan(plan_dir, repo)

    assert _ingest()["ok"] is True

    manifest = json.loads((plan_dir / "dpplan.manifest.json").read_text())
    assert "context" not in manifest


def test_should_keep_decompose_in_phases_when_normalizing_at_repo_level():
    context = {"sources": [_source(phases=["dispatch", "decompose"])]}

    normalized = ctxsrc.normalize_context_sources(context, repo_level=True)

    assert normalized[0]["phases"] == ["dispatch", "decompose"]


def test_should_not_mutate_sources_passed_to_without_repo_only_phases():
    sources = [_source(phases=["dispatch", "decompose"]), _source(name="only", phases=["decompose"])]
    original = copy.deepcopy(sources)

    result = ctxsrc.without_repo_only_phases(sources)

    assert sources == original
    assert result is not sources
    assert all(new is not old for new, old in zip(result, sources, strict=False))


# Negative and boundary cases.


def test_should_reject_decompose_in_a_plan_context():
    errors = ctxsrc.validate_context_config({"sources": [_source(phases=["decompose"])]})

    assert errors
    assert REPO_ONLY_ERROR in errors[0]


def test_should_reject_a_plan_whose_own_context_lists_decompose_at_ingest(plan_dir, tmp_path):
    _write_plan(plan_dir, _repo(tmp_path, {}), {"sources": [_source(phases=["decompose"])]})

    result = _ingest()

    assert result["ok"] is False
    assert REPO_ONLY_ERROR in result["error"]
    assert not (plan_dir / "dpplan.manifest.json").exists()


def test_should_reject_decompose_in_the_org_context_file(plan_dir, tmp_path, monkeypatch):
    org_file = tmp_path / "org-context.json"
    org_file.write_text(json.dumps({"sources": [_source(phases=["decompose"])]}))
    monkeypatch.setenv("PIPELINE_CONTEXT_CONFIG", str(org_file))
    _write_plan(plan_dir, _repo(tmp_path, {}))

    result = _ingest()

    assert result["ok"] is False
    assert "PIPELINE_CONTEXT_CONFIG" in result["error"]
    assert REPO_ONLY_ERROR in result["error"]
    assert not (plan_dir / "dpplan.manifest.json").exists()


def test_should_reject_decompose_from_the_org_context_provider():
    errors = org_context_hook._source_errors([_source(phases=["decompose"])])

    assert errors
    assert REPO_ONLY_ERROR in errors[0]


def test_should_still_reject_an_unknown_phase_in_a_repo_config(tmp_path):
    repo = _docs_repo(tmp_path, phases=("planner",))

    with pytest.raises(RepoConfigError, match="unsupported phase 'planner'") as excinfo:
        load_repo_config(repo)

    assert "'decompose'" in str(excinfo.value)


def test_should_still_reject_overlord_in_a_repo_config(tmp_path):
    repo = _docs_repo(tmp_path, phases=("overlord",))

    with pytest.raises(RepoConfigError, match="unsupported phase 'overlord'"):
        load_repo_config(repo)


def test_should_still_reject_empty_phases_in_a_repo_config(tmp_path):
    repo = _docs_repo(tmp_path, phases=())

    with pytest.raises(RepoConfigError, match="phases must be a non-empty list"):
        load_repo_config(repo)


def test_should_still_fail_decompose_when_a_required_repo_source_is_missing(tmp_path):
    repo = _docs_repo(tmp_path, uri=str(tmp_path / "missing"))

    backend, (text, error) = _sent_request(repo_root=str(repo))

    assert text is None
    assert error.startswith("context error: required context source failed")
    backend.complete.assert_not_called()

