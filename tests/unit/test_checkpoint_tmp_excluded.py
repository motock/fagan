"""The file-mode checkpoint's temporary file never enters a story commit.

The agent writes ``.agent_checkpoint.tmp`` and renames it onto
``.agent_checkpoint``. If the agent dies between the two steps, the temporary
file stays in the worktree, and ``_commit_wip``'s ``git add -A`` would commit
it (2026-12-04 hosted run: a ``wip(...): infra_failure`` commit whose only
change was that file, then a scope-gate failure).

These tests use a real temporary git repository and assert the invariant:
``_commit_wip`` never commits ``.agent_checkpoint.tmp``, removes a copy an
earlier commit tracked, and leaves look-alike names alone.
"""
import subprocess
from pathlib import Path

from pipeline.git_ops import _commit_wip

TEMP_NAME = ".agent_checkpoint.tmp"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    ).stdout


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test Runner")
    (repo / "code.py").write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _committed_names(repo: Path, rev: str) -> set[str]:
    return set(_git(repo, "show", "--name-only", "--pretty=format:", rev).split())


def test_commit_wip_creates_no_commit_for_checkpoint_temp_file_alone(tmp_path: Path):
    repo = _init_repo(tmp_path)
    before = _git(repo, "rev-parse", "HEAD").strip()
    (repo / TEMP_NAME).write_text('{"step": "12"}')

    sha = _commit_wip(str(repo), "S1", "checkpoint")

    assert sha == before
    assert _git(repo, "rev-parse", "HEAD").strip() == before


def test_commit_wip_holds_real_change_but_not_checkpoint_temp_file(tmp_path: Path):
    repo = _init_repo(tmp_path)
    before = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "code.py").write_text("x = 2\n")
    (repo / TEMP_NAME).write_text('{"step": "12"}')

    sha = _commit_wip(str(repo), "S1", "checkpoint")

    assert sha != before
    committed = _committed_names(repo, sha)
    assert "code.py" in committed
    assert TEMP_NAME not in committed


def test_commit_wip_untracks_checkpoint_temp_file_an_earlier_commit_tracked(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / TEMP_NAME).write_text('{"step": "11"}')
    _git(repo, "add", "-f", TEMP_NAME)
    _git(repo, "commit", "-q", "-m", "earlier")
    (repo / "code.py").write_text("x = 2\n")

    _commit_wip(str(repo), "S1", "checkpoint")

    assert TEMP_NAME not in _git(repo, "ls-files").split()
    assert (repo / TEMP_NAME).read_text() == '{"step": "11"}'


def test_commit_wip_commits_look_alike_names_that_are_not_the_temp_file(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / ".agent_checkpoint.tmp.py").write_text("y = 1\n")
    (repo / "agent_checkpoint.tmp").write_text("z\n")

    sha = _commit_wip(str(repo), "S1", "checkpoint")

    committed = _committed_names(repo, sha)
    assert ".agent_checkpoint.tmp.py" in committed
    assert "agent_checkpoint.tmp" in committed
