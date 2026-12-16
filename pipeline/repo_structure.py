"""Structural changes a landed story made to its repository.

A story is structural when its diff adds or removes a top-level directory, adds
or removes a package manifest, or changes a build entry file at the repository
root (or a GitHub workflow). Edits to files in place are never structural, so a
later story can tell when the repository's CLAUDE.md/AGENTS.md may be stale.

Every git call is read-only (see ``pipeline.worktree_diff._git``).
"""

import logging
import os
import unicodedata
from pathlib import Path, PurePosixPath
from typing import Any

from pipeline.worktree_diff import _git

logger = logging.getLogger(__name__)

REASONS = (
    "top_level_directory_added",
    "top_level_directory_removed",
    "package_added",
    "package_removed",
    "build_file_changed",
)
MAX_PATHS = 20
MAX_PATH_CHARS = 200

_MANIFEST_NAMES = frozenset(
    {
        "package.json",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "Cargo.toml",
        "go.mod",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "settings.gradle",
        "settings.gradle.kts",
        "Gemfile",
        "composer.json",
        "mix.exs",
        "Package.swift",
    }
)
_MANIFEST_SUFFIXES = (".csproj",)
_BUILD_ROOT_NAMES = frozenset(
    {
        "Makefile",
        "GNUmakefile",
        "justfile",
        "Justfile",
        "Taskfile.yml",
        "Taskfile.yaml",
        "CMakeLists.txt",
        "tox.ini",
        "noxfile.py",
        "Dockerfile",
        "compose.yaml",
        "compose.yml",
        "docker-compose.yml",
        "docker-compose.yaml",
        ".gitlab-ci.yml",
    }
)
_BUILD_ROOT_PREFIX = "Dockerfile."
_WORKFLOW_DIR = (".github", "workflows")
_WORKFLOW_SUFFIXES = (".yml", ".yaml")
_IGNORED_PACKAGE_SEGMENTS = frozenset({"node_modules", "vendor", "third_party", "testdata", "fixtures"})
_NEVER_COUNTED = frozenset({"CLAUDE.md", "AGENTS.md"})
_KEPT_DOT_DIRECTORIES = frozenset({".github"})


def _visible_top_level(names: set[str]) -> set[str]:
    """Drop dot-directories, except ``.github``, which is structural."""
    return {n for n in names if not n.startswith(".") or n in _KEPT_DOT_DIRECTORIES}


def _is_manifest(path: str) -> bool:
    parts = PurePosixPath(path).parts
    if _IGNORED_PACKAGE_SEGMENTS.intersection(parts):
        return False
    name = parts[-1]
    return name in _MANIFEST_NAMES or name.endswith(_MANIFEST_SUFFIXES)


def _is_build_entry(path: str) -> bool:
    parts = PurePosixPath(path).parts
    name = parts[-1]
    if len(parts) == 1:
        return name in _BUILD_ROOT_NAMES or name.startswith(_BUILD_ROOT_PREFIX)
    return (
        len(parts) == 3
        and parts[:2] == _WORKFLOW_DIR
        and name.endswith(_WORKFLOW_SUFFIXES)
    )


def _sanitize(path: str) -> str:
    """Strip control characters (category Cc) and cut to MAX_PATH_CHARS."""
    kept = "".join(ch for ch in path if unicodedata.category(ch) != "Cc")
    return kept[:MAX_PATH_CHARS]


def _package_triggers(status: str, path: str, old_path: str | None) -> tuple[list[str], list[str]]:
    """Return (reasons, triggering paths) for one change's manifest effects."""
    if status in ("A", "C"):
        return (["package_added"], [path]) if _is_manifest(path) else ([], [])
    if status == "D":
        return (["package_removed"], [path]) if _is_manifest(path) else ([], [])
    if status == "R" and old_path is not None:
        if PurePosixPath(old_path).parent == PurePosixPath(path).parent:
            return [], []
        reasons: list[str] = []
        paths: list[str] = []
        if _is_manifest(old_path):
            reasons.append("package_removed")
            paths.append(old_path)
        if _is_manifest(path):
            reasons.append("package_added")
            paths.append(path)
        return reasons, paths
    return [], []


def _build_triggers(status: str, path: str, old_path: str | None) -> list[str]:
    """Return the build entry paths this change touches (modifications included)."""
    touched = [path] if _is_build_entry(path) else []
    if status == "R" and old_path is not None and _is_build_entry(old_path):
        touched.append(old_path)
    return touched


def classify(
    base_dirs: set[str],
    head_dirs: set[str],
    changes: list[tuple[str, str, str | None]],
) -> dict[str, Any] | None:
    """Decide the structural reasons for one story's diff.

    ``changes`` are ``(status_letter, path, old_path)`` entries from
    ``git diff --name-status``, where ``path`` is the destination of a rename
    or copy and ``old_path`` its source. Returns None when no reason applies.
    """
    reasons: set[str] = set()
    triggered: list[str] = []

    base_visible = _visible_top_level(base_dirs)
    head_visible = _visible_top_level(head_dirs)
    added_dirs = sorted(head_visible - base_visible)
    removed_dirs = sorted(base_visible - head_visible)
    if added_dirs:
        reasons.add("top_level_directory_added")
        triggered.extend(f"{name}/" for name in added_dirs)
    if removed_dirs:
        reasons.add("top_level_directory_removed")
        triggered.extend(f"{name}/" for name in removed_dirs)

    for status, path, old_path in changes:
        if PurePosixPath(path).name in _NEVER_COUNTED or (
            old_path is not None and PurePosixPath(old_path).name in _NEVER_COUNTED
        ):
            continue
        package_reasons, package_paths = _package_triggers(status, path, old_path)
        reasons.update(package_reasons)
        triggered.extend(package_paths)
        build_paths = _build_triggers(status, path, old_path)
        if build_paths:
            reasons.add("build_file_changed")
            triggered.extend(build_paths)

    if not reasons:
        return None
    cleaned = {_sanitize(p) for p in triggered}
    cleaned.discard("")
    return {
        "reasons": [r for r in REASONS if r in reasons],
        "paths": sorted(cleaned)[:MAX_PATHS],
    }


def _names_from_z(output: str) -> set[str]:
    return {name for name in output.split("\0") if name}


def _parse_name_status(output: str) -> list[tuple[str, str, str | None]] | None:
    """Parse ``git diff --name-status -z``; None when the stream is malformed."""
    tokens = output.split("\0")
    if tokens and tokens[-1] == "":
        tokens.pop()
    changes: list[tuple[str, str, str | None]] = []
    index = 0
    while index < len(tokens):
        status = tokens[index]
        if not status:
            return None
        letter = status[0]
        if letter in ("R", "C"):
            if index + 2 >= len(tokens):
                return None
            changes.append((letter, tokens[index + 2], tokens[index + 1]))
            index += 3
        else:
            if index + 1 >= len(tokens):
                return None
            changes.append((letter, tokens[index + 1], None))
            index += 2
    return changes


def _capture(worktree: Path, args: list[str]) -> str | None:
    """Run one read-only git call; log one WARNING naming the subcommand on failure."""
    output = _git(worktree, args)
    if output is None:
        logger.warning("repo structure capture failed", extra={"git_subcommand": args[0]})
    return output


def collect(worktree: str, base_ref: str) -> dict[str, Any] | None:
    """Return the structural reasons for the diff from the merge base to HEAD.

    None when the worktree is unusable, when no reason applies, or when a git
    call fails. Never raises.
    """
    if not worktree or not os.path.isdir(worktree):
        return None
    root = Path(worktree)
    base = _capture(root, ["merge-base", base_ref, "HEAD"])
    if base is None:
        return None
    merge_base = base.strip()
    base_listing = _capture(root, ["ls-tree", "-d", "--name-only", "-z", merge_base])
    if base_listing is None:
        return None
    head_listing = _capture(root, ["ls-tree", "-d", "--name-only", "-z", "HEAD"])
    if head_listing is None:
        return None
    diff = _capture(root, ["diff", "--name-status", "-z", "-M", merge_base, "HEAD"])
    if diff is None:
        return None
    changes = _parse_name_status(diff)
    if changes is None:
        logger.warning("repo structure capture failed", extra={"git_subcommand": "diff"})
        return None
    return classify(_names_from_z(base_listing), _names_from_z(head_listing), changes)
