"""Restore a story's worktree from its branch when the worktree directory is gone.

An operator clean-up can remove a story's worktree directory while the story is
unfinished and its branch still exists. Dispatch then needs the worktree back on
that branch: an empty directory is not a repository, and ``git worktree add -b``
refuses a branch that already exists.

When the branch exists neither locally nor on origin, the work was lost with
its host. That case is reported as ``NO_BRANCH`` so the caller can start the
story again from the default branch; it is never guessed from an unknown answer.
"""

import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import forge_auth
from .branch_guard import BranchGuardError, remote_branch_exists

RESTORED = "restored"
NOT_APPLICABLE = "not_applicable"
NO_BRANCH = "no_branch"
FAILED = "failed"

#: Bound on the local read-only git probes, as in dispatch_worktree.py.
_PROBE_TIMEOUT_S = 30


@dataclass(frozen=True)
class RestoreResult:
    """``source`` is ``local`` or ``origin`` when restored; ``reason`` is a short code when failed."""

    outcome: str
    source: str | None = None
    reason: str | None = None


class _StepFailed(Exception):
    """A git step failed; ``code`` is the short reason reported to the caller."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _path_is_free(worktree_path: Path) -> bool:
    """True when the path is absent or an empty real directory."""
    if worktree_path.is_symlink():
        return False
    if not worktree_path.exists():
        return True
    return worktree_path.is_dir() and not any(worktree_path.iterdir())


def _local_branch_state(repo_root: Path, branch: str) -> bool | None:
    """True/False for a local branch; ``None`` when the answer is unreadable.

    The dispatch tests substitute ``subprocess.run`` with a recorder that
    returns ``None``. An unreadable answer is "unknown", which leaves the
    worktree as it is today, never a crash (see dispatch_worktree._remote_tip).
    """
    try:
        completed = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise _StepFailed("branch_probe_failed") from None
    returncode = getattr(completed, "returncode", None)
    if returncode is None:
        return None
    if returncode == 0:
        return True
    if returncode == 1:
        return False
    raise _StepFailed("branch_probe_failed")


def _origin_has_branch(repo_root: Path, branch: str) -> bool:
    try:
        return remote_branch_exists(repo_root, branch)
    except BranchGuardError:
        raise _StepFailed("origin_unreachable") from None


def _run_git(repo_root: Path, args: list[str], code: str, **kwargs) -> None:
    """Run one git command from the repository root; raise ``_StepFailed(code)`` on failure."""
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        raise _StepFailed(code) from None
    if completed.returncode != 0:
        raise _StepFailed(code)


def restore_worktree(repo_root: Path, branch: str, worktree_path: Path) -> RestoreResult:
    """Put ``branch`` back in ``worktree_path`` when its directory is absent or empty.

    Restores when the path is absent or an empty directory AND the branch exists
    locally or only on origin. When the path is free and the branch exists in
    neither place (confirmed, not unknown) the result is ``NO_BRANCH``. An
    unreachable origin is ``FAILED`` rather than ``NO_BRANCH``, and any other
    case is ``NOT_APPLICABLE``; none of these touch the path.
    """
    repo_root = Path(repo_root)
    if not _path_is_free(worktree_path):
        return RestoreResult(NOT_APPLICABLE)
    try:
        local = _local_branch_state(repo_root, branch)
        if local is None:
            return RestoreResult(NOT_APPLICABLE)
        if not local and not _origin_has_branch(repo_root, branch):
            return RestoreResult(NO_BRANCH)
        # The removed directory leaves a registration that makes `add` refuse.
        _run_git(repo_root, ["worktree", "prune"], "prune_failed",
                 timeout=_PROBE_TIMEOUT_S)
        if local:
            _run_git(repo_root, ["worktree", "add", str(worktree_path), branch],
                     "worktree_add_failed")
            return RestoreResult(RESTORED, source="local")
        _run_git(
            repo_root,
            ["fetch", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
            "fetch_failed",
            **forge_auth.env_kw(),
        )
        _run_git(
            repo_root,
            ["worktree", "add", "-b", branch, str(worktree_path), f"origin/{branch}"],
            "worktree_add_failed",
        )
    except _StepFailed as exc:
        return RestoreResult(FAILED, reason=exc.code)
    return RestoreResult(RESTORED, source="origin")


def log_restore(
    plan_name: str, story_key: str | None, branch: str, result: RestoreResult
) -> None:
    """One INFO record for a restore, WARN for a failed one; fields only, never a path."""
    fields = {"plan": plan_name, "story_key": story_key, "branch": branch}
    if result.outcome == RESTORED:
        logging.getLogger("pipeline").info(
            "story worktree restored from its branch",
            extra={**fields, "source": result.source},
        )
    elif result.outcome == FAILED:
        logging.getLogger("pipeline").warning(
            "story worktree restore failed",
            extra={**fields, "reason": result.reason},
        )
