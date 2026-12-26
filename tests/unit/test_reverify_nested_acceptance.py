"""The pre-merge re-verify runs nested acceptance fixtures with their project's own command."""
import json
import subprocess

import pytest

import pipeline.server  # noqa: F401  (import order: pre-existing cycle)
from pipeline import ci as pci

FIXTURE = "web/src/acc.test.ts"


class _Settings:
    def value(self, name):
        return False


@pytest.fixture
def ran(monkeypatch):
    calls = []

    def _fake_run(cmd, **kwargs):
        if cmd[0] != "git":
            calls.append((list(cmd), kwargs.get("cwd")))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(pci.subprocess, "run", _fake_run)
    return calls


def _package(directory, script="vitest run"):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "package.json").write_text(json.dumps({"scripts": {"test": script}}))


@pytest.fixture
def root(tmp_path):
    (tmp_path / "Cargo.toml").write_text("[workspace]\n")
    return tmp_path


def _story(*paths):
    return {"summary": "x", "acceptance": [{"path": p, "source": ""} for p in paths]}


def test_nested_vitest_fixture_runs_with_its_own_command(root, ran):
    _package(root / "web")
    (root / FIXTURE).parent.mkdir(parents=True)
    (root / FIXTURE).write_text("")

    result = pci._reverify_acceptance(_story(FIXTURE), str(root), settings=_Settings())

    assert result["state"] == "pass"
    assert ran == [(["npm", "test", "--", str(root / FIXTURE)], root / "web")]


def test_fixtures_in_two_nested_projects_use_the_root_command(root, ran):
    _package(root / "web")
    _package(root / "other")

    pci._reverify_acceptance(
        _story(FIXTURE, "other/src/b.test.ts"), str(root), settings=_Settings()
    )

    assert len(ran) == 1
    assert ran[0][0][0] == "cargo"
    assert ran[0][1] == root


def test_declared_test_cmd_wins_over_nested_project(root, ran):
    _package(root / "web")
    (root / ".fagan.json").write_text(json.dumps({"test_cmd": ["./run-tests"]}))

    pci._reverify_acceptance(_story(FIXTURE), str(root), settings=_Settings())

    assert [cmd[0] for cmd, _ in ran] == ["./run-tests"]


def test_story_without_acceptance_runs_nothing(root, ran):
    _package(root / "web")

    result = pci._reverify_acceptance({"summary": "x"}, str(root), settings=_Settings())

    assert result == {"state": "none", "error": ""}
    assert ran == []
