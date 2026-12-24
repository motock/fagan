"""The nested project that owns a story's acceptance fixtures supplies its grading command."""
import json

import pytest

from pipeline import build_detect, story_status_tests
from pipeline.acceptance_command import nested_acceptance_command
from pipeline.ecosystem_detect import detect_test_command
from pipeline.server_bindings import server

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
