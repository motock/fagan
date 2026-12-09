"""Per-worktree pytest temp roots.

pytest keeps its temp folders under ``<tmp>/pytest-of-<user>`` and, when a
session starts, deletes all but the three newest. Every story on a host runs
as the same user, so a fourth concurrent session deletes a folder a still
running session is using. ``PYTEST_DEBUG_TEMPROOT`` moves that root; this
module gives each worktree its own root so sessions never share one.

In docker sandbox mode the variable is not forwarded (only the explicit env is
passed in) and the container has its own /tmp, so the shared-root race does not
apply there.
"""

import logging
import os
import shutil
import stat
import tempfile
from pathlib import Path

logger = logging.getLogger("pipeline")

PYTEST_TEMPROOT_ENV = "PYTEST_DEBUG_TEMPROOT"
_ROOT_DIRNAME = "pipeline-pytest"
_ROOT_MODE = 0o700


def _worktree_name(worktree: Path) -> str:
    """The worktree folder name, validated as one plain path component."""
    name = Path(worktree).name
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        raise ValueError("worktree name is not a single path component")
    return name


def _root_path(worktree: Path) -> Path:
    """The pytest temp root path for ``worktree``; nothing is created."""
    return Path(tempfile.gettempdir()) / _ROOT_DIRNAME / _worktree_name(Path(worktree))


def temproot_for(worktree: Path) -> Path:
    """Return the pytest temp root for ``worktree``, creating it 0700 if missing.

    The root lives under the system temp folder, never inside the worktree, so
    it cannot show up in ``git status``.
    """
    root = _root_path(worktree)
    root.parent.mkdir(mode=_ROOT_MODE, parents=True, exist_ok=True)
    try:
        root.mkdir(mode=_ROOT_MODE)
    except FileExistsError:
        pass
    if not stat.S_ISDIR(os.lstat(root).st_mode):
        raise OSError("pytest temp root is not a directory")
    return root


def with_temproot(env: dict[str, str], worktree: Path) -> dict[str, str]:
    """Return ``env`` with ``PYTEST_DEBUG_TEMPROOT`` set for ``worktree``.

    A value already present and non-empty in ``env`` is an operator's choice
    and is kept as it is.
    """
    if env.get(PYTEST_TEMPROOT_ENV):
        return env
    return {**env, PYTEST_TEMPROOT_ENV: str(temproot_for(worktree))}


def remove_temproot(worktree: Path, *, story_key: str) -> None:
    """Best effort: delete the worktree's pytest temp root. Never raises.

    Logs carry the story key and the error type only, never a path.
    """
    try:
        shutil.rmtree(_root_path(worktree))
    except (OSError, ValueError) as exc:
        logger.warning(
            "could not remove pytest temp root",
            extra={"story_key": story_key, "error_type": type(exc).__name__},
        )
