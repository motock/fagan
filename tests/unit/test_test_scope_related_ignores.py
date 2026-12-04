"""Related-test selection never picks a test that a pytest --ignore path hides."""

import json
import subprocess
import sys

import pytest

from pipeline import server
from pipeline import test_scope_run as tsr

PYTEST_CMD = [sys.executable, "-m", "pytest", "-q"]
IGNORE_EQ_CMD = [sys.executable, "-m", "pytest", "--ignore=tests/benchmark"]
IGNORE_SPACE_CMD = [sys.executable, "-m", "pytest", "--ignore", "tests/benchmark"]
READER = "subprocess.run\nP = 'pkg/mod.py'\n"
UNIT_TEST = "tests/unit/test_reads_mod.py"
BENCH_TEST = "tests/benchmark/test_bench_mod.py"


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "a@b.c")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/mod.py").write_text("x = 1\n")
    (tmp_path / "tests/unit").mkdir(parents=True)
    (tmp_path / "tests/benchmark").mkdir(parents=True)
    (tmp_path / UNIT_TEST).write_text(READER)
    (tmp_path / BENCH_TEST).write_text(READER)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    (tmp_path / "pkg/mod.py").write_text("x = 2\n")
    monkeypatch.setitem(server._default_branch_cache, str(server.REPO_ROOT), "main")
    return tmp_path


def _story(related_max=100, **extra):
    return {"test_scope_resolution": {"test_scope": "scoped"}, "test_scope_related_max": related_max, **extra}


def _grade(repo, story, base_cmd):
    return tsr.grade_test_cmd(story, "k", repo, str(repo), base_cmd, base_cmd)


def test_related_targets_drops_test_hidden_by_ignore(repo):
    assert tsr.related_targets(repo, "main", 10, ignored=["tests/benchmark"]) == ([UNIT_TEST], 0)


def test_gate_command_omits_test_under_equals_ignore(repo):
    cmd = _grade(repo, _story(), IGNORE_EQ_CMD)
    assert cmd == [*IGNORE_EQ_CMD, str(repo / UNIT_TEST)]


def test_gate_counts_only_the_unhidden_related_test(repo):
    story = _story()
    _grade(repo, story, IGNORE_EQ_CMD)
    assert story["test_scope_grade"]["related"] == 1


def test_space_separated_ignore_hides_test_too(repo):
    ignores = tsr._pytest_ignored_paths(IGNORE_SPACE_CMD)
    assert tsr.related_targets(repo, "main", 10, ignored=ignores) == ([UNIT_TEST], 0)


def test_ignore_does_not_hide_sibling_directory_with_same_prefix(repo):
    (repo / "tests/benchmarking").mkdir()
    (repo / "tests/benchmarking/test_x.py").write_text(READER)
    cmd = _grade(repo, _story(), IGNORE_EQ_CMD)
    assert str(repo / "tests/benchmarking/test_x.py") in cmd


def test_hidden_test_does_not_use_up_the_cap(repo):
    assert tsr.related_targets(repo, "main", 1, ignored=["tests/benchmark"]) == ([UNIT_TEST], 0)


def test_no_ignore_on_command_selects_both_tests(repo):
    cmd = _grade(repo, _story(), PYTEST_CMD)
    assert cmd == [*PYTEST_CMD, str(repo / BENCH_TEST), str(repo / UNIT_TEST)]


def test_story_own_changed_test_under_ignored_path_still_runs(repo):
    (repo / "tests/benchmark/test_own.py").write_text("def test_x():\n    pass\n")
    cmd = _grade(repo, _story(related_max=0), IGNORE_EQ_CMD)
    assert str(repo / "tests/benchmark/test_own.py") in cmd


def test_always_entry_under_ignored_path_still_runs(repo):
    (repo / "tests/benchmark/test_always.py").write_text("def test_x():\n    pass\n")
    story = _story(related_max=0, test_scope_always=["tests/benchmark/test_always.py"])
    cmd = _grade(repo, story, IGNORE_EQ_CMD)
    assert str(repo / "tests/benchmark/test_always.py") in cmd


def test_agent_side_omits_test_under_ignored_path(repo):
    spec = json.dumps({"acceptance": [], "ci_failures": [], "base_branch": "main", "related_max": 10})
    argv = tsr.agent_scoped_test_argv(repo, str(repo), IGNORE_EQ_CMD, spec)
    assert argv == [*IGNORE_EQ_CMD, str(repo / UNIT_TEST)]


def test_related_targets_without_ignored_argument_is_unchanged(repo):
    assert tsr.related_targets(repo, "main", 10) == ([BENCH_TEST, UNIT_TEST], 0)
