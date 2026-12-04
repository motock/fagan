"""Diff evidence for the overlord's high-risk merge ruling (coa-06).

The overlord rules on a high-risk merge from the verdicts, PR checks, risk and
local checks, none of which show the change itself. This module renders the
``DIFF EVIDENCE:`` block that puts the change in front of it: the diff stat,
the story's declared ``files``, the changed files outside them, the existing
tests modified or deleted, and a redacted production diff excerpt.

Every git call is read-only and runs in the story's worktree. Any failure
(no worktree, a non-zero exit, a timeout or an OSError) renders the single line
``DIFF EVIDENCE: unavailable``: missing evidence, never a pass, and never an
exception that would stop the adjudication.
"""

from __future__ import annotations

import fnmatch
import re
import subprocess
from pathlib import PurePosixPath
from typing import Any

from .merge_module_lists import LISTS as MODULE_LISTS
from .merge_module_lists import decision_forming_paths, module_lists_report
from .merge_moved_code import UNAVAILABLE as MOVED_UNAVAILABLE
from .merge_moved_code import moved_code_report
from .story_evidence import redact

#: The most characters of the redacted production diff the overlord sees.
DIFF_EXCERPT_MAX_CHARS = 24000

#: The most cut production files named on the ``not fully shown:`` line.
CUT_FILES_MAX = 20

#: Starts the line naming production files whose diff was cut.
NOT_FULLY_SHOWN = "not fully shown: "

#: The most characters of the redacted diff of modified or deleted tests shown.
TEST_DIFF_EXCERPT_MAX_CHARS = 6000

#: The most removed test function names listed before ``... and <k> more``.
TEST_NAMES_MAX = 20

#: The most file lines of the diff stat shown; the summary line always follows.
DIFF_STAT_MAX_FILES = 40

GIT_TIMEOUT_SECONDS = 30

UNAVAILABLE = "DIFF EVIDENCE: unavailable"

_DIFF_BASE = "origin/HEAD"
_DIFF_RANGE = f"{_DIFF_BASE}...HEAD"
_GIT_FLAGS = ("--no-ext-diff", "--no-color")
_TEST_DIRECTORIES = frozenset({"tests", "test"})
_TEST_BASENAMES = ("test_*.py", "*_test.py", "*.test.*", "*.spec.*")
_TEST_DEF = re.compile(r"\s*(?:async\s+)?def\s+(test_\w*)")
_PRODUCTION_CODE_PREFIXES = ("pipeline/", "app/", "scripts/")
_DIFF_HEADER = re.compile(r"diff --git a/.+ b/(.+)")
_SKIP_MARKERS = ("pytest.mark.skip", "pytest.mark.xfail", "pytest.skip(", "unittest.skip")


def is_test_file(path: str) -> bool:
    """True when *path* is a test: a ``tests/`` or ``test/`` directory or a test basename."""
    parts = PurePosixPath(path).parts
    if any(part in _TEST_DIRECTORIES for part in parts[:-1]):
        return True
    return any(fnmatch.fnmatchcase(parts[-1], pattern) for pattern in _TEST_BASENAMES)


def _git_output(story: dict[str, Any], *command: str) -> str | None:
    """Output of a read-only git command in the story's worktree, or None on failure."""
    worktree = story.get("worktree")
    if not worktree:
        return None
    try:
        proc = subprocess.run(
            ["git", *command],
            cwd=worktree,
            capture_output=True,
            text=True,
            check=False,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _git_diff(story: dict[str, Any], *args: str) -> str | None:
    """Output of ``git diff`` in the story's worktree, or None when it cannot be read."""
    return _git_output(story, "diff", *_GIT_FLAGS, *args)


def _moved_code_lines(story: dict[str, Any], paths: list[str]) -> list[str]:
    """The moved-code report for changed production Python files."""
    python_paths = [p for p in paths if p.endswith(".py")]
    base = _git_output(story, "merge-base", _DIFF_BASE, "HEAD")
    if base is None:
        return [MOVED_UNAVAILABLE]
    base = base.strip()
    files = [
        (
            path,
            _git_output(story, "show", f"{base}:{path}"),
            _git_output(story, "show", f"HEAD:{path}"),
        )
        for path in python_paths
    ]
    return moved_code_report(files)


def _list_sources(story: dict[str, Any], base: str) -> dict[str, tuple[str | None, str | None]]:
    """Each protected list's file source at the base and at HEAD (None if unreadable)."""
    return {
        name: (
            _git_output(story, "show", f"{base}:{path}"),
            _git_output(story, "show", f"HEAD:{path}"),
        )
        for name, path, _ in MODULE_LISTS
    }


def _module_list_lines(story: dict[str, Any], all_production: list[str]) -> list[str]:
    """The ``module lists:`` section: split modules missing from the protected lists."""
    try:
        return _module_list_section(story, all_production)
    except Exception:  # noqa: BLE001 - evidence must never stop adjudication
        return ["module lists: unavailable"]


def _module_list_section(story: dict[str, Any], all_production: list[str]) -> list[str]:
    base = _git_output(story, "merge-base", _DIFF_BASE, "HEAD")
    if base is None:
        return ["module lists: unavailable"]
    base = base.strip()
    added_names = _git_diff(story, "--name-only", "--no-renames", "--diff-filter=A", _DIFF_RANGE)
    if added_names is None:
        return ["module lists: unavailable"]
    added = [p for p in added_names.splitlines() if p]
    changed = [
        (
            path,
            _git_output(story, "show", f"{base}:{path}"),
            _git_output(story, "show", f"HEAD:{path}"),
        )
        for path in all_production
        if path.endswith(".py") and path not in added
    ]
    sources = _list_sources(story, base)
    return module_lists_report(
        added, changed, sources, absent_lists=_absent_lists(story, base)
    )


def _absent_lists(story: dict[str, Any], base: str) -> frozenset[str]:
    """The lists whose file the repository lacks at both the base and HEAD.

    ``git ls-tree`` prints nothing for an absent path and the path for a present
    one, so an empty answer proves absence; a git failure (None) proves nothing.
    """
    return frozenset(
        name
        for name, path, _ in MODULE_LISTS
        if _git_output(story, "ls-tree", "--name-only", base, "--", path) == ""
        and _git_output(story, "ls-tree", "--name-only", "HEAD", "--", path) == ""
    )


def _stat_lines(stat: str) -> list[str]:
    lines = stat.splitlines()
    if len(lines) > DIFF_STAT_MAX_FILES:
        lines = lines[:DIFF_STAT_MAX_FILES] + [lines[-1]]
    return lines


def _modified_or_deleted_tests(name_status: str) -> list[str]:
    """Test paths that git reports as modified (M) or deleted (D)."""
    paths = []
    for line in name_status.splitlines():
        status, _, path = line.partition("\t")
        if status in ("M", "D") and is_test_file(path):
            paths.append(path)
    return paths


def _joined(items: list[str]) -> str:
    return ", ".join(items) if items else "(none)"


class _TestFileDiff:
    """One test file's section of a ``git diff``: its status and changed lines."""

    def __init__(self, text: str) -> None:
        self.text = text
        header, _, _ = text.partition("\n@@")
        self.added = "\nnew file mode" in header
        self.deleted = "\ndeleted file mode" in header
        self.removed_lines: list[str] = []
        self.added_lines: list[str] = []
        in_hunk = False
        for line in text.splitlines():
            if line.startswith("@@"):
                in_hunk = True
            elif in_hunk and line.startswith("-"):
                self.removed_lines.append(line[1:])
            elif in_hunk and line.startswith("+"):
                self.added_lines.append(line[1:])


def _diff_sections(diff: str) -> list[str]:
    """One text per file in a ``git diff``, each starting at its ``diff --git`` line."""
    return [s for s in re.split(r"(?m)^(?=diff --git )", diff) if s.strip()]


def _split_file_diffs(diff: str) -> list[_TestFileDiff]:
    return [_TestFileDiff(section) for section in _diff_sections(diff)]


def _section_path(section: str) -> str:
    match = _DIFF_HEADER.match(section.partition("\n")[0])
    return match.group(1) if match else ""


def _decision_forming(story: dict[str, Any]) -> set[str]:
    """Modules that form merge and review decisions, read from the base branch's lists."""
    try:
        base = _git_output(story, "merge-base", _DIFF_BASE, "HEAD")
        if base is None:
            return set()
        return decision_forming_paths(_list_sources(story, base.strip())) or set()
    except Exception:  # noqa: BLE001 - evidence must never stop adjudication
        return set()


def _order_sections(sections: list[str], forming: set[str]) -> list[tuple[str, str]]:
    """``(path, text)`` with decision-forming modules first, then code, then the rest."""

    def group(path: str) -> int:
        if path in forming:
            return 0
        return 1 if path.startswith(_PRODUCTION_CODE_PREFIXES) else 2

    named = [(_section_path(section), section) for section in sections]
    return sorted(named, key=lambda item: group(item[0]))


def _shares(sizes: list[int], budget: int) -> list[int]:
    """Characters allowed per file: equal shares, unused parts shared among the rest."""
    allowed = [0] * len(sizes)
    pending = list(range(len(sizes)))
    remaining = budget
    while pending:
        share = remaining // len(pending)
        small = [i for i in pending if sizes[i] <= share]
        if not small:
            for i in pending:
                allowed[i] = share
            break
        for i in small:
            allowed[i] = sizes[i]
            remaining -= sizes[i]
        pending = [i for i in pending if i not in small]
    return allowed


def _cut_section(path: str, section: str, allowed: int) -> tuple[str, tuple[int, int] | None]:
    """*section* whole, or its leading lines within *allowed* chars plus a count line."""
    if len(section) <= allowed:
        return section, None
    lines = section.splitlines(keepends=True)
    kept: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) > allowed:
            break
        kept.append(line)
        used += len(line)
    prefix = "".join(kept)
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    footer = f"[{path}: {len(kept)} of {len(lines)} lines shown]\n"
    return prefix + footer, (len(kept), len(lines))


def _production_excerpt(redacted: str, forming: set[str]) -> tuple[str, list[str]]:
    """The budgeted excerpt of the redacted diff and the ``path (shown/total lines)`` cut files."""
    ordered = _order_sections(_diff_sections(redacted), forming)
    allowed = _shares([len(text) for _, text in ordered], DIFF_EXCERPT_MAX_CHARS)
    parts: list[str] = []
    cut: list[str] = []
    for (path, text), limit in zip(ordered, allowed, strict=True):
        shown, counts = _cut_section(path, text, limit)
        parts.append(shown)
        if counts:
            cut.append(f"{path} ({counts[0]}/{counts[1]} lines)")
    return "".join(parts).rstrip("\n"), cut


def _not_fully_shown_lines(cut: list[str]) -> list[str]:
    """The ``not fully shown:`` line and the trailing ``[truncated]`` marker, if any file was cut."""
    if not cut:
        return []
    named = cut[:CUT_FILES_MAX]
    if len(cut) > CUT_FILES_MAX:
        named.append(f"... and {len(cut) - CUT_FILES_MAX} more")
    return [NOT_FULLY_SHOWN + ", ".join(named), "[truncated]"]


def diff_was_truncated(block: str) -> bool:
    """True when the evidence *block* says a production file's diff was cut."""
    return any(line.startswith(NOT_FULLY_SHOWN) for line in block.splitlines())


def _is_assertion(line: str) -> bool:
    return line.strip().startswith("assert ") or "pytest.raises(" in line


def _test_names(lines: list[str]) -> list[str]:
    names = []
    for line in lines:
        match = _TEST_DEF.match(line)
        if match and match.group(1) not in names:
            names.append(match.group(1))
    return names


def _test_edit_lines(test_diff: str) -> list[str]:
    """The test summary lines and the redacted diff of modified or deleted tests."""
    files = _split_file_diffs(test_diff)
    existing = [f for f in files if not f.added]
    removed_asserts = sum(_is_assertion(l) for f in existing for l in f.removed_lines)
    added_asserts = sum(_is_assertion(l) for f in existing for l in f.added_lines)
    re_added = set(_test_names([l for f in files for l in f.added_lines]))
    gone = [
        name
        for name in _test_names([l for f in files for l in f.removed_lines])
        if name not in re_added
    ]
    shown = gone[:TEST_NAMES_MAX]
    if len(gone) > TEST_NAMES_MAX:
        shown.append(f"... and {len(gone) - TEST_NAMES_MAX} more")
    skips = sum(
        any(marker in line for marker in _SKIP_MARKERS)
        for f in files
        for line in f.added_lines
    )
    n_added = sum(f.added for f in files)
    n_deleted = sum(f.deleted for f in files)
    n_modified = len(files) - n_added - n_deleted
    redacted = redact("".join(f.text for f in existing))
    lines = [
        (
            f"test edits: {len(files)} test files changed "
            f"({n_added} added, {n_modified} modified, {n_deleted} deleted)"
        ),
        f"assertions in existing tests: {removed_asserts} removed, {added_asserts} added",
        f"test functions removed: {_joined(shown)}",
        f"skips or expected failures added: {skips}",
        "test diff for modified or deleted tests (redacted, first 6000 chars):",
        redacted[:TEST_DIFF_EXCERPT_MAX_CHARS] or "(none)",
    ]
    if len(redacted) > TEST_DIFF_EXCERPT_MAX_CHARS:
        lines.append("[truncated]")
    return lines


def render_diff_evidence(story: dict[str, Any]) -> str:
    """The ``DIFF EVIDENCE:`` block for *story*, or ``DIFF EVIDENCE: unavailable``."""
    return render_diff_evidence_with_module_lists(story)[0]


def render_diff_evidence_with_module_lists(story: dict[str, Any]) -> tuple[str, list[str]]:
    """The evidence block and the ``module lists:`` lines it carries (empty if unavailable)."""
    stat = _git_diff(story, "--stat", _DIFF_RANGE)
    names = _git_diff(story, "--name-only", _DIFF_RANGE)
    name_status = _git_diff(story, "--name-status", "--diff-filter=MD", _DIFF_RANGE)
    if stat is None or names is None or name_status is None:
        return UNAVAILABLE, []

    declared = list(story.get("files") or [])
    changed = [path for path in names.splitlines() if path]
    outside = [path for path in changed if path not in declared]
    production = [path for path in changed if not is_test_file(path)]
    # An empty pathspec would make ``git diff`` print the test files too.
    diff = _git_diff(story, _DIFF_RANGE, "--", *production) if production else ""
    if diff is None:
        return UNAVAILABLE, []

    all_names = _git_diff(story, "--name-only", "--no-renames", _DIFF_RANGE)
    if all_names is None:
        return UNAVAILABLE, []
    tests = [path for path in all_names.splitlines() if path and is_test_file(path)]
    test_diff = (
        _git_diff(story, "--no-renames", _DIFF_RANGE, "--", *tests) if tests else ""
    )
    if test_diff is None:
        return UNAVAILABLE, []

    all_production = [path for path in all_names.splitlines() if path and not is_test_file(path)]
    redacted = redact(diff)
    excerpt, cut = _production_excerpt(redacted, _decision_forming(story))
    modified_tests = _joined(_modified_or_deleted_tests(name_status))
    module_lists = _module_list_lines(story, all_production)
    lines = [
        "DIFF EVIDENCE:",
        "diff stat:",
        *(_stat_lines(stat) or ["(none)"]),
        f"declared files: {_joined(declared)}",
        f"outside declared files: {_joined(outside)}",
        f"existing tests modified or deleted: {modified_tests}",
        *_moved_code_lines(story, all_production),
        *module_lists,
        *_test_edit_lines(test_diff),
        (
            "production diff (redacted, decision-forming modules first, "
            f"up to {DIFF_EXCERPT_MAX_CHARS} chars):"
        ),
        excerpt or "(none)",
        *_not_fully_shown_lines(cut),
    ]
    return "\n".join(lines), module_lists
