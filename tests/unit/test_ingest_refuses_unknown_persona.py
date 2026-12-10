"""A story persona must name a persona file that can be dispatched.

``ingest_plan`` and ``patch_story`` refuse a ``persona`` with no matching
``AGENTS_DIR/<name>.md`` file, and refuse the pipeline roles that are not story
personas (``code-reviewer``, ``overlord``, ``product-analyst``). Before this, the
mistake surfaced only at dispatch as ``FileNotFoundError: No persona named ...``.
"""

from __future__ import annotations

import json

import pytest

import pipeline.server  # noqa: F401
from pipeline import persistence as ppers
from pipeline import persona as pper
from pipeline import server as p
from pipeline import ticketing as pt

_PREFLIGHT = "Preflight: test fixture — not a real plan"
_INSTALLED = (
    "software-engineer",
    "security-engineer",
    "code-reviewer",
    "overlord",
    "product-analyst",
)


def _explode_plane(*a, **kw):
    raise AssertionError("Plane should not be called - PLANE_* env is unset in tests")


@pytest.fixture
def agents_dir(tmp_path, monkeypatch):
    d = tmp_path / "agents"
    d.mkdir()
    for name in _INSTALLED:
        (d / f"{name}.md").write_text(f'---\nname: "{name}"\n---\n\nBody.\n')
    monkeypatch.setattr(pper, "AGENTS_DIR", d)
    return d


@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    d = tmp_path / "plans"
    d.mkdir()
    monkeypatch.setattr(p, "PLAN_DIR", d)
    monkeypatch.setattr(ppers, "PLAN_DIR", d)
    monkeypatch.setattr(pt, "plane_request", _explode_plane)
    return d


def _story(summary="Do the thing", **extra):
    story = {
        "summary": summary,
        "key": f"K-{summary}",
        "agent_instructions": _PREFLIGHT + "\nImplement it.",
    }
    story.update(extra)
    return story


def _plan(tmp_path, *stories, epic="E1"):
    return {
        "repo_root": str(tmp_path),
        "epics": [{"summary": epic, "stories": list(stories)}],
    }


def _write_plan(plan_dir, plan_name, plan):
    (plan_dir / f"{plan_name}.json").write_text(json.dumps(plan))


def _manifest_path(plan_dir, plan_name):
    return plan_dir / f"{plan_name}.manifest.json"


# ---------------------------------------------------------------------------
# story_persona_names: the names a story may use
# ---------------------------------------------------------------------------
def test_story_persona_names_lists_sorted_story_personas(agents_dir):
    assert pper.story_persona_names() == ("security-engineer", "software-engineer")


def test_story_persona_names_excludes_pipeline_roles(agents_dir):
    names = pper.story_persona_names()
    for role in ("code-reviewer", "overlord", "product-analyst"):
        assert role not in names


def test_story_persona_names_skips_names_outside_the_pattern(agents_dir):
    # The pattern allows at most 64 characters, so a 64-character stem is kept
    # below and a 65-character one is dropped.
    (agents_dir / f"{'b' * 64}.md").write_text("x")
    (agents_dir / "Bad_Name.md").write_text("x")
    (agents_dir / "9lead.md").write_text("x")
    (agents_dir / f"{'a' * 65}.md").write_text("x")
    (agents_dir / "notes.txt").write_text("x")
    assert pper.story_persona_names() == (
        "b" * 64,
        "security-engineer",
        "software-engineer",
    )


def test_story_persona_names_is_empty_when_directory_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(pper, "AGENTS_DIR", tmp_path / "absent")
    assert pper.story_persona_names() == ()


# ---------------------------------------------------------------------------
# ingest_plan: refuse what cannot be dispatched
# ---------------------------------------------------------------------------
def test_ingest_refuses_unknown_persona_and_names_story_and_value(
    agents_dir, plan_dir, tmp_path
):
    _write_plan(
        plan_dir, "unknown",
        _plan(tmp_path, _story("Build API", persona="backend-engineer")),
    )

    result = p.ingest_plan("unknown")

    assert result["ok"] is False
    assert "Build API" in result["error"]
    assert "backend-engineer" in result["error"]
    assert "software-engineer" in result["error"]
    assert not _manifest_path(plan_dir, "unknown").exists()


@pytest.mark.parametrize("persona", ["code-reviewer", "overlord", "product-analyst"])
def test_ingest_refuses_pipeline_role_used_as_story_persona(
    agents_dir, plan_dir, tmp_path, persona
):
    _write_plan(plan_dir, "role", _plan(tmp_path, _story(persona=persona)))

    result = p.ingest_plan("role")

    assert result["ok"] is False
    assert persona in result["error"]
    assert not _manifest_path(plan_dir, "role").exists()


def test_ingest_accepts_mixed_case_persona_that_has_a_file(
    agents_dir, plan_dir, tmp_path
):
    _write_plan(
        plan_dir, "mixed",
        _plan(tmp_path, _story(persona="Software-Engineer")),
    )

    result = p.ingest_plan("mixed")

    assert result["ok"] is True


@pytest.mark.parametrize(
    "story_fields",
    [{}, {"persona": None}, {"persona": ""}],
    ids=["absent", "none", "empty-string"],
)
def test_ingest_accepts_story_without_a_persona(
    agents_dir, plan_dir, tmp_path, story_fields
):
    _write_plan(plan_dir, "generic", _plan(tmp_path, _story(**story_fields)))

    result = p.ingest_plan("generic")

    assert result["ok"] is True


@pytest.mark.parametrize("persona", [5, ["software-engineer"], {"name": "x"}])
def test_ingest_refuses_non_string_persona_without_raising(
    agents_dir, plan_dir, tmp_path, persona
):
    _write_plan(plan_dir, "typed", _plan(tmp_path, _story(persona=persona)))

    result = p.ingest_plan("typed")

    assert result["ok"] is False
    assert "Do the thing" in result["error"]
    assert not _manifest_path(plan_dir, "typed").exists()


def test_ingest_accepts_any_persona_when_no_persona_files_are_installed(
    tmp_path, plan_dir, monkeypatch
):
    empty = tmp_path / "no-agents"
    empty.mkdir()
    monkeypatch.setattr(pper, "AGENTS_DIR", empty)
    _write_plan(
        plan_dir, "bare",
        _plan(tmp_path, _story(persona="backend-engineer")),
    )

    result = p.ingest_plan("bare")

    assert result["ok"] is True


def test_ingest_checks_only_the_epics_it_ingests(agents_dir, plan_dir, tmp_path):
    plan = {
        "repo_root": str(tmp_path),
        "epics": [
            {"summary": "E1", "stories": [_story("Good", persona="software-engineer")]},
            {"summary": "E2", "stories": [_story("Bad", persona="backend-engineer")]},
        ],
    }
    _write_plan(plan_dir, "split", plan)

    result = p.ingest_plan("split", only_epics=["E1"])

    assert result["ok"] is True


# ---------------------------------------------------------------------------
# patch_story: the same rule, and a refusal leaves the story unchanged
# ---------------------------------------------------------------------------
def _seed_manifest(plan_dir, plan_name):
    manifest = {
        "epics": {},
        "stories": {"s1": {"summary": "do the thing", "status": "todo", "persona": "software-engineer"}},
        "repo_root": "/tmp",
    }
    _manifest_path(plan_dir, plan_name).write_text(json.dumps(manifest, indent=2))


def test_patch_story_refuses_unknown_persona_and_leaves_manifest_unchanged(
    agents_dir, plan_dir
):
    _seed_manifest(plan_dir, "p1")
    before = _manifest_path(plan_dir, "p1").read_bytes()

    result = p.PipelineService().patch_story("p1", "s1", {"persona": "backend-engineer"})

    assert result["ok"] is False
    assert "backend-engineer" in result["error"]
    assert "software-engineer" in result["error"]
    assert _manifest_path(plan_dir, "p1").read_bytes() == before


def test_patch_story_refuses_pipeline_role_as_persona(agents_dir, plan_dir):
    _seed_manifest(plan_dir, "p1")
    before = _manifest_path(plan_dir, "p1").read_bytes()

    result = p.PipelineService().patch_story("p1", "s1", {"persona": "code-reviewer"})

    assert result["ok"] is False
    assert _manifest_path(plan_dir, "p1").read_bytes() == before


def test_patch_story_accepts_installed_persona(agents_dir, plan_dir):
    _seed_manifest(plan_dir, "p1")

    result = p.PipelineService().patch_story("p1", "s1", {"persona": "security-engineer"})

    assert result["ok"] is True
    manifest = json.loads(_manifest_path(plan_dir, "p1").read_text())
    assert manifest["stories"]["s1"]["persona"] == "security-engineer"
