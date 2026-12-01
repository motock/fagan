"""A re-ingest with overwrite=True replaces the plan and still saves over the stored revision.

``overwrite`` discards the stored stories, but the ingest loaded the stored copy
under the plan lock. Its save must be checked against that revision, so an
overwrite of an ingested plan succeeds and advances the revision.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

# pipeline.server must load before pipeline.ingest (see test_ingest_keyless_reingest.py).
import pipeline.server as p
from pipeline import ingest as ingest_mod
from pipeline import persistence as ppers
from pipeline.actor import current_namespace

PLAN = "rev-ingest"


class _DisabledProvider:
    """A ticket provider that is off: no ids issued, no side effects."""

    enabled = False

    def create_epic(self, summary: str):
        return None

    def create_story(self, summary, description, epic_id, agent):
        return None


@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    d = tmp_path / "plans"
    d.mkdir()
    monkeypatch.setattr(p, "PLAN_DIR", d)
    monkeypatch.setattr(ppers, "PLAN_DIR", d)
    monkeypatch.setenv("PIPELINE_BACKEND_DISPATCH", "claude")
    monkeypatch.setattr("pipeline.ticketing.get_ticket_provider", lambda: _DisabledProvider())
    monkeypatch.setattr(ingest_mod, "_notify_user", lambda *a, **k: None)
    return d


def _ingest(repo_root: Path, overwrite: bool) -> dict:
    """Stage the draft a full ingest consumes, then ingest it."""
    story = {"summary": "A", "key": "S1", "agent_instructions": "Do the thing."}
    plan = {"name": PLAN, "repo_root": str(repo_root), "epics": [{"summary": "E1", "stories": [story]}]}
    p._store.records().put_plan_draft(current_namespace(), PLAN, plan)
    return ingest_mod._ingest_plan_impl(PLAN, None, overwrite)


def _stored_revision(plan_dir: Path) -> int:
    return json.loads((plan_dir / f"{PLAN}.manifest.json").read_text())["revision"]


def test_overwrite_reingest_of_an_ingested_plan_succeeds(plan_dir, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    assert _ingest(repo, overwrite=False).get("ok") is not False

    result = _ingest(repo, overwrite=True)

    assert result.get("ok") is not False, result
    assert _stored_revision(plan_dir) == 2


def test_plain_reingest_of_an_ingested_plan_advances_the_revision(plan_dir, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _ingest(repo, overwrite=False)

    _ingest(repo, overwrite=False)

    assert _stored_revision(plan_dir) == 2
