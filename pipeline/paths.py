"""Path constants for the pipeline MCP server.

These are read once at import time from env vars and re-imported into
pipeline_mcp_server.py, which is the surface tests patch (p.PLAN_DIR = ...).
Server functions read them as free variables, which resolve to the
pipeline_mcp_server module globals (the re-exported, patchable bindings) -
so moving only the *definitions* here is safe; no function that reads them
as free variables moves with them.

Functions that read REPO_ROOT as a free variable (_default_branch,
_repo_root_for, _scoped_repo_root) stay in pipeline_mcp_server.py for the
same reason: tests monkeypatch p.REPO_ROOT and expect those functions to
see the patched value, which only works while they live in the same module
as the patched binding.

_WORKTREE_LOG_EXCLUDES + _exclude_worktree_logs_from_tracking move here
because tests don't patch them and they're a pure leaf helper.
"""

import os
from collections.abc import Iterable
from pathlib import Path

from .checkpoint_drop import TEMP_NAME

PLAN_DIR = Path(os.environ.get("PLAN_DIR", "~/.claude/plans")).expanduser()
WORKTREE_ROOT = Path(os.environ.get("WORKTREE_ROOT", "~/.claude/worktrees")).expanduser()
AGENTS_DIR = Path(os.environ.get("AGENTS_DIR", "~/.claude/agents")).expanduser()
POLICY_PATH = Path(os.environ.get("OVERLORD_POLICY", "~/.claude/overlord-policy.md")).expanduser()
USAGE_STATE_PATH = Path(os.environ.get("USAGE_STATE_PATH", "~/.claude/usage_state.json")).expanduser()


def configured_plan_dir() -> Path:
    """Return the configured plan directory, read from this module at call time.

    Modules that only report or resolve configuration call this instead of
    reading PLAN_DIR, so a rebound ``paths.PLAN_DIR`` is seen on the next call.
    The name is looked up in this module's globals rather than written as a
    bare reference, so the accessor is the one place that resolves it.
    """
    return Path(globals()["PLAN_DIR"])


def default_notification_config_path() -> Path:
    """Return the default notification config file, ``PLAN_DIR/notifications.json``."""
    return configured_plan_dir() / "notifications.json"


# Observability artifacts a dispatched/reviewed agent writes into its own
# worktree (agent.log, review.log) but must NEVER be trackable by git. Mode
# 17: review.log starts untracked (harmless), but a rework cycle's auto
# WIP-commit (`git add -A`) tracks it if the story gets REQUEST_CHANGES;
# the next review cycle's append then makes it a modified tracked file, and
# the pre-merge rebase (Mode 9's gate) refuses on "unstaged changes" -
# failing an already-APPROVED, ground-truth-correct story 3 retries running.
# .git/info/exclude is shared across every worktree of a repo (verified:
# `git rev-parse --git-path info/exclude` from inside a worktree resolves to
# the MAIN repo's .git/info/exclude, not a per-worktree file), so writing it
# once per repo, idempotently, covers every past and future worktree.
#
# .agent_plan.md/.agent_scratchpad.md (GUIDED_DECOMPOSITION_PLAN.md) are the
# same kind of untracked runtime artifact as agent.log/review.log - written
# into the worktree outside of any commit, and vulnerable to the identical
# Mode 17 failure (a rework's `git add -A` WIP-commit would track them,
# dirtying the tree ahead of the pre-merge rebase) if not excluded up front.
#
# .agent_plan_src_hash (the checklist-reuse guard's companion hash, see
# commit 9a45803) is the same class of artifact and hit the same failure live
# (2026-08-13): it was never excluded, so a WIP commit's `git add -A` tracked
# it, and the pre-merge rebase then failed on an add/add conflict against the
# copy that had leaked onto the default branch - terminal-failing an
# otherwise-green story's merge gate (P3-6, 3/3 attempts exhausted).
# Files the local driver and the done watcher write into a story's worktree.
# A team repo's .gitignore usually has no line for them (core's does), so a
# `git add -A` swept them into a story commit: the scope gate parked
# otp-03's calc-06 story on .agent_transcript.json and .agent_done.consumed
# through three review cycles (hosted run 6, 2026-11-23).
_AGENT_RUNTIME_FILES = (
    ".agent_transcript.json",
    ".agent_done",
    ".agent_done.consumed",
    # The file-mode checkpoint's temporary name (checkpoint_drop.TEMP_NAME): a
    # worktree left holding it after a crash must not be committed.
    TEMP_NAME,
)

_WORKTREE_LOG_EXCLUDES = (
    # "*.log.ts" (not just "agent.log.ts"): spawn_local writes a timestamp
    # sidecar for EVERY log it opens - agent.log, review.log, test_author.log,
    # rework_test_author.log and grading.log - and the repo .gitignore's
    # "*.log" does NOT match "foo.log.ts". Naming only agent.log.ts left the
    # other four untracked-and-unignored, so _commit_wip's `git add -A` swept
    # them into story commits (a stray test_author.log.ts reached
    # agent/chatreload-1 on 2026-09-11).
    # spawn_local opens a bare .log for every phase it runs; exclude them here
    # rather than relying on the host repo's .gitignore.
    "*.log", "agent.log", "*.log.ts", "*.log.raw", "review.log", ".agent_plan.md",
    ".agent_scratchpad.md", ".agent_scratchpad*.md", "*agent_scratchpad*.md", ".agent_plan_src_hash",
    # The baseline-snapshot marker dispatch.py writes into a freshly created
    # worktree BEFORE the test-author phase and the executor run. Same Mode 17
    # exposure as .agent_plan_src_hash above (and the same reason .tdd_split_test_author_done is excluded above): the story's first
    # _commit_wip `git add -A` tracks it, and the pre-merge rebase then
    # replays it and refuses on the dirty tree, terminal-failing an
    # otherwise-green story.
    ".tdd_split_test_author_done",
    ".dispatch_baseline_test_checked",
    *_AGENT_RUNTIME_FILES,
)


def _exclude_worktree_logs_from_tracking(
    repo_root: Path, extra: Iterable[str] = ()
) -> None:
    """Best-effort: append _WORKTREE_LOG_EXCLUDES to repo_root/.git/info/exclude
    if not already present. Never raises - this is a hygiene fix, not a
    correctness requirement, and must not break dispatch if the repo's .git
    layout is unexpected (e.g. a submodule, or repo_root not actually a git repo yet in some caller). Callers may also pass ``extra``, an iterable of additional path names to exclude alongside _WORKTREE_LOG_EXCLUDES; it defaults to ``()`` and is never mutated.
    """
    try:
        info_dir = repo_root / ".git" / "info"
        info_dir.mkdir(parents=True, exist_ok=True)
        exclude_path = info_dir / "exclude"
        existing = exclude_path.read_text() if exclude_path.exists() else ""
        names = (*_WORKTREE_LOG_EXCLUDES, *extra)
        missing = [name for name in names if name not in existing]
        if missing:
            with exclude_path.open("a") as f:
                if existing and not existing.endswith("\n"):
                    f.write("\n")
                for name in missing:
                    f.write(f"{name}\n")
    except OSError:
        pass


__all__ = [
    "AGENTS_DIR",
    "PLAN_DIR",
    "POLICY_PATH",
    "USAGE_STATE_PATH",
    "WORKTREE_ROOT",
    "_WORKTREE_LOG_EXCLUDES",
    "_exclude_worktree_logs_from_tracking",
    "configured_plan_dir",
    "default_notification_config_path",
]