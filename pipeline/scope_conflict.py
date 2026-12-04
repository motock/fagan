"""Machine-readable marker an agent emits when the brief needs an out-of-scope path.

Pure parsing, no I/O. A marker is ``SCOPE-CONFLICT: <repo-relative path> :: <reason>``
and may sit anywhere in the final report: the Claude log translator writes the
whole summary on one line, so several markers can share a line after prose. A
marker's reason runs to the end of the line or to the next marker, whichever
comes first.
"""

from __future__ import annotations

from dataclasses import dataclass

SCOPE_CONFLICT_PREFIX = "SCOPE-CONFLICT:"

_MAX_MARKERS = 5
_MAX_REASON_CHARS = 200
_SEPARATOR = "::"


@dataclass(frozen=True)
class ScopeConflict:
    path: str
    reason: str


def _is_valid_path(path: str) -> bool:
    if not path or path.startswith("/") or "\\" in path or "\x00" in path:
        return False
    if any(ch.isspace() for ch in path):
        return False
    return ".." not in path.split("/")


def _clean_reason(reason: str) -> str:
    cleaned = "".join(ch for ch in reason if ch.isprintable() or ch in " \t")
    return cleaned.strip()[:_MAX_REASON_CHARS]


def _marker_bodies(line: str) -> list[str]:
    """Return the text after each marker prefix on ``line``, up to the next marker.

    A prefix counts only at the start of the line or after whitespace, so a
    word that merely ends in the prefix is not a marker.
    """
    starts: list[int] = []
    idx = line.find(SCOPE_CONFLICT_PREFIX)
    while idx != -1:
        if idx == 0 or line[idx - 1].isspace():
            starts.append(idx)
        idx = line.find(SCOPE_CONFLICT_PREFIX, idx + 1)
    ends = starts[1:] + [len(line)]
    return [
        line[start + len(SCOPE_CONFLICT_PREFIX) : end]
        for start, end in zip(starts, ends)
    ]


def parse_scope_conflict(text: str | None) -> list[ScopeConflict]:
    """Return up to 5 valid, de-duplicated markers found in ``text``."""
    if not text:
        return []
    conflicts: list[ScopeConflict] = []
    seen: set[str] = set()
    for line in text.splitlines():
        for body in _marker_bodies(line):
            path, sep, reason = body.partition(_SEPARATOR)
            path = path.strip()
            if not sep or not _is_valid_path(path) or path in seen:
                continue
            seen.add(path)
            conflicts.append(ScopeConflict(path, _clean_reason(reason)))
            if len(conflicts) == _MAX_MARKERS:
                return conflicts
    return conflicts
