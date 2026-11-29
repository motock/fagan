"""Mechanical moved-code report for the overlord's diff evidence (ome-02).

Most high-risk stories move code: a function leaves one module for another or
one long function becomes phase functions. A diff shows that as unpaired
deletions and additions. This pure module pairs them by comparing the
function bodies before and after, so the overlord is told whether moved code
is unchanged. No file outside the input is read.
"""

from __future__ import annotations

import ast
import logging

logger = logging.getLogger(__name__)

#: The most report lines shown before ``... and <k> more``.
MAX_LINES = 40

HEADING = "moved code:"
NONE = "moved code: (none)"
UNAVAILABLE = "moved code: unavailable"

_FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


def _functions(tree: ast.Module) -> dict[str, _FunctionNode]:
    """Functions and methods by qualified name; nested functions are ignored."""
    found: dict[str, _FunctionNode] = {}

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                found[prefix + node.name] = node
            elif isinstance(node, ast.ClassDef):
                visit(node.body, f"{prefix}{node.name}.")

    visit(tree.body, "")
    return found


def _body(node: _FunctionNode) -> list[str]:
    """``ast.dump`` of each top-level body statement, docstring dropped."""
    statements = node.body
    first = statements[0]
    if (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    ):
        statements = statements[1:]
    return [ast.dump(statement) for statement in statements]


def _differing(old: list[str], new: list[str]) -> int:
    paired = sum(a != b for a, b in zip(old, new, strict=False))
    return paired + abs(len(old) - len(new))


class _Entry:
    def __init__(self, path: str, qualname: str, node: _FunctionNode) -> None:
        self.path = path
        self.name = node.name
        self.qualname = qualname
        self.body = _body(node)


def _report(files: list[tuple[str, str | None, str | None]]) -> list[str]:
    lines: list[str] = []
    removed: list[_Entry] = []
    added: list[_Entry] = []
    kept: list[tuple[str, str, list[str], list[str]]] = []
    for path, before, after in files:
        try:
            old = _functions(ast.parse(before or ""))
            new = _functions(ast.parse(after or ""))
        except SyntaxError:
            lines.append(f"{path}: not analysed (syntax)")
            continue
        removed += [_Entry(path, q, n) for q, n in old.items() if q not in new]
        added += [_Entry(path, q, n) for q, n in new.items() if q not in old]
        kept += [
            (path, q, _body(old[q]), _body(new[q])) for q in old if q in new
        ]

    available = list(added)
    for gone in removed:
        candidates = [a for a in available if a.name == gone.name]
        if not candidates:
            lines.append(f"{gone.name}: removed from {gone.path}, no replacement found")
            continue
        match = next((a for a in candidates if a.body == gone.body), candidates[0])
        available.remove(match)
        route = f"moved {gone.path} -> {match.path}"
        if match.body == gone.body:
            lines.append(f"{gone.name}: {route}, body unchanged")
        else:
            differ = _differing(gone.body, match.body)
            total = max(len(gone.body), len(match.body))
            lines.append(
                f"{gone.name}: {route}, body CHANGED ({differ} of {total} statements differ)"
            )

    if available:
        for path, qualname, old_body, new_body in kept:
            if len(new_body) * 2 < len(old_body):
                lines.append(
                    f"{qualname}: split in {path} ({len(old_body)} -> {len(new_body)} "
                    f"statements), {len(available)} new functions added"
                )
    return lines


def moved_code_report(files: list[tuple[str, str | None, str | None]]) -> list[str]:
    """Report lines on moved and split functions across the changed files.

    *files* holds ``(path, before_source, after_source)``; a side is None when
    the file did not exist there. Never raises: any unexpected error yields
    ``["moved code: unavailable"]``.
    """
    try:
        lines = _report(files)
        if not lines:
            return [NONE]
        if len(lines) > MAX_LINES:
            lines = [*lines[:MAX_LINES], f"... and {len(lines) - MAX_LINES} more"]
        return [HEADING, *lines]
    except Exception as exc:  # noqa: BLE001 - evidence must never stop a ruling
        logger.warning("moved code report failed: %s", type(exc).__name__)
        return [UNAVAILABLE]
