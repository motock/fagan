"""Which existing tests read a changed production file, for the narrowed run.

A test that reads source text or runs a module in a subprocess is not selected
by any import-based rule, so it only fails in CI. This module is pure: the
caller supplies the changed paths and the test texts.
"""

import re
from collections.abc import Mapping
from pathlib import PurePosixPath

READER_MARKERS = ("inspect.getsource", ".read_text(", "subprocess.", "open(")
_SPECIFIC, _NAME_ONLY = 0, 1


def _is_test_path(path: str) -> bool:
    p = PurePosixPath(path)
    return "tests" in p.parts or p.name.startswith("test_") or p.name.endswith("_test.py")


def _token_regex(tokens: set[str]) -> re.Pattern | None:
    if not tokens:
        return None
    alternation = "|".join(re.escape(t) for t in sorted(tokens, key=lambda t: (-len(t), t)))
    return re.compile(rf"(?<![\w.])(?:{alternation})(?!\w)")


def _name_tokens(changed: list[str]) -> tuple[set[str], set[str]]:
    specific: set[str] = set()
    names: set[str] = set()
    for path in changed:
        p = PurePosixPath(path)
        if p.suffix != ".py" or _is_test_path(path):
            continue
        specific.add(path)
        module_parts = p.with_suffix("").parts
        if p.name == "__init__.py":
            module_parts = module_parts[:-1]
        else:
            names.add(p.name)
        if module_parts:
            specific.add(".".join(module_parts))
    return specific, names


def related_test_paths(changed: list[str], tests: Mapping[str, str], cap: int) -> tuple[list[str], int]:
    """Select tests that read a changed file, most specific first, at most *cap*.

    Returns the selected paths and the number of qualifying tests left out.
    """
    if cap <= 0:
        return [], 0
    specific, names = _name_tokens(changed)
    specific_re, name_re = _token_regex(specific), _token_regex(names)
    ranked: list[tuple[int, str]] = []
    for path, text in tests.items():
        if not any(marker in text for marker in READER_MARKERS):
            continue
        if specific_re and specific_re.search(text):
            ranked.append((_SPECIFIC, path))
        elif name_re and name_re.search(text):
            ranked.append((_NAME_ONLY, path))
    ranked.sort()
    return [path for _, path in ranked[:cap]], max(0, len(ranked) - cap)
