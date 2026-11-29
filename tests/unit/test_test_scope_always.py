"""PIPELINE_TEST_SCOPE_ALWAYS: a configured list always joins the narrowed run."""

import json
import logging
import sys

import pytest

from pipeline import test_scope_run as tsr

PYTEST_CMD = [sys.executable, "-m", "pytest", "-q"]
OTHER_CMD = ["npm", "test"]
RATCHET = "tests/unit/test_ratchet.py"
OTHER = "tests/unit/test_other.py"


@pytest.fixture
def worktree(tmp_path):
    for rel in (RATCHET, OTHER, "tests/unit/test_acc.py"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_x():\n    pass\n")
    return tmp_path


@pytest.fixture(autouse=True)
def _no_git(monkeypatch):
    monkeypatch.setattr(tsr, "changed_test_paths", lambda worktree, base: [])


def _story(always=None, **extra):
    story = {"test_scope_resolution": {"test_scope": "scoped"}, **extra}
    if always is not None:
        story["test_scope_always"] = always
    return story


def _grade(worktree, story, cmd=PYTEST_CMD):
    return tsr.grade_test_cmd(story, "k", worktree, str(worktree), cmd, cmd)


def _acceptance(story):
    story["acceptance"] = [{"path": "tests/unit/test_acc.py", "source": ""}]


def test_default_empty_leaves_command_identical(worktree):
    story = _story()
    _acceptance(story)
    with_empty = _story(always=[])
    _acceptance(with_empty)
    assert _grade(worktree, story) == _grade(worktree, with_empty)
    assert story["test_scope_grade"]["always"] == []


def test_always_entries_follow_the_other_targets(worktree):
    story = _story(always=[RATCHET])
    _acceptance(story)
    cmd = _grade(worktree, story)
    assert cmd == [*PYTEST_CMD, str(worktree / "tests/unit/test_acc.py"), str(worktree / RATCHET)]
    assert story["test_scope_grade"]["always"] == [RATCHET]


def test_node_id_entry_is_kept(worktree):
    story = _story(always=[f"{RATCHET}::test_x"])
    assert _grade(worktree, story) == [*PYTEST_CMD, str(worktree / f"{RATCHET}::test_x")]


@pytest.mark.parametrize("bad", ["../x.py", "-k", "/etc/passwd.py"])
def test_unsafe_entry_is_dropped_with_count_only_warning(worktree, caplog, bad):
    story = _story(always=[bad, RATCHET])
    with caplog.at_level(logging.WARNING):
        cmd = _grade(worktree, story)
    assert cmd == [*PYTEST_CMD, str(worktree / RATCHET)]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].dropped == 1
    assert bad not in warnings[0].getMessage()


def test_missing_file_is_dropped_silently(worktree, caplog):
    story = _story(always=["tests/unit/test_absent.py", RATCHET])
    with caplog.at_level(logging.WARNING):
        cmd = _grade(worktree, story)
    assert cmd == [*PYTEST_CMD, str(worktree / RATCHET)]
    assert story["test_scope_grade"]["always"] == [RATCHET]
    assert not caplog.records


def test_always_only_makes_a_pytest_command(worktree):
    story = _story(always=[RATCHET])
    cmd = _grade(worktree, story)
    assert cmd == [*PYTEST_CMD, str(worktree / RATCHET)]
    assert story["test_scope_grade"]["no_tests"] is False


def test_nothing_in_scope_is_still_no_tests(worktree):
    story = _story(always=["tests/unit/test_absent.py"])
    assert tsr.is_no_tests_cmd(_grade(worktree, story))


def test_non_pytest_command_ignores_always(worktree):
    story = _story(always=[RATCHET])
    cmd = _grade(worktree, story, cmd=OTHER_CMD)
    assert tsr.is_no_tests_cmd(cmd)
    assert story["test_scope_grade"]["always"] == []


def test_skipped_host_tests_run_nothing(worktree):
    story = _story(always=[RATCHET])
    story["test_scope_resolution"]["host_tests"] = "skipped"
    assert tsr.is_no_tests_cmd(_grade(worktree, story))
    assert story["test_scope_grade"]["targets"] == []


def test_unscoped_story_is_unchanged(worktree):
    story = {"test_scope_resolution": {"test_scope": "full"}, "test_scope_always": [RATCHET]}
    assert _grade(worktree, story) == PYTEST_CMD


def test_duplicates_collapse(worktree):
    story = _story(always=[RATCHET, RATCHET, OTHER])
    _acceptance(story)
    story["acceptance"].append({"path": RATCHET, "source": ""})
    cmd = _grade(worktree, story)
    assert cmd.count(str(worktree / RATCHET)) == 1
    assert story["test_scope_grade"]["always"] == [RATCHET, OTHER]


def _agent(worktree, spec, cmd=PYTEST_CMD):
    return tsr.agent_scoped_test_argv(worktree, str(worktree), cmd, json.dumps(spec))


def _spec(**extra):
    return {"acceptance": [], "ci_failures": [], "base_branch": "master", **extra}


def test_agent_side_adds_always_entries(worktree):
    assert _agent(worktree, _spec(always=[RATCHET, "../x.py"])) == [*PYTEST_CMD, str(worktree / RATCHET)]


def test_agent_spec_without_the_key_is_accepted_as_empty(worktree):
    assert tsr.is_no_tests_cmd(_agent(worktree, _spec()))


def test_agent_non_pytest_command_ignores_always(worktree):
    assert tsr.is_no_tests_cmd(_agent(worktree, _spec(always=[RATCHET]), cmd=OTHER_CMD))


@pytest.mark.parametrize("bad", ["x.py", [1], {"a": 1}])
def test_agent_malformed_always_is_rejected(worktree, bad):
    assert _agent(worktree, _spec(always=bad)) is None


def test_local_scope_kwargs_carries_the_list(worktree):
    story = _story(always=[RATCHET])
    kwargs = tsr.local_scope_kwargs(story, "ollama", worktree)
    assert kwargs["test_scope_spec"]["always"] == [RATCHET]
    assert tsr.local_scope_kwargs(_story(), "ollama", worktree)["test_scope_spec"]["always"] == []
