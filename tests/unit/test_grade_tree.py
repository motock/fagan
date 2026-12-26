"""The pre-merge checks run in a clean copy of the worktree's commit.

``pipeline.grade_tree`` makes a new checkout of the worktree's HEAD that holds
only the commit, the plan's acceptance fixtures and what setup installs. These
tests use real git repositories under ``tmp_path``; the only fakes are the
settings object and the grading functions the inline callers hand the tree to.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

# isort: off
# pipeline.server is imported first on purpose: pre-existing import cycle.
import pipeline.ci as _pipeline_ci
from pipeline import advance_merge
from pipeline import merge_local_checks
import pipeline.merge_reverify as mr
# isort: on
from pipeline import grade_tree
from pipeline.grade_tree import (
    GradeTreeError,
    checked_tree,
    clean_tree,
    clean_tree_mode,
)
from pipeline.settings_resolve import SETTINGS_ERROR_SOURCE

FIXTURE = "tests/a.test.js"
SETUP = "sh ./setup.sh"
_SETUP_SCRIPT = (
    "mkdir -p node_modules/.bin\n"
    "printf '#!/bin/sh\\necho fresh\\nexit 0\\n' > node_modules/.bin/vitest\n"
    "chmod +x node_modules/.bin/vitest\n"
)
_STALE_TOOL = "#!/bin/sh\necho stale\nexit 1\n"


class _Settings:
    def __init__(self, mode="on", setup=SETUP, source="deployment", **values):
        self._resolved = {
            "grade_clean_tree": {"value": mode, "source": source},
            "grade_setup": {"value": setup, "source": source},
        }
        self._values = values

    def resolve(self, key):
        return self._resolved[key]

    def value(self, key):
        return self._values.get(key, False)


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def _make_worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "story-1"
    wt.mkdir()
    _git(wt, "init", "-q")
    _git(wt, "config", "user.email", "t@example.com")
    _git(wt, "config", "user.name", "t")
    (wt / "package.json").write_text(json.dumps({"scripts": {"test": "vitest run"}}))
    (wt / "setup.sh").write_text(_SETUP_SCRIPT)
    (wt / ".gitignore").write_text("node_modules/\n")
    (wt / "README.md").write_text("committed\n")
    (wt / "tests").mkdir()
    (wt / "tests" / "a.test.js").write_text("committed fixture\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "init")
    return wt


def _add_stale_tool(wt: Path) -> None:
    tool = wt / "node_modules" / ".bin" / "vitest"
    tool.parent.mkdir(parents=True)
    tool.write_text(_STALE_TOOL)
    tool.chmod(0o755)


def _copy_of(wt: Path) -> Path:
    return wt.parent / (wt.name + grade_tree.TREE_SUFFIX)


def _story(source: str = "plan fixture\n") -> dict:
    return {"acceptance": [{"path": FIXTURE, "source": source}]}


def _fresh_result() -> dict:
    return {"state": "pass", "error": "", "checks": {"tests": "skipped", "build": "skipped", "lint": "skipped"}}


# ---------------------------------------------------------------------------
# clean_tree_mode / checked_tree
# ---------------------------------------------------------------------------


def test_tree_suffix_is_the_published_text():
    assert grade_tree.TREE_SUFFIX == "~recheck"


@pytest.mark.parametrize("mode", ["on", "off", "shadow"])
def test_mode_is_the_resolved_value(mode):
    assert clean_tree_mode(_Settings(mode=mode)) == mode


def test_unreadable_setting_raises_instead_of_reading_as_off():
    with pytest.raises(GradeTreeError):
        clean_tree_mode(_Settings(mode="off", source=SETTINGS_ERROR_SOURCE))


def test_unreadable_setting_does_not_fall_back_to_the_worktree(tmp_path):
    wt = _make_worktree(tmp_path)
    entered = False
    bad = _Settings(source=SETTINGS_ERROR_SOURCE)
    with pytest.raises(GradeTreeError), checked_tree(_story(), str(wt), bad):
        entered = True
    assert not entered


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_off_and_shadow_yield_the_worktree_itself(tmp_path, mode):
    wt = _make_worktree(tmp_path)
    with checked_tree(_story(), str(wt), _Settings(mode=mode)) as tree:
        assert tree == str(wt)
    assert not _copy_of(wt).exists()


def test_missing_worktree_is_yielded_as_is_even_when_on(tmp_path):
    missing = str(tmp_path / "gone")
    with checked_tree(_story(), missing, _Settings(mode="on")) as tree:
        assert tree == missing


def test_missing_worktree_with_an_unreadable_setting_is_yielded_as_is(tmp_path):
    missing = str(tmp_path / "gone")
    bad = _Settings(source=SETTINGS_ERROR_SOURCE)
    with checked_tree(_story(), missing, bad) as tree:
        assert tree == missing


# ---------------------------------------------------------------------------
# the copy
# ---------------------------------------------------------------------------


def test_on_ignored_worktree_file_is_absent_and_fresh_tool_decides(tmp_path):
    wt = _make_worktree(tmp_path)
    _add_stale_tool(wt)
    story = _story()
    settings = _Settings(mode="on")

    in_worktree = _fresh_result()
    mr._run_checks(story, "S-1", str(wt), settings, False, in_worktree)
    assert in_worktree["state"] == "fail"

    in_copy = _fresh_result()
    with checked_tree(story, str(wt), settings) as tree:
        assert tree == str(_copy_of(wt))
        mr._run_checks(story, "S-1", tree, settings, False, in_copy)
    assert in_copy["state"] == "pass"
    assert in_copy["checks"]["tests"] == "pass"


def test_on_uncommitted_edit_is_not_graded(tmp_path):
    wt = _make_worktree(tmp_path)
    (wt / "README.md").write_text("edited, not committed\n")
    with clean_tree(_story(), str(wt), _Settings()) as tree:
        assert (Path(tree) / "README.md").read_text() == "committed\n"


def test_on_fixture_is_written_from_the_plan_source(tmp_path):
    wt = _make_worktree(tmp_path)
    (wt / FIXTURE).write_text("rewritten in the worktree\n")
    with clean_tree(_story("plan fixture\n"), str(wt), _Settings()) as tree:
        assert (Path(tree) / FIXTURE).read_text() == "plan fixture\n"


def test_fixture_replaces_a_committed_link_at_the_target(tmp_path):
    wt = _make_worktree(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched\n")
    (wt / FIXTURE).unlink()
    (wt / FIXTURE).symlink_to(outside)
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "link")
    with clean_tree(_story("plan fixture\n"), str(wt), _Settings()) as tree:
        target = Path(tree) / FIXTURE
        assert not target.is_symlink()
        assert target.read_text() == "plan fixture\n"
    assert outside.read_text() == "untouched\n"


def test_fixture_under_a_committed_link_is_refused_and_nothing_is_written(tmp_path):
    wt = _make_worktree(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    for child in (wt / "tests").iterdir():
        child.unlink()
    (wt / "tests").rmdir()
    (wt / "tests").symlink_to(outside)
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "link")
    with pytest.raises(GradeTreeError), clean_tree(_story(), str(wt), _Settings()):
        pass
    assert list(outside.iterdir()) == []
    assert not _copy_of(wt).exists()


@pytest.mark.parametrize("bad", ["/etc/x.test.js", "../x.test.js", ".git/hooks/x", "tests/../../x"])
def test_unsafe_fixture_paths_are_refused(tmp_path, bad):
    wt = _make_worktree(tmp_path)
    story = {"acceptance": [{"path": bad, "source": "x"}]}
    with pytest.raises(GradeTreeError), clean_tree(story, str(wt), _Settings()):
        pass
    assert not _copy_of(wt).exists()


def test_setup_failure_raises_with_the_exit_code_and_runs_no_tests(tmp_path):
    wt = _make_worktree(tmp_path)
    entered = False
    with pytest.raises(GradeTreeError) as caught, clean_tree(
        _story(), str(wt), _Settings(setup="exit 7")
    ):
        entered = True
    assert not entered
    assert "clean copy setup failed" in caught.value.code
    assert "7" in caught.value.code


def test_setup_oserror_is_a_grade_tree_error(tmp_path, monkeypatch):
    wt = _make_worktree(tmp_path)

    def _boom(*args, **kwargs):
        raise FileNotFoundError("/secret/path")

    monkeypatch.setattr(grade_tree.subprocess, "run", _boom)
    with pytest.raises(GradeTreeError) as caught:
        grade_tree._run_setup(wt, _Settings())
    assert "/secret" not in caught.value.code


# ---------------------------------------------------------------------------
# removal
# ---------------------------------------------------------------------------


def _worktree_list(wt: Path) -> str:
    return _git(wt, "worktree", "list", "--porcelain")


def test_copy_is_gone_after_a_pass(tmp_path):
    wt = _make_worktree(tmp_path)
    before = _worktree_list(wt)
    with clean_tree(_story(), str(wt), _Settings()) as tree:
        assert Path(tree).is_dir()
    assert not _copy_of(wt).exists()
    assert _worktree_list(wt) == before


def test_copy_is_gone_after_a_failure(tmp_path):
    wt = _make_worktree(tmp_path)
    before = _worktree_list(wt)
    with pytest.raises(GradeTreeError), clean_tree(_story(), str(wt), _Settings(setup="exit 7")):
        pass
    assert not _copy_of(wt).exists()
    assert _worktree_list(wt) == before


def test_copy_is_gone_after_an_exception_in_the_body(tmp_path):
    wt = _make_worktree(tmp_path)
    before = _worktree_list(wt)
    with pytest.raises(RuntimeError), clean_tree(_story(), str(wt), _Settings()):
        raise RuntimeError("body")
    assert not _copy_of(wt).exists()
    assert _worktree_list(wt) == before


def test_leftover_copy_from_an_earlier_run_is_replaced(tmp_path):
    wt = _make_worktree(tmp_path)
    leftover = _copy_of(wt)
    _git(wt, "worktree", "add", "--detach", str(leftover), "HEAD")
    (leftover / "stale.txt").write_text("from the earlier run\n")
    before = _git(wt, "worktree", "list", "--porcelain").replace(str(leftover), "")
    with clean_tree(_story(), str(wt), _Settings()) as tree:
        assert not (Path(tree) / "stale.txt").exists()
    assert not leftover.exists()
    assert "~recheck" not in _worktree_list(wt)
    assert before.count("worktree ") == 2


def test_copy_that_cannot_be_removed_before_the_run_is_an_error(tmp_path, monkeypatch):
    wt = _make_worktree(tmp_path)
    _copy_of(wt).mkdir()
    monkeypatch.setattr(grade_tree.shutil, "rmtree", lambda *a, **k: None)
    with pytest.raises(GradeTreeError), clean_tree(_story(), str(wt), _Settings()):
        pass


# ---------------------------------------------------------------------------
# main and the inline callers
# ---------------------------------------------------------------------------


def test_main_with_on_writes_an_error_and_exits_1_when_setup_fails(tmp_path, monkeypatch):
    wt = _make_worktree(tmp_path)
    manifest = {"stories": {"S-1": _story()}}
    monkeypatch.setattr(mr.bound_records, "get_manifest", lambda store, plan: manifest)
    monkeypatch.setattr(
        _pipeline_ci, "context_from_manifest", lambda m: _Settings(setup="exit 3")
    )
    result_path = tmp_path / "result.json"

    rc = mr.main(["P", "S-1", str(wt), str(result_path)])

    assert rc == 1
    result = json.loads(result_path.read_text())
    assert result["state"] == "error"
    assert result["error"].startswith("clean copy setup failed")
    assert not _copy_of(wt).exists()


def test_main_restores_the_sigterm_handler(tmp_path, monkeypatch):
    import signal

    wt = _make_worktree(tmp_path)
    manifest = {"stories": {"S-1": _story()}}
    monkeypatch.setattr(mr.bound_records, "get_manifest", lambda store, plan: manifest)
    monkeypatch.setattr(
        _pipeline_ci, "context_from_manifest", lambda m: _Settings(mode="off")
    )
    monkeypatch.setattr(
        _pipeline_ci, "_reverify_acceptance", lambda *a, **k: {"state": "pass", "error": ""}
    )
    monkeypatch.setattr(
        _pipeline_ci, "_reverify_build", lambda *a, **k: {"state": "pass", "error": ""}
    )
    before = signal.getsignal(signal.SIGTERM)
    mr.main(["P", "S-1", str(wt), str(tmp_path / "result.json")])
    assert signal.getsignal(signal.SIGTERM) is before


def _record_grading(monkeypatch) -> list[str]:
    seen: list[str] = []

    def _acceptance(story, worktree, key="", settings=None):
        seen.append(worktree)
        return {"state": "pass", "error": ""}

    monkeypatch.setattr(_pipeline_ci, "_reverify_acceptance", _acceptance)
    monkeypatch.setattr(
        _pipeline_ci, "_reverify_build", lambda path, settings=None: {"state": "pass", "error": ""}
    )
    return seen


def test_local_checks_inline_grades_the_copy_when_on(tmp_path, monkeypatch):
    wt = _make_worktree(tmp_path)
    seen = _record_grading(monkeypatch)
    monkeypatch.setattr(merge_local_checks, "settings_for_plan", lambda plan: _Settings())
    story = {**_story(), "worktree": str(wt)}

    result = merge_local_checks._inline("P", "S-1", story, "abc")

    assert result["state"] == "pass"
    assert seen == [str(_copy_of(wt))]
    assert not _copy_of(wt).exists()


def test_local_checks_inline_grades_the_worktree_when_off(tmp_path, monkeypatch):
    wt = _make_worktree(tmp_path)
    seen = _record_grading(monkeypatch)
    monkeypatch.setattr(
        merge_local_checks, "settings_for_plan", lambda plan: _Settings(mode="off")
    )
    merge_local_checks._inline("P", "S-1", {**_story(), "worktree": str(wt)}, "abc")
    assert seen == [str(wt)]


def test_local_checks_inline_reports_a_setup_failure_as_an_error(tmp_path, monkeypatch):
    wt = _make_worktree(tmp_path)
    _record_grading(monkeypatch)
    monkeypatch.setattr(
        merge_local_checks, "settings_for_plan", lambda plan: _Settings(setup="exit 7")
    )
    result = merge_local_checks._inline("P", "S-1", {**_story(), "worktree": str(wt)}, "abc")
    assert result["state"] == "error"
    assert result["error"].startswith("clean copy setup failed")


def test_merge_gate_inline_grades_the_copy_when_on(tmp_path, monkeypatch):
    wt = _make_worktree(tmp_path)
    seen = _record_grading(monkeypatch)
    monkeypatch.setattr(advance_merge, "settings_for_plan", lambda plan: _Settings())
    monkeypatch.setattr(mr, "detached_enabled", lambda: False)

    gate_error, wait = advance_merge._merge_reverify_gate(
        "P", "S-1", dict(_story()), str(wt), "abc", {}
    )

    assert (gate_error, wait) == ("", False)
    assert seen == [str(_copy_of(wt))]
    assert not _copy_of(wt).exists()


def test_merge_gate_inline_names_the_code_when_setup_fails(tmp_path, monkeypatch):
    wt = _make_worktree(tmp_path)
    seen = _record_grading(monkeypatch)
    monkeypatch.setattr(
        advance_merge, "settings_for_plan", lambda plan: _Settings(setup="exit 7")
    )
    monkeypatch.setattr(mr, "detached_enabled", lambda: False)

    gate_error, wait = advance_merge._merge_reverify_gate(
        "P", "S-1", dict(_story()), str(wt), "abc", {}
    )

    assert gate_error.startswith("merge re-verify harness error: clean copy setup failed")
    assert wait is False
    assert seen == []
