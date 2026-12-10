"""A story records which persona text it ran with (shipped, tenant, or fallback).

The dispatch spec carries ``persona_provenance`` for the persona it was built
from; the dispatch stores it on the story when the agent launches, and each
review stores its persona's provenance beside its verdict. The provenance names
the source, scope, version and digest of the text, never the text itself.
"""
# ruff: noqa: F811 - the shared dispatch fixtures are imported for use as
# same-named test parameters; ruff flags that pattern as a redefinition.

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

import pytest

from app.plugin_loader import ALLOWLIST_ENV
from pipeline import persona as pper
from pipeline.persona_source import MARKER, PERSONA_PLUGIN_ENV
from tests.unit.test_dispatch_model_override_behaviour import (  # noqa: F401 - fixtures
    _arm_dispatch,
    _make_origin_and_repo,
    _make_resumed_worktree,
    _read_story,
    _story,
    _write_manifest,
    agents_dir,
    plan_dir,
    worktree_root,
)

_SHIPPED_GUIDANCE = "Shipped guidance for the software engineer."
_SHIPPED_CONTRACT = "## Working in the pipeline\n\nReport scope conflicts plainly."
_TENANT_GUIDANCE = "Tenant team guidance: prefer the house style."
_SHA_RE = re.compile(r"[0-9a-f]{64}")

_PROVIDER = """\
class Provider:
    def persona_guidance(self, namespace, name):
{body}


def build():
    return Provider()
"""


@pytest.fixture(autouse=True)
def _no_provider_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PERSONA_PLUGIN_ENV, raising=False)
    monkeypatch.delenv(ALLOWLIST_ENV, raising=False)


@pytest.fixture
def shipped_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "agents"
    d.mkdir()
    (d / "software-engineer.md").write_text(
        '---\nname: "software-engineer"\nmodel: sonnet\n---\n\n'
        f"{_SHIPPED_GUIDANCE}\n\n{MARKER}\n\n{_SHIPPED_CONTRACT}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pper, "AGENTS_DIR", d)
    return d


def _select_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    """Install a fresh persona provider module whose persona_guidance runs *body*."""
    name = "persona_provider_" + uuid.uuid4().hex
    (tmp_path / f"{name}.py").write_text(_PROVIDER.format(body=body), encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv(PERSONA_PLUGIN_ENV, f"{name}:build")
    monkeypatch.setenv(ALLOWLIST_ENV, name)


def _answer(guidance: str, version: int, scope: str) -> str:
    return (
        f"        return {{'guidance': {guidance!r}, 'version': {version}, "
        f"'scope': {scope!r}}}"
    )


def _story_for(persona: str | None = "software-engineer") -> dict:
    story = {"summary": "Add thing", "agent_instructions": "Build it."}
    if persona is not None:
        story["persona"] = persona
    return story


def _spec(story: dict | None = None) -> dict:
    return pper._build_dispatch_command(story or _story_for(), "PIPE-1")


def test_shipped_persona_spec_records_shipped_provenance(shipped_dir):
    provenance = _spec()["persona_provenance"]

    assert provenance["name"] == "software-engineer"
    assert provenance["source"] == "shipped"
    assert provenance["version"] is None
    assert provenance["scope"] is None
    assert _SHA_RE.fullmatch(provenance["sha"])


def test_team_version_three_records_tenant_provenance_with_its_own_sha(
    shipped_dir, tmp_path, monkeypatch
):
    shipped_sha = _spec()["persona_provenance"]["sha"]
    _select_provider(tmp_path, monkeypatch, _answer(_TENANT_GUIDANCE, 3, "team"))

    provenance = _spec()["persona_provenance"]

    assert provenance["source"] == "tenant"
    assert provenance["scope"] == "team"
    assert provenance["version"] == 3
    assert _SHA_RE.fullmatch(provenance["sha"])
    assert provenance["sha"] != shipped_sha


def test_story_without_persona_has_no_provenance_and_no_system_prompt(shipped_dir):
    spec = _spec(_story_for(persona=None))

    assert spec["persona_provenance"] is None
    assert spec["system"] is None


def test_unknown_persona_is_refused_and_records_nothing(shipped_dir):
    with pytest.raises(FileNotFoundError):
        _spec(_story_for(persona="no-such-persona"))


def test_provenance_never_contains_the_persona_body(shipped_dir, tmp_path, monkeypatch):
    _select_provider(tmp_path, monkeypatch, _answer(_TENANT_GUIDANCE, 3, "team"))
    spec = _spec()

    dumped = json.dumps(spec["persona_provenance"])

    assert _TENANT_GUIDANCE not in dumped
    assert _SHIPPED_CONTRACT not in dumped
    assert set(spec["persona_provenance"]) == {"name", "source", "scope", "version", "sha"}


def test_provider_failure_records_shipped_fallback(shipped_dir, tmp_path, monkeypatch):
    _select_provider(tmp_path, monkeypatch, "            raise RuntimeError('down')")

    provenance = _spec()["persona_provenance"]

    assert provenance["source"] == "shipped_fallback"
    assert provenance["version"] is None
    assert _SHA_RE.fullmatch(provenance["sha"])


def test_dispatch_stores_the_spec_provenance_on_the_story(
    plan_dir, worktree_root, agents_dir, monkeypatch, tmp_path,
):
    from pipeline import server as p

    _origin, repo, branch = _make_origin_and_repo(tmp_path)
    _make_resumed_worktree(tmp_path, worktree_root, repo, branch, "S1")
    _arm_dispatch(
        monkeypatch, tmp_path, plan_dir, repo, branch, "prov1", "S1",
        _story(persona="software-engineer"),
    )
    expected = pper._build_dispatch_command(
        _story(persona="software-engineer"), "S1"
    )["persona_provenance"]

    result = p.dispatch_story("prov1", "S1")

    assert result["ok"] is True, result
    assert _read_story(plan_dir, "prov1", "S1")["persona_provenance"] == expected


def test_review_stores_code_reviewer_provenance_on_the_story(
    plan_dir, agents_dir, monkeypatch, tmp_path,
):
    from app import backend
    from pipeline import pr as _pr_owner
    from pipeline import server as p

    class _Driver:
        def complete(self, prompt, **kw):
            return "VERDICT: APPROVE"

    (agents_dir / "code-reviewer.md").write_text(
        '---\nname: "code-reviewer"\nmodel: sonnet\n---\n\nReviewer body.\n'
    )
    monkeypatch.setattr(backend, "get_backend", lambda role, name=None: _Driver())
    monkeypatch.setattr(_pr_owner, "_open_pr", lambda *a, **k: None)
    story = {
        "summary": "Add thing",
        "status": "tests_passed",
        "worktree": str(tmp_path / "wt"),
        "risk": "low",
    }
    _write_manifest(plan_dir, "rev1", {"S1": story})

    p.review_story("rev1", "S1")

    recorded = json.loads((plan_dir / "rev1.manifest.json").read_text())["stories"]["S1"]
    assert recorded["review_persona_provenance"]["name"] == "code-reviewer"
    assert recorded["review_persona_provenance"]["source"] == "shipped"


def test_provenance_of_a_persona_with_no_shipped_file_records_unavailable(shipped_dir):
    from pipeline.persona_source import provenance

    recorded = provenance("security-engineer")

    assert recorded == {
        "name": "security-engineer",
        "source": "unavailable",
        "scope": None,
        "version": None,
        "sha": None,
    }


def test_provenance_of_an_unreadable_persona_file_records_unavailable(shipped_dir):
    from pipeline.persona_source import provenance

    (shipped_dir / "security-engineer.md").write_bytes(b"\xff\xfe not utf-8")

    recorded = provenance("security-engineer")

    assert recorded["source"] == "unavailable"
    assert recorded["sha"] is None


def test_high_risk_security_pass_stores_security_engineer_provenance(
    plan_dir, agents_dir, monkeypatch, tmp_path,
):
    from app import backend
    from pipeline import pr as _pr_owner
    from pipeline import review_orchestrator as orch
    from pipeline import server as p

    class _Driver:
        def complete(self, prompt, **kw):
            return "VERDICT: APPROVE"

    (agents_dir / "code-reviewer.md").write_text(
        '---\nname: "code-reviewer"\nmodel: sonnet\n---\n\nReviewer body.\n'
    )
    (agents_dir / "security-engineer.md").write_text(
        '---\nname: "security-engineer"\nmodel: sonnet\n---\n\nSecurity body.\n'
    )
    monkeypatch.setattr(backend, "get_backend", lambda role, name=None: _Driver())
    monkeypatch.setattr(orch, "_run_security_reviewer", lambda *a, **k: "VERDICT: APPROVE")
    monkeypatch.setattr(orch, "_warn_on_pr_title_mismatch", lambda *a, **k: None)
    monkeypatch.setattr(_pr_owner, "_open_pr", lambda *a, **k: "https://gh/pr/1")
    monkeypatch.setattr(_pr_owner, "_post_pr_comment", lambda *a, **k: None)
    story = {
        "summary": "Add thing",
        "status": "tests_passed",
        "worktree": str(tmp_path / "wt"),
        "risk": "high",
    }
    _write_manifest(plan_dir, "sec1", {"S1": story})

    p.review_story("sec1", "S1")

    recorded = json.loads((plan_dir / "sec1.manifest.json").read_text())["stories"]["S1"]
    assert recorded["security_review_persona_provenance"]["name"] == "security-engineer"
    assert recorded["security_review_persona_provenance"]["source"] == "shipped"
