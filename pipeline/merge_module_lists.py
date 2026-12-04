"""Module-list completeness check for the overlord's diff evidence (ome-03).

Two lists name modules that need special handling: ``PROTECTED_MODULES`` in
``pipeline/triage_scope_actions.py`` and ``_VERDICT_FORMING_MODULES`` in
``pipeline/review_logic.py``. When a story splits a listed module, the new
module must be listed too. This pure module checks that mechanically from
source text passed in; nothing is read or imported from the worktree.
"""

from __future__ import annotations

import ast
import difflib
import logging
from collections.abc import Mapping, Sequence

logger = logging.getLogger(__name__)

#: A listed file that loses this many lines, or any function, counts as split.
MIN_REMOVED_LINES = 20

COMPLETE = "module lists: complete"

#: Marks a report line that states a missing list entry; see ``missing_entries``.
MISSING_MARKER = ": new module, MISSING from "

#: Most listed modules named on a MISSING line before ``and <k> more``.
MAX_NAMED_SOURCES = 3

#: ``(list name, file holding the list, directory its entries are relative to)``.
LISTS = (
    ("PROTECTED_MODULES", "pipeline/triage_scope_actions.py", ""),
    ("_VERDICT_FORMING_MODULES", "pipeline/review_logic.py", "pipeline/"),
)

#: List name to the list file's source at the base and at HEAD (None if unreadable).
ListSources = Mapping[str, tuple[str | None, str | None]]

_SCANNED_PREFIXES = ("pipeline/", "app/", "scripts/")


def missing_entries(lines: list[str]) -> list[str]:
    """The report lines that state a module MISSING from a protected list."""
    return [line for line in lines if MISSING_MARKER in line]


def _lost_code_text(split_from: list[str]) -> str:
    named = ", ".join(split_from[:MAX_NAMED_SOURCES])
    extra = len(split_from) - MAX_NAMED_SOURCES
    return f"{named}, and {extra} more" if extra > 0 else named


def unavailable(name: str) -> str:
    return f"module lists: unavailable ({name})"


def not_applicable(name: str, path: str) -> str:
    """The line for a list whose file the repository does not have at all."""
    return f"module lists: not applicable ({name}: this repository has no {path})"


def _listed(source: str | None, name: str, prefix: str) -> set[str] | None:
    """Paths in the list assigned to *name* in *source*, or None if unreadable."""
    if source is None:
        return None
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if node.value is not None and any(
            isinstance(t, ast.Name) and t.id == name for t in targets
        ):
            return {
                prefix + n.value
                for n in ast.walk(node.value)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)
            }
    return None


def decision_forming_paths(sources: ListSources) -> set[str] | None:
    """Paths named in either list at the base or HEAD, or None if no list is readable."""
    found: set[str] | None = None
    for name, _, prefix in LISTS:
        for source in sources.get(name, (None, None)):
            listed = _listed(source, name, prefix)
            if listed is not None:
                found = (found or set()) | listed
    return found


def _function_names(source: str | None) -> set[str]:
    if source is None:
        return set()
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return set()
    return {
        n.name
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
    }


def _lost_code(base: str | None, head: str | None) -> bool:
    """True when HEAD lost a function or at least MIN_REMOVED_LINES lines of base."""
    if base is None:
        return False
    if _function_names(base) - _function_names(head):
        return True
    matcher = difflib.SequenceMatcher(
        None, base.splitlines(), (head or "").splitlines(), autojunk=False
    )
    removed = sum(
        i2 - i1 for tag, i1, i2, _, _ in matcher.get_opcodes() if tag in ("delete", "replace")
    )
    return removed >= MIN_REMOVED_LINES


def _is_candidate(path: str) -> bool:
    if not path.startswith(_SCANNED_PREFIXES) or not path.endswith(".py"):
        return False
    parts = path.split("/")
    name = parts[-1]
    return not (
        "tests" in parts[:-1]
        or "test" in parts[:-1]
        or name.startswith("test_")
        or name.endswith("_test.py")
    )


def module_lists_report(
    added: Sequence[str],
    changed: Sequence[tuple[str, str | None, str | None]],
    sources: ListSources,
    *,
    absent_lists: frozenset[str] = frozenset(),
) -> list[str]:
    """Report lines for the ``module lists:`` section; never raises.

    *added* are paths the diff adds, *changed* are ``(path, base source, HEAD
    source)`` for the other changed files, and *sources* gives each list's
    file source at the base and at HEAD. *absent_lists* names the lists whose
    file the repository does not have at the base or at HEAD: those report
    ``not applicable``, since nothing could be read from them.
    """
    try:
        return _report(added, changed, sources, absent_lists)
    except Exception:
        logger.warning("module list check failed", exc_info=True)
        return ["module lists: unavailable"]


def _report(
    added: Sequence[str],
    changed: Sequence[tuple[str, str | None, str | None]],
    sources: ListSources,
    absent_lists: frozenset[str],
) -> list[str]:
    new_paths = [p for p in added if _is_candidate(p)]
    lines: list[str] = []
    for name, path, prefix in LISTS:
        base_src, head_src = sources.get(name, (None, None))
        head = _listed(head_src, name, prefix)
        if head is None:
            lines.append(
                not_applicable(name, path) if name in absent_lists else unavailable(name)
            )
            continue
        listed = head | (_listed(base_src, name, prefix) or set())
        split_from = sorted(
            path for path, base, now in changed if path in listed and _lost_code(base, now)
        )
        if not split_from:
            continue
        lines.extend(
            f"{new}{MISSING_MARKER}{name} "
            f"(listed modules that lost code: {_lost_code_text(split_from)})"
            for new in new_paths
            if new not in head
        )
    return lines or [COMPLETE]
