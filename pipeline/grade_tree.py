"""A clean copy of a worktree's commit for the pre-merge checks.

With ``grade_clean_tree`` = ``on`` the merge gate runs the tests, build and
lint in a new checkout of the worktree's HEAD instead of in the worktree. The
copy holds the commit, the plan's acceptance fixtures and what setup installs,
and nothing else: ignored files, uncommitted edits and installed tools of the
worktree are not in it. With ``off`` or ``shadow`` the worktree is used as it
always was.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import pytest_temproot, tenant_exec
from .build_detect import _provision_worktree_venv
from .clean_env import test_run_env
from .settings_resolve import SETTINGS_ERROR_SOURCE

logger = logging.getLogger("pipeline")

__all__ = [
    "TREE_SUFFIX",
    "GradeTreeError",
    "checked_tree",
    "clean_tree",
    "clean_tree_mode",
]

# fagan-enterprise matches this exact text; a story key cannot hold "~", so the
# name never collides with another story's worktree.
TREE_SUFFIX = "~recheck"

_GIT_TIMEOUT_S = 120
_SETUP_TIMEOUT_S = 1800


class GradeTreeError(RuntimeError):
    """The clean copy could not be made, prepared or removed.

    ``code`` is a fixed phrase that is safe to show: it holds no path and no
    command output.
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def clean_tree_mode(settings: Any) -> str:
    """The resolved ``grade_clean_tree`` value; an unreadable setting raises."""
    resolved = settings.resolve("grade_clean_tree")
    if resolved.get("source") == SETTINGS_ERROR_SOURCE:
        raise GradeTreeError("clean copy setting unreadable")
    return str(resolved.get("value"))


@contextmanager
def checked_tree(story: dict[str, Any], worktree: str, settings: Any) -> Iterator[str]:
    """Yield the directory the pre-merge checks run in.

    The worktree itself when the mode is not ``on`` or the worktree is missing,
    else a prepared clean copy that is removed on exit.
    """
    if clean_tree_mode(settings) != "on" or not worktree or not Path(worktree).is_dir():
        yield worktree
        return
    with clean_tree(story, worktree, settings) as tree:
        yield tree


@contextmanager
def clean_tree(story: dict[str, Any], worktree: str, settings: Any) -> Iterator[str]:
    """Make and prepare the clean copy, yield its path, remove it on every exit."""
    root = Path(worktree)
    copy = root.parent / (root.name + TREE_SUFFIX)
    _remove(root, copy, strict=True)
    try:
        _create(root, copy)
        _write_fixtures(story, copy)
        _run_setup(copy, settings)
        yield str(copy)
    finally:
        _remove(root, copy, strict=False)
        if pytest_temproot._root_path(copy).exists():
            pytest_temproot.remove_temproot(copy, story_key=str(story.get("key") or ""))


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        timeout=_GIT_TIMEOUT_S,
    )


def _remove(root: Path, copy: Path, *, strict: bool) -> None:
    """Remove the copy and its git bookkeeping; *strict* raises when it stays."""
    try:
        if copy.is_symlink():
            copy.unlink()
        elif copy.exists():
            shutil.rmtree(copy)
        _git(root, "worktree", "prune")
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("clean copy removal failed", extra={"error_type": type(exc).__name__})
    if os.path.lexists(copy):
        if strict:
            raise GradeTreeError("clean copy could not be removed")
        logger.warning("clean copy was left behind")


def _create(root: Path, copy: Path) -> None:
    try:
        sha = _git(root, "rev-parse", "HEAD")
        if sha.returncode != 0 or not sha.stdout.strip():
            raise GradeTreeError("clean copy could not be created")
        made = _git(
            root,
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "--detach",
            str(copy),
            sha.stdout.strip(),
        )
    except (OSError, subprocess.SubprocessError):
        raise GradeTreeError("clean copy could not be created") from None
    if made.returncode != 0:
        raise GradeTreeError("clean copy could not be created")


def _refused() -> GradeTreeError:
    return GradeTreeError("clean copy fixture path refused")


def _write_fixtures(story: dict[str, Any], copy: Path) -> None:
    """Write each acceptance fixture from the plan's source, never from the worktree."""
    for entry in story.get("acceptance") or []:
        path, source = entry.get("path"), entry.get("source")
        if not path or not source:
            continue
        try:
            _write_fixture(copy, str(path), str(source))
        except OSError:
            raise _refused() from None


def _write_fixture(copy: Path, path: str, source: str) -> None:
    """Write one fixture, walking the path one part at a time with ``lstat``.

    A part that exists must be a real directory: a link committed in the branch
    is refused rather than followed.
    """
    rel = Path(path)
    if rel.is_absolute() or not rel.parts or ".." in rel.parts or ".git" in rel.parts:
        raise _refused()
    current = copy
    for part in rel.parts[:-1]:
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            os.mkdir(current)
            continue
        if not stat.S_ISDIR(mode):
            raise _refused()
    target = current / rel.parts[-1]
    try:
        mode = os.lstat(target).st_mode
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISDIR(mode):
            raise _refused()
        target.unlink()
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(source)


def _run_setup(copy: Path, settings: Any) -> None:
    """Install what the checks need: ``grade_setup``, else the default provisioning."""
    command = str(settings.resolve("grade_setup").get("value") or "")
    env = test_run_env(os.environ)
    try:
        if command:
            _run_step(["sh", "-c", command], copy, env)
            return
        _provision_worktree_venv(copy)
        if (copy / "package-lock.json").exists():
            _run_step(["npm", "ci"], copy, env)
    except subprocess.CalledProcessError as exc:
        _setup_failed(exc.returncode)
    except (OSError, subprocess.SubprocessError, tenant_exec.CommandWrapError):
        _setup_failed(None)


def _run_step(argv: list[str], copy: Path, env: dict[str, str]) -> None:
    done = subprocess.run(
        tenant_exec.wrap(argv, cwd=str(copy), kind="setup"),
        cwd=copy,
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=_SETUP_TIMEOUT_S,
    )
    if done.returncode != 0:
        raise subprocess.CalledProcessError(done.returncode, argv[0])


def _setup_failed(exit_code: int | None) -> None:
    logger.warning("clean copy setup failed", extra={"exit_code": exit_code})
    suffix = "" if exit_code is None else f" (exit {exit_code})"
    raise GradeTreeError("clean copy setup failed" + suffix) from None
