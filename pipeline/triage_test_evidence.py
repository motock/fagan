"""Evidence for an ``own_test_failure`` park: the failing tests, their errors, the diff they trip on.

Everything is read from the story's worktree at its current HEAD. Node ids come
from test output, so each passes the same safety check as the scoped test run
before any path is read.
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import PurePosixPath

from .merge_diff_evidence import is_test_file
from .story_evidence import redact
from .test_scope_run import _is_safe_node_id

#: Failing test ids shown with their source and error.
MAX_TEST_IDS = 5
#: Source lines shown per failing test before ``[truncated]``.
MAX_SOURCE_LINES = 60
#: Output lines shown per failing test.
MAX_ERROR_LINES = 30
#: Characters of redacted diff shown before ``[truncated]``.
DIFF_MAX_CHARS = 6000
#: Longest diagnosis kept for an ``own_test_failure`` rebrief.
OWN_TEST_DIAGNOSIS_MAX_CHARS = 2000
OWN_TEST_CLASS = "own_test_failure"
TRUNCATED = "[truncated]"
_GIT_TIMEOUT_SECONDS = 30
_SECTION_HEADER = re.compile(r"^_{3,} .+ _{3,}$")
_SECTION_END = re.compile(r"^={3,}")


#: Appended to the triage prompt for an ``own_test_failure`` park.
OWN_TEST_FAILURE_GUIDANCE = (
    "\nOWN TEST FAILURE RULES (override the DIAGNOSIS length hint above):\n"
    "- ACTION rebrief when the evidence shows the cause. The DIAGNOSIS must name the failing test id, "
    "state the cause in one or two sentences, and state the required change, including whether an "
    "existing test must change and why that change is legitimate. Keep it under "
    f"{OWN_TEST_DIAGNOSIS_MAX_CHARS} characters.\n"
    "- ACTION escalate_model when the cause is clear but PRIOR REBRIEF FOR THE SAME FAILING TESTS is yes.\n"
    "- ACTION park_for_human when the evidence does not show the cause.\n"
    "- Never instruct the agent to skip, delete or loosen a test.\n"
)


def diagnosis_cap(park_class: str, default: int = 600) -> int:
    """The diagnosis length cap for *park_class*."""
    return OWN_TEST_DIAGNOSIS_MAX_CHARS if park_class == OWN_TEST_CLASS else default


def diagnosis_names_test(text: str, ids: list[str]) -> bool:
    """True when *text* contains a failing node id or its test function name."""
    for node_id in ids:
        function = node_id.split("::")[-1].split("[")[0]
        if node_id in text or (function and function in text):
            return True
    return False


def _git(worktree: str, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=worktree, capture_output=True, text=True, check=False, timeout=_GIT_TIMEOUT_SECONDS
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _safe_ids(ids: list[str]) -> list[str]:
    safe = [i for i in dict.fromkeys(ids) if isinstance(i, str) and _is_safe_node_id(i)]
    return safe[:MAX_TEST_IDS]


def _function_source(source: str, names: list[str]) -> str | None:
    """Source of the function reached through *names* (``[Class, ...,] func``), or None."""
    try:
        scope: ast.AST = ast.parse(source)
    except SyntaxError:
        return None
    node = None
    for name in names:
        node = next(
            (
                n
                for n in getattr(scope, "body", [])
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name
            ),
            None,
        )
        if node is None:
            return None
        scope = node
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return None
    first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
    lines = source.splitlines()[first - 1 : node.end_lineno]
    if len(lines) > MAX_SOURCE_LINES:
        return "\n".join([*lines[:MAX_SOURCE_LINES], TRUNCATED])
    return "\n".join(lines)


def _test_source(worktree: str, node_id: str) -> str:
    path, _, rest = node_id.partition("::")
    names = [part.split("[")[0] for part in rest.split("::")] if rest else []
    text = _git(worktree, "show", f"HEAD:{path}")
    found = _function_source(text, names) if text is not None and names else None
    return found if found is not None else f"{node_id}: source not found"


def _error_excerpt(node_id: str, output: str) -> str:
    """The pytest failure section for *node_id*, else its summary line; at most 30 lines."""
    function = node_id.split("::")[-1].split("[")[0]
    lines = output.splitlines()
    for start, line in enumerate(lines):
        if _SECTION_HEADER.match(line) and function in line:
            block: list[str] = []
            for follow in lines[start:]:
                if block and (_SECTION_HEADER.match(follow) or _SECTION_END.match(follow)):
                    break
                block.append(follow)
            return "\n".join(block[:MAX_ERROR_LINES])
    summary = [line for line in lines if node_id in line]
    return "\n".join(summary[:MAX_ERROR_LINES]) or "(no error excerpt in the test output)"


def _production_diff(worktree: str, base: str, test_paths: list[str]) -> str:
    names = _git(worktree, "diff", "--name-only", "--no-renames", f"{base}...HEAD")
    stat = _git(worktree, "diff", "--no-ext-diff", "--no-color", "--stat", f"{base}...HEAD")
    if names is None or stat is None:
        return "branch diff: unavailable"
    production = [p for p in names.splitlines() if p and not is_test_file(p)]
    corpus = "\n".join(t for t in (_git(worktree, "show", f"HEAD:{p}") for p in test_paths) if t)
    named = [p for p in production if _named_in(p, corpus)]
    if not named:
        return "branch diff stat (no production file is named by the failing tests):\n" + (stat or "(none)")
    diff = redact(_git(worktree, "diff", "--no-ext-diff", "--no-color", "--no-renames", f"{base}...HEAD", "--", *named) or "")
    body = diff[:DIFF_MAX_CHARS] + ("\n" + TRUNCATED if len(diff) > DIFF_MAX_CHARS else "")
    return f"production diff for files the failing tests name (redacted):\n{body}"


def _named_in(path: str, corpus: str) -> bool:
    pure = PurePosixPath(path)
    dotted = ".".join(pure.with_suffix("").parts)
    return pure.name in corpus or dotted in corpus or (pure.stem != "__init__" and f"import {pure.stem}" in corpus)


def test_failure_evidence(story: dict, failing_ids: list[str], test_output: str, *, base: str) -> str:
    """The evidence block for an ``own_test_failure``; ``""`` when the story has no worktree."""
    worktree = story.get("worktree")
    if not isinstance(worktree, str) or not worktree:
        return ""
    ids = _safe_ids(failing_ids)
    sections = ["FAILING TEST EVIDENCE:"]
    for node_id in ids:
        sections.append(f"--- {node_id}\nsource:\n{_test_source(worktree, node_id)}")
        sections.append("error excerpt:\n" + redact(_error_excerpt(node_id, test_output or "")))
    test_paths = list(dict.fromkeys(i.partition("::")[0] for i in ids))
    sections.append(_production_diff(worktree, base, test_paths))
    return "\n".join(sections)
