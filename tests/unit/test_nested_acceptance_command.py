"""The nested project that owns a story's acceptance fixtures supplies its grading command."""
import json
import subprocess
import types

import pytest

from pipeline import build_detect, dispatch_baseline, oracle_gate, story_status_tests
from pipeline.acceptance_command import nested_acceptance_command
from pipeline.ecosystem_detect import detect_test_command
from pipeline.server_bindings import server
from tests.unit._local_agent_oracle_test_helpers import (  # noqa: F401
    _isolate_environ,
    lao,
)

FIXTURE = "clients/web/tests/x.test.ts"


def _write_package(directory, script):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "package.json").write_text(json.dumps({"scripts": {"test": script}}))


@pytest.fixture
def root(tmp_path):
    (tmp_path / "Cargo.toml").write_text("[workspace]\n")
    return tmp_path


def test_nested_package_json_owns_its_fixture(root):
    _write_package(root / "clients/web", "vitest run")
    (root / FIXTURE).parent.mkdir(parents=True, exist_ok=True)
    (root / FIXTURE).write_text("")
    assert nested_acceptance_command(root, [FIXTURE]) == (root / "clients/web", ["npm", "test"])


def test_project_three_levels_deep_is_found(root):
    deep = "a/b/c"
    _write_package(root / deep, "vitest run")
    assert nested_acceptance_command(root, [f"{deep}/tests/x.test.ts"]) == (
        root / deep,
        ["npm", "test"],
    )


def test_no_paths_returns_none(root):
    _write_package(root / "clients/web", "vitest run")
    assert nested_acceptance_command(root, []) is None


def test_fixture_owned_by_root_returns_none(root):
    _write_package(root, "vitest run")
    assert nested_acceptance_command(root, ["tests/x.test.ts"]) is None


def test_fixture_outside_any_project_returns_none(root):
    (root / "docs").mkdir()
    assert nested_acceptance_command(root, ["docs/x.test.ts"]) is None


def test_fixtures_in_two_projects_return_none(root):
    _write_package(root / "a", "vitest run")
    _write_package(root / "b", "vitest run")
    assert nested_acceptance_command(root, ["a/tests/x.ts", "b/tests/y.ts"]) is None


def test_declared_test_cmd_returns_none(root):
    _write_package(root / "clients/web", "vitest run")
    (root / ".fagan.json").write_text(json.dumps({"test_cmd": ["./run-tests"]}))
    assert nested_acceptance_command(root, [FIXTURE]) is None


def test_invalid_repo_config_returns_none(root):
    _write_package(root / "clients/web", "vitest run")
    (root / ".fagan.json").write_text("{not json")
    assert nested_acceptance_command(root, [FIXTURE]) is None


def test_nested_rust_member_scopes_to_its_fixture(root):
    member = root / "crates/foo"
    member.mkdir(parents=True)
    (member / "Cargo.toml").write_text("[package]\nname = 'foo'\n")
    fixture = "crates/foo/tests/foo.rs"

    test_dir, command = nested_acceptance_command(root, [fixture])
    scoped = build_detect._scope_test_cmd_to_acceptance(command, [str(root / fixture)], test_dir)

    assert (test_dir, scoped) == (member, ["cargo", "test", "--test", "foo"])


@pytest.mark.parametrize(
    ("script", "runner", "expected_prefix"),
    [
        ("vitest run", "npm", ["npm", "test", "--"]),
        ("npm run prep && vitest run", "npm", ["npm", "test", "--"]),
        ("vitest run --coverage", "npm", ["npm", "test", "--"]),
        ("vitest run", "yarn", ["yarn", "test"]),
        ("npm run prep && vitest run", "yarn", ["yarn", "test"]),
    ],
)
def test_vitest_run_is_scoped_to_the_fixture(tmp_path, script, runner, expected_prefix):
    _write_package(tmp_path, script)
    fixture = str(tmp_path / FIXTURE)

    scoped = build_detect._scope_test_cmd_to_acceptance([runner, "test"], [fixture], tmp_path)

    assert scoped == [*expected_prefix, fixture]


@pytest.mark.parametrize(
    "script",
    ["vitest", "vitest run && echo x", "vitest run; x", "jest"],
)
def test_other_test_scripts_are_not_scoped(tmp_path, script):
    _write_package(tmp_path, script)
    fixture = str(tmp_path / FIXTURE)

    assert build_detect._scope_test_cmd_to_acceptance(["npm", "test"], [fixture], tmp_path) is None


def test_rework_round_grades_with_the_root_command(root):
    _write_package(root / "clients/web", "vitest run")
    story = {"acceptance": [{"path": FIXTURE, "source": ""}], "ci_rework": True}

    assert story_status_tests.grading_test_command(story, root) == server().detect_test_command(root)


def test_first_attempt_grades_with_the_nested_command(root):
    _write_package(root / "clients/web", "vitest run")
    story = {"acceptance": [{"path": FIXTURE, "source": ""}]}

    assert story_status_tests.grading_test_command(story, root) == (
        root / "clients/web",
        ["npm", "test"],
    )
    assert detect_test_command(root) != (root / "clients/web", ["npm", "test"])


CALL_SITE_FIXTURE = "clients/web/tests/versions.test.ts"


@pytest.fixture
def web_repo(tmp_path):
    """A Cargo workspace at the root with a nested Vitest package in clients/web."""
    fixture = tmp_path / CALL_SITE_FIXTURE
    fixture.parent.mkdir(parents=True)
    fixture.write_text("// fixture\n")
    (tmp_path / "Cargo.toml").write_text("[workspace]\n")
    _write_package(tmp_path / "clients/web", "npm run prepare-wasm && vitest run")
    return tmp_path


@pytest.fixture
def recorded_runs(monkeypatch):
    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), str(kwargs.get("cwd"))))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return seen


def _nested_run(repo):
    """The recorded (argv, cwd) that grades the nested fixture in clients/web."""
    return (
        ["npm", "test", "--", str(repo / CALL_SITE_FIXTURE)],
        str(repo / "clients/web"),
    )


def test_agent_oracle_grades_the_nested_fixture_in_its_project(web_repo, recorded_runs, monkeypatch):
    monkeypatch.setattr(lao, "CWD", web_repo)
    monkeypatch.setattr(lao, "ACCEPTANCE_PATHS", [CALL_SITE_FIXTURE])

    lao.oracle_result()

    assert recorded_runs == [_nested_run(web_repo)]


def test_fixture_validation_grades_the_nested_fixture_in_its_project(web_repo, recorded_runs):
    oracle_gate.validate_acceptance_fixtures(
        {"acceptance": [{"path": CALL_SITE_FIXTURE}]}, web_repo
    )

    assert recorded_runs == [_nested_run(web_repo)]


def test_scoped_baseline_grades_the_nested_fixture_in_its_project(web_repo, recorded_runs):
    story = {
        "acceptance": [{"path": CALL_SITE_FIXTURE, "source": ""}],
        "test_scope_resolution": {"test_scope": "scoped"},
    }

    dispatch_baseline.baseline_snapshot_for(story, None)(web_repo)

    assert recorded_runs == [_nested_run(web_repo)]


def test_status_check_grades_the_nested_fixture_in_its_project(web_repo):
    story = {"acceptance": [{"path": CALL_SITE_FIXTURE, "source": ""}]}

    test_dir, command = story_status_tests.grading_test_command(story, web_repo)
    scoped = story_status_tests.scope_test_command(
        story, "NTC-1", web_repo, test_dir, command, command
    )

    assert (scoped, str(test_dir)) == (
        ["npm", "test", "--", str(web_repo / CALL_SITE_FIXTURE)],
        str(web_repo / "clients/web"),
    )


def test_declared_test_cmd_still_runs_at_the_root(web_repo, recorded_runs, monkeypatch):
    (web_repo / ".fagan.json").write_text(json.dumps({"test_cmd": ["./run-tests"]}))
    monkeypatch.setattr(lao, "CWD", web_repo)
    monkeypatch.setattr(lao, "ACCEPTANCE_PATHS", [CALL_SITE_FIXTURE])

    lao.oracle_result()

    assert recorded_runs == [(["./run-tests"], str(web_repo))]
