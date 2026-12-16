"""Which structural changes a story's diff made to its repository.

``classify`` is pure: it takes the top-level directory sets and the
``--name-status`` entries and decides the reasons. ``collect`` runs read-only
git against a real temporary repository, so the git plumbing is exercised too.
"""

import logging
import subprocess

import pytest

from pipeline import repo_structure as rs


def _classify(base=(), head=(), changes=()):
    return rs.classify(set(base), set(head), list(changes))


def _git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True,
    )


def _commit_files(repo, files):
    for rel, text in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")


@pytest.fixture
def repo(tmp_path):
    """A repository on master with one commit, then a feature branch."""
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "master")
    _commit_files(path, {"README.md": "hi\n", "src/app.py": "x = 1\n"})
    _git(path, "checkout", "-q", "-b", "feature")
    return path


def test_should_return_none_for_edits_in_place_only():
    result = _classify(
        base={"src"},
        head={"src"},
        changes=[("M", "src/app.py", None), ("M", "README.md", None)],
    )

    assert result is None


def test_should_report_a_new_top_level_directory_with_a_trailing_slash_path():
    result = _classify(base={"src"}, head={"src", "tools"})

    assert result == {"reasons": ["top_level_directory_added"], "paths": ["tools/"]}


def test_should_report_a_removed_top_level_directory():
    result = _classify(base={"legacy", "src"}, head={"src"})

    assert result == {"reasons": ["top_level_directory_removed"], "paths": ["legacy/"]}


def test_should_ignore_a_new_dot_directory():
    result = _classify(base={"src"}, head={"src", ".venv"})

    assert result is None


def test_should_count_a_new_github_directory():
    result = _classify(base={"src"}, head={"src", ".github"})

    assert result == {"reasons": ["top_level_directory_added"], "paths": [".github/"]}


def test_should_report_a_package_manifest_added_in_a_subdirectory():
    result = _classify(changes=[("A", "services/api/package.json", None)])

    assert result == {
        "reasons": ["package_added"],
        "paths": ["services/api/package.json"],
    }


def test_should_report_a_package_manifest_removed():
    result = _classify(changes=[("D", "tools/Cargo.toml", None)])

    assert result == {"reasons": ["package_removed"], "paths": ["tools/Cargo.toml"]}


def test_should_ignore_a_modified_pyproject():
    result = _classify(changes=[("M", "pyproject.toml", None)])

    assert result is None


def test_should_ignore_a_manifest_under_node_modules():
    result = _classify(changes=[("A", "web/node_modules/left-pad/package.json", None)])

    assert result is None


def test_should_ignore_a_manifest_under_fixtures():
    result = _classify(changes=[("A", "tests/fixtures/go.mod", None)])

    assert result is None


def test_should_report_a_modified_root_makefile():
    result = _classify(changes=[("M", "Makefile", None)])

    assert result == {"reasons": ["build_file_changed"], "paths": ["Makefile"]}


def test_should_ignore_a_modified_makefile_in_a_subdirectory():
    result = _classify(changes=[("M", "tools/Makefile", None)])

    assert result is None


def test_should_report_a_modified_workflow_file():
    result = _classify(changes=[("M", ".github/workflows/ci.yml", None)])

    assert result == {
        "reasons": ["build_file_changed"],
        "paths": [".github/workflows/ci.yml"],
    }


def test_should_ignore_a_rename_within_one_directory():
    result = _classify(changes=[("R", "svc/pyproject.toml", "svc/pyproject.bak")])

    assert result is None


def test_should_count_a_manifest_moved_to_another_directory_as_removed_and_added():
    result = _classify(changes=[("R", "new/Cargo.toml", "old/Cargo.toml")])

    assert result == {
        "reasons": ["package_added", "package_removed"],
        "paths": ["new/Cargo.toml", "old/Cargo.toml"],
    }


def test_should_ignore_a_root_claude_md_added():
    result = _classify(changes=[("A", "CLAUDE.md", None)])

    assert result is None


def test_should_cap_paths_at_20():
    base = set()
    head = {f"dir{i:02d}" for i in range(25)}

    result = _classify(base=base, head=head)

    assert len(result["paths"]) == rs.MAX_PATHS == 20
    assert result["paths"][0] == "dir00/"


def test_should_strip_control_characters_and_cut_paths_at_200_chars():
    result = _classify(head={"a\nb\x07c"})

    assert result["paths"] == ["abc/"]


def test_should_cut_paths_at_200_chars():
    result = _classify(head={"a" * 250})

    assert result["paths"] == ["a" * 200]


def test_should_list_each_reason_once_in_the_declared_order():
    result = _classify(
        base={"old"},
        head={"new"},
        changes=[
            ("A", "pkg/go.mod", None),
            ("M", "Makefile", None),
            ("D", "pkg/Cargo.toml", None),
        ],
    )

    assert result["reasons"] == [
        "top_level_directory_added",
        "top_level_directory_removed",
        "package_added",
        "package_removed",
        "build_file_changed",
    ]


def test_should_collect_a_new_top_level_directory_from_a_real_branch(repo):
    _commit_files(repo, {"tools/run.sh": "echo\n"})

    result = rs.collect(str(repo), "master")

    assert result == {"reasons": ["top_level_directory_added"], "paths": ["tools/"]}


def test_should_return_none_for_an_empty_worktree():
    assert rs.collect("", "master") is None


def test_should_return_none_for_a_missing_directory(tmp_path):
    assert rs.collect(str(tmp_path / "absent"), "master") is None


def test_should_return_none_and_warn_for_a_directory_that_is_not_a_git_repo(
    tmp_path, caplog
):
    plain = tmp_path / "plain"
    plain.mkdir()

    with caplog.at_level(logging.WARNING):
        result = rs.collect(str(plain), "master")

    assert result is None
    warnings = [r for r in caplog.records if r.getMessage() == "repo structure capture failed"]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert warnings[0].git_subcommand == "merge-base"
