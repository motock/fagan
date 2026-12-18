"""Story ``files`` scope gate: keep production changes inside declared scope.

The scope gate grades a branch's changed paths against the story's declared
``files`` list.  It only applies when a story declares ``files``: a story
whose brief names no ``files`` scope is never gated.

Two live incidents motivate the gate:

* a stray edit to ``scripts/pipeline-env.sh`` while the story's ``files``
  named only ``pipeline/foo.py``;
* a whole new top-level ``httpx/`` package (``httpx/__init__.py`` +
  ``httpx/_client.py``) vendored into the repo root, invisible to a per-file
  ``files`` list because the *directory* was new.

The module is a pure classifier plus a thin git adapter:

* ``is_test_path`` -- test paths are always allowed to change.
* ``scope_violations`` -- pure; returns the sorted, de-duplicated violation
  lines (``[]`` when clean) and never mutates its arguments.
* ``check_branch_scope`` -- runs ``git diff --name-only --no-renames
  <base_ref>..HEAD`` and ``git ls-tree --name-only <base_ref>`` in a
  worktree and delegates to ``scope_violations``.  It fails open: any git
  failure, ``OSError`` or timeout yields ``[]`` so the reviewer still runs.
  It also loads the repo's ``.fagan.json`` (via
  :func:`pipeline.repo_config.load_repo_config`) and passes its
  ``test_globs`` to ``scope_violations``; an invalid config is reported as
  a ``".fagan.json: invalid - ..."`` violation line instead of crashing.
"""

from __future__ import annotations

import fnmatch
import subprocess
from pathlib import Path, PurePosixPath

from pipeline import testfiles
from pipeline.repo_config import RepoConfigError, load_repo_config
from pipeline.scope_conflict import SCOPE_CONFLICT_PREFIX

SCOPE_GATE_HEADER = (
    "SCOPE GATE: this branch changes production paths outside the story's "
    "declared `files` scope."
)

# The remedy appended to the gate's REQUEST_CHANGES feedback. Its reader may be
# a local agent whose bash tool refuses destructive git commands and whose
# restore_file tool restores from the LAST COMMIT, which already contains the
# out-of-scope change. So the remedy must be runnable there: it names only
# commands that harness allows and never spells out a blocked one.
SCOPE_GATE_REMEDY = (
    "Revert each listed change so the branch matches the base again. "
    "For a file that exists on the base branch, restore its exact base "
    "content with `git show origin/<default-branch>:<path> > <path>` (the "
    "default branch as fetched from origin, e.g. origin/master; never a "
    "possibly stale local branch). "
    "For a file this branch added, run `git rm <path>`. "
    "Do not use restore_file for this: it restores from the last commit, "
    "which already contains the out-of-scope change. "
    "Then commit the revert in the same step, so the last commit stops "
    "carrying it. "
    "If the brief requires a listed change, call request_decision naming the "
    "path and why the brief needs it; if that tool is unavailable, do not "
    f"revert; end your turn with one line per path in the form "
    f"`{SCOPE_CONFLICT_PREFIX} <path> :: <why the brief needs it>`. Never delete a test or fixture to satisfy "
    "this gate."
)

# Upper bound for each git invocation; the gate fails open on timeout.
_GIT_TIMEOUT_SECONDS = 30


def is_test_path(path: str) -> bool:
    """Return True if *path* looks like a test file in any supported language.

    Delegates to :func:`pipeline.testfiles.is_test_path`.
    """
    return testfiles.is_test_path(path)


def _matches_test_glob(path: str, test_globs: tuple[str, ...]) -> bool:
    """Return True if *path* matches any of the repo's declared test globs.

    Uses ``PurePosixPath.full_match`` (Python 3.13+); on older interpreters
    falls back to ``fnmatch.fnmatchcase``, where ``**`` then matches across
    ``/`` just as it does here.
    """
    pure = PurePosixPath(path)
    try:
        return any(pure.full_match(g) for g in test_globs)
    except AttributeError:  # Python 3.10-3.12: no PurePath.full_match
        return any(fnmatch.fnmatchcase(path, g) for g in test_globs)


def _outside_scope_line(path: str, directory_entries: list[str]) -> str:
    """Name a path outside ``files``; say why when a directory entry covers it.

    ``files`` matches exact paths only, so a directory entry never admits the
    path under it. The line names that entry so the rework does not hunt for a
    scope bug that is really a mis-declared ``files`` list.
    """
    line = f"{path}: outside this story's `files` scope"
    entry = next((d for d in directory_entries if path.startswith(d)), None)
    if entry is None:
        return line
    return f"{line} (`{entry}` is a directory entry; `files` matches exact paths only)"


def scope_violations(
    changed_paths: list[str],
    allowed: list[str],
    base_top_level: set[str],
    test_globs: tuple[str, ...] = (),
) -> list[str]:
    """Grade changed paths against the story's declared ``files`` scope.

    Pure: builds new collections, never mutates the arguments and never
    shells out.  Returns sorted, de-duplicated violation lines; ``[]`` when
    clean.

    ``test_globs`` are the repo's declared ``.fagan.json`` ``test_globs``: a
    changed path matching any glob is a test path and is always allowed, in
    addition to what :func:`is_test_path` recognises.
    """
    directory_entries = [entry for entry in allowed if entry.endswith("/")]
    lines = [
        _outside_scope_line(p, directory_entries)
        for p in changed_paths
        if not is_test_path(p)
        and not _matches_test_glob(p, test_globs)
        and p not in allowed
    ]

    top_dirs = {p.split("/")[0] for p in changed_paths if "/" in p}
    for top in top_dirs:
        if top in base_top_level:
            continue
        if f"{top}/__init__.py" not in changed_paths:
            continue
        if any(entry.startswith(f"{top}/") for entry in allowed):
            continue
        lines.append(f"{top}/: new top-level package not present at the branch base")

    return sorted(set(lines))


def check_branch_scope(
    worktree: str,
    base_ref: str | None,
    allowed: list[str],
) -> list[str]:
    """Grade the branch's changed paths in ``worktree`` against ``allowed``.

    ``base_ref is None`` means there is nothing to compare against, so the
    gate passes without running git.  Any git failure, ``OSError`` or
    timeout fails open (``[]``) so the reviewer still runs.
    """
    if base_ref is None:
        return []

    try:
        diff = subprocess.run(
            ["git", "diff", "--name-only", "--no-renames", f"{base_ref}..HEAD"],
            cwd=worktree,
            capture_output=True,
            text=True,
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
        if diff.returncode != 0:
            return []
        tree = subprocess.run(
            ["git", "ls-tree", "--name-only", base_ref],
            cwd=worktree,
            capture_output=True,
            text=True,
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
        if tree.returncode != 0:
            return []
    except (OSError, subprocess.SubprocessError):
        return []

    changed = [line.strip() for line in diff.stdout.splitlines() if line.strip()]
    base_top_level = {line.strip() for line in tree.stdout.splitlines() if line.strip()}

    try:
        config = load_repo_config(Path(worktree))
    except RepoConfigError as exc:
        return [f".fagan.json: invalid - {exc}"]
    globs = tuple((config or {}).get("test_globs", ()))
    return scope_violations(changed, allowed, base_top_level, test_globs=globs)
