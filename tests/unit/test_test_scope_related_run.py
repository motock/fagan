"""Wiring of the related-tests rule into the scoped host and agent runs."""

import json
import logging
import subprocess
import sys

import pytest

from pipeline import server
from pipeline import test_scope_dispatch as dispatch
from pipeline import test_scope_run as tsr

PYTEST_CMD = [sys.executable, "-m", "pytest", "-q"]
READER_TEST = "tests/unit/test_reads_merge.py"


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "a@b.c")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "pipeline").mkdir()
    (tmp_path / "pipeline/merge.py").write_text("x = 1\n")
    (tmp_path / "tests/unit").mkdir(parents=True)
    (tmp_path / READER_TEST).write_text("subprocess.run\nP = 'pipeline/merge.py'\n")
    (tmp_path / "tests/unit/test_plain.py").write_text("def test_x():\n    pass\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    (tmp_path / "pipeline/merge.py").write_text("x = 2\n")
    monkeypatch.setitem(server._default_branch_cache, str(server.REPO_ROOT), "main")
    return tmp_path


def _story(related_max=100):
    return {"test_scope_resolution": {"test_scope": "scoped"}, "test_scope_related_max": related_max}


def _grade(repo, story):
    return tsr.grade_test_cmd(story, "k", repo, str(repo), PYTEST_CMD, PYTEST_CMD)


def test_host_grade_adds_related_target_and_records_counts(repo):
    story = _story()
    cmd = _grade(repo, story)
    assert cmd == [*PYTEST_CMD, str(repo / READER_TEST)]
    assert story["test_scope_grade"]["related"] == 1
    assert story["test_scope_grade"]["related_capped"] == 0


def test_cap_records_capped_and_logs_one_info(repo, caplog):
    (repo / "tests/unit/test_reads_merge2.py").write_text("subprocess.run\nmerge.py\n")
    story = _story(related_max=1)
    with caplog.at_level(logging.INFO, logger="pipeline.test_scope_run"):
        _grade(repo, story)
    assert (story["test_scope_grade"]["related"], story["test_scope_grade"]["related_capped"]) == (1, 1)
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(infos) == 1
    assert (infos[0].related, infos[0].related_capped) == (1, 1)


def test_setting_zero_turns_rule_off(repo):
    story = _story(related_max=0)
    assert tsr.is_no_tests_cmd(_grade(repo, story))
    assert story["test_scope_grade"]["related"] == 0


def test_non_pytest_command_is_unchanged(repo):
    story = _story()
    cmd = tsr.grade_test_cmd(story, "k", repo, str(repo), ["npm", "test"], ["npm", "test"])
    assert tsr.is_no_tests_cmd(cmd)
    assert story["test_scope_grade"]["related"] == 0


def test_related_follows_always_targets(repo):
    story = {**_story(), "test_scope_always": ["tests/unit/test_plain.py"]}
    cmd = _grade(repo, story)
    assert cmd == [*PYTEST_CMD, str(repo / "tests/unit/test_plain.py"), str(repo / READER_TEST)]


def test_host_tests_skipped_story_is_unchanged(repo):
    story = {"test_scope_resolution": {"test_scope": "scoped", "host_tests": "skipped"}, "test_scope_related_max": 100}
    assert tsr.is_no_tests_cmd(_grade(repo, story))
    assert "related" not in story["test_scope_grade"]


def test_agent_side_adds_related_target(repo):
    spec = json.dumps({"acceptance": [], "ci_failures": [], "base_branch": "main", "related_max": 100})
    argv = tsr.agent_scoped_test_argv(repo, str(repo), PYTEST_CMD, spec)
    assert argv == [*PYTEST_CMD, str(repo / READER_TEST)]


def test_agent_side_without_related_max_adds_nothing(repo):
    spec = json.dumps({"acceptance": [], "ci_failures": [], "base_branch": "main"})
    assert tsr.is_no_tests_cmd(tsr.agent_scoped_test_argv(repo, str(repo), PYTEST_CMD, spec))


def test_agent_side_rejects_non_integer_related_max(repo, capsys):
    spec = json.dumps({"acceptance": [], "ci_failures": [], "base_branch": "main", "related_max": "100"})
    assert tsr.agent_scoped_test_argv(repo, str(repo), PYTEST_CMD, spec) is None


def test_git_failure_fails_open_with_one_class_only_warning(tmp_path, caplog):
    (tmp_path / "tests").mkdir()
    with caplog.at_level(logging.WARNING, logger="pipeline.test_scope_run"):
        assert tsr.related_targets(tmp_path, "main", 100) == ([], 0)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].error_type == "OSError"


def test_oversized_test_file_is_skipped(repo, monkeypatch):
    monkeypatch.setattr(tsr, "MAX_RELATED_TEST_BYTES", 10)
    assert tsr.related_targets(repo, "main", 100) == ([], 0)


def test_local_scope_spec_carries_related_max(repo):
    spec = tsr.local_scope_kwargs(_story(7), "ollama", repo)["test_scope_spec"]
    assert spec["related_max"] == 7


@pytest.fixture
def no_layers(monkeypatch):
    monkeypatch.setattr(dispatch, "effective", lambda key, legacy, context: legacy)
    monkeypatch.setattr(dispatch, "_context", lambda manifest: None)


def test_setting_defaults_to_100(no_layers, monkeypatch):
    monkeypatch.delenv("PIPELINE_TEST_SCOPE_RELATED_MAX", raising=False)
    assert dispatch.scope_related_max({}) == 100


def test_env_value_stands_in_for_deployment_layer(no_layers, monkeypatch):
    monkeypatch.setenv("PIPELINE_TEST_SCOPE_RELATED_MAX", "0")
    assert dispatch.scope_related_max({}) == 0


@pytest.mark.parametrize("bad", ["abc", "-1", "2001", "1.5"])
def test_invalid_env_falls_back_with_one_warning(no_layers, monkeypatch, caplog, bad):
    monkeypatch.setenv("PIPELINE_TEST_SCOPE_RELATED_MAX", bad)
    with caplog.at_level(logging.WARNING, logger="pipeline.test_scope_dispatch"):
        assert dispatch.scope_related_max({}) == 100
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
    assert bad not in caplog.text
