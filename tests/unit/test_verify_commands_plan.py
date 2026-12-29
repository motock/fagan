"""Plan-side behaviour of the story field ``verify_commands``.

A story may list 1 to 10 shell commands that must pass before the agent is
done. This file covers validation at ingest, storage and re-ingest, the
plan-approval digest, and what each backend is told at dispatch.
"""

from __future__ import annotations

import json

import pytest

import pipeline.server  # noqa: F401
from app.backend_ollama import OllamaDriver
from pipeline import persona
from pipeline import server as p
from pipeline.dispatch_prompt_build import _driver_kwargs
from pipeline.ingest_plan_fields import _verify_commands_error
from pipeline.plan_approval import canonical_digest

_PREFLIGHT = "Preflight: test fixture — not a real plan"
COMMANDS = ["pytest -q", "ruff check ."]


def _story(**extra):
    story = {"summary": "S1", "key": "S1", "agent_instructions": _PREFLIGHT + "\nImplement it."}
    story.update(extra)
    return story


def _plan(tmp_path, story):
    return {"repo_root": str(tmp_path), "epics": [{"summary": "E1", "stories": [story]}]}


def _write_plan(plan_dir, name, plan):
    (plan_dir / f"{name}.json").write_text(json.dumps(plan))


def _manifest(plan_dir, name):
    return json.loads((plan_dir / f"{name}.manifest.json").read_text())


# ---------- validation ----------

@pytest.mark.parametrize("obj", [{}, {"verify_commands": None}, {"verify_commands": ["make test"]},
                                 {"verify_commands": ["x"] * 10}, {"verify_commands": ["a" * 500]}])
def test_valid_verify_commands_have_no_error(obj):
    assert _verify_commands_error(obj, "story 'S1'") is None


@pytest.mark.parametrize("value,position", [
    ([], None),
    (["x"] * 11, None),
    ("make test", None),
    (["ok", 7], 1),
    (["ok", "   "], 1),
    (["", "ok"], 0),
    (["a" * 501], 0),
    (["ok", "line one\nline two"], 1),
    (["ok", "carriage\rreturn"], 1),
    (["nul\x00byte"], 0),
])
def test_invalid_verify_commands_name_story_and_position(value, position):
    error = _verify_commands_error({"verify_commands": value}, "story 'S1'")

    assert error is not None
    assert "story 'S1'" in error and "verify_commands" in error
    if position is not None:
        assert f"entry {position}" in error


def test_error_does_not_echo_the_command_text():
    error = _verify_commands_error({"verify_commands": ["secret-token\nrm -rf"]}, "story 'S1'")

    assert "secret-token" not in error


def test_ingest_rejects_a_bad_list_naming_the_story(tmp_path, plan_dir):
    _write_plan(plan_dir, "bad", _plan(tmp_path, _story(verify_commands=[])))

    result = p.ingest_plan("bad")

    assert result["ok"] is False
    assert "story 'S1'" in result["error"] and "verify_commands" in result["error"]


# ---------- storage and re-ingest ----------

def test_ingest_stores_the_list_and_omits_it_when_absent(tmp_path, plan_dir):
    _write_plan(plan_dir, "with", _plan(tmp_path, _story(verify_commands=COMMANDS)))
    _write_plan(plan_dir, "without", _plan(tmp_path, _story(key="S2")))

    assert p.ingest_plan("with")["ok"] is True
    assert p.ingest_plan("without")["ok"] is True

    assert _manifest(plan_dir, "with")["stories"]["S1"]["verify_commands"] == COMMANDS
    assert "verify_commands" not in _manifest(plan_dir, "without")["stories"]["S2"]


def test_reingest_copies_a_changed_list_and_removes_a_deleted_one(tmp_path, plan_dir):
    plan = _plan(tmp_path, _story(verify_commands=COMMANDS))
    _write_plan(plan_dir, "re", plan)
    assert p.ingest_plan("re")["ok"] is True
    manifest = _manifest(plan_dir, "re")
    manifest["stories"]["S1"]["status"] = "in_progress"
    (plan_dir / "re.manifest.json").write_text(json.dumps(manifest))

    plan["epics"][0]["stories"][0]["verify_commands"] = ["make test"]
    _write_plan(plan_dir, "re", plan)
    assert p.ingest_plan("re")["ok"] is True
    story = _manifest(plan_dir, "re")["stories"]["S1"]
    assert story["verify_commands"] == ["make test"]
    assert story["status"] == "in_progress"

    plan["epics"][0]["stories"][0].pop("verify_commands")
    _write_plan(plan_dir, "re", plan)
    assert p.ingest_plan("re")["ok"] is True
    assert "verify_commands" not in _manifest(plan_dir, "re")["stories"]["S1"]


def test_field_is_listed_as_authored():
    assert "verify_commands" in p._INGEST_AUTHORED_STORY_FIELDS
    assert "verify_commands" in (p.ingest_plan.__doc__ or "")


# ---------- plan-approval digest ----------

def _approval_manifest(**story_extra):
    story = {"summary": "first", "agent_instructions": "do it", "dependencies": [],
             "persona": "software-engineer", "model": None, "acceptance": [], "risk": "low",
             "backend": "claude", "tdd_split": True, "files": ["a.py"], "blocked_by": [],
             "description": "d", "status": "todo"}
    story.update(story_extra)
    return {"repo_root": "/tmp/repo", "role_config": {}, "context": "c", "team": "core",
            "stories": {"S1": story}}


def test_digest_is_unchanged_without_the_field():
    assert canonical_digest(_approval_manifest()) == canonical_digest(_approval_manifest())
    assert canonical_digest(_approval_manifest()) != canonical_digest(
        _approval_manifest(verify_commands=COMMANDS))


def test_digest_changes_when_the_commands_change():
    first = canonical_digest(_approval_manifest(verify_commands=["make test"]))
    second = canonical_digest(_approval_manifest(verify_commands=["make test", "ruff check ."]))

    assert first != second


def test_digest_without_the_field_matches_the_payload_before_it_existed():
    import hashlib

    from pipeline import plan_approval

    manifest = _approval_manifest()
    payload = {f: manifest.get(f) for f in plan_approval._PLAN_AUTHORED_FIELDS}
    payload["stories"] = {
        "S1": {f: manifest["stories"]["S1"].get(f) for f in plan_approval._STORY_AUTHORED_FIELDS}
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))

    assert canonical_digest(manifest) == hashlib.sha256(canonical.encode()).hexdigest()


# ---------- dispatch ----------

def _kwargs(backend, story, tmp_path):
    spec = {"prompt": "x", "system": None, "model": "m", "allowed_tools": None}
    return _driver_kwargs(story, spec, backend, tmp_path, tmp_path / "log", [], False)


def test_local_backend_gets_the_commands_and_claude_does_not(tmp_path):
    story = {"summary": "S", "verify_commands": COMMANDS}

    assert _kwargs("ollama", story, tmp_path)["verify_commands"] == COMMANDS
    assert "verify_commands" not in _kwargs("claude", story, tmp_path)
    assert "verify_commands" not in _kwargs("ollama", {"summary": "S"}, tmp_path)


def test_ollama_driver_sets_the_env_variable(tmp_path, monkeypatch):
    captured = {}

    def fake_spawn(argv, **kw):
        captured["env"] = kw["env"]
        return type("H", (), {})()

    monkeypatch.setattr("app.backend_ollama.execution.spawn_harness", fake_spawn)
    driver = OllamaDriver()

    driver.dispatch("t", system=None, model="m", allowed_tools=None, cwd=tmp_path,
                    log_path=tmp_path / "l", append=False, verify_commands=COMMANDS)
    assert json.loads(captured["env"]["LOCAL_AGENT_VERIFY_COMMANDS"]) == COMMANDS

    monkeypatch.delenv("LOCAL_AGENT_VERIFY_COMMANDS", raising=False)
    driver.dispatch("t", system=None, model="m", allowed_tools=None, cwd=tmp_path,
                    log_path=tmp_path / "l", append=False)
    assert "LOCAL_AGENT_VERIFY_COMMANDS" not in captured["env"]


def test_prompt_names_the_commands_for_every_backend():
    story = {"summary": "S", "verify_commands": COMMANDS,
             "test_scope_resolution": {"test_scope": "scoped"}}

    text = persona._verify_commands_instruction(story)

    for command in COMMANDS:
        assert f"`{command}`" in text
    assert "repository root" in text
    assert "test_scope" in text
    assert persona._verify_commands_instruction({"summary": "S"}) == ""


def test_built_prompt_carries_the_commands():
    spec = persona._build_dispatch_command(
        {"summary": "S", "agent_instructions": "do it", "verify_commands": COMMANDS}, "K1", "plan")

    assert "`pytest -q`" in spec["prompt"] and "`ruff check .`" in spec["prompt"]
