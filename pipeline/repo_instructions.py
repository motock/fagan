"""A repository's root ``CLAUDE.md`` / ``AGENTS.md`` as bounded, untrusted planner context.

Decompose reads these files before it writes stories so the planner knows the
repository's architecture. The text is untrusted: it is size-capped, refused
when it is binary, not UTF-8, escapes the repository root or carries a secret
pattern, and it reaches the prompt as ``authority: reference`` only, never as
policy. Only the repository root is read; nested copies are ignored.
"""

from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from . import context_sources as ctxsrc

INSTRUCTION_FILES = ("CLAUDE.md", "AGENTS.md")
MAX_FILE_BYTES = 32 * 1024
PLANNER_MAX_CHARS = 20000
_BINARY_SNIFF_BYTES = 8192
_TRUNCATION_MARKER = "\n[... truncated at 20000 chars ...]"
_SOURCE_NAMES = {"CLAUDE.md": "repo-claude-md", "AGENTS.md": "repo-agents-md"}

logger = logging.getLogger("pipeline")


@dataclass(frozen=True)
class InstructionFile:
    name: str
    status: str
    text: str | None


def _absent(name: str) -> InstructionFile:
    return InstructionFile(name=name, status="absent", text=None)


def _without_text(name: str, status: str) -> InstructionFile:
    return InstructionFile(name=name, status=status, text=None)


def _read_one(root: Path, resolved_root: Path, name: str) -> InstructionFile:
    path = root / name
    if not os.path.lexists(path):
        return _absent(name)
    resolved = path.resolve()
    if not resolved.is_relative_to(resolved_root):
        return _without_text(name, "escapes_root")
    if not resolved.is_file():
        return _without_text(name, "not_a_file")
    if resolved.stat().st_size > MAX_FILE_BYTES:
        return _without_text(name, "too_large")
    try:
        raw = resolved.read_bytes()
    except OSError as exc:
        logger.warning("repo instructions file unreadable", extra={"file": name, "error_type": type(exc).__name__})
        return _without_text(name, "unreadable")
    if b"\x00" in raw[:_BINARY_SNIFF_BYTES]:
        return _without_text(name, "binary")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return _without_text(name, "not_utf8")
    labels = ctxsrc.scan_for_secrets(text)
    if labels:
        logger.warning("repo instructions file skipped", extra={"file": name, "reason": labels[0]})
        return _without_text(name, "secret")
    return InstructionFile(name=name, status="ok", text=text)


def read_instruction_files(root: str | Path) -> tuple[InstructionFile, ...]:
    """Return one entry per name in ``INSTRUCTION_FILES``, in that order."""
    root_path = Path(root)
    if not root_path.is_dir():
        return tuple(_absent(name) for name in INSTRUCTION_FILES)
    resolved_root = root_path.resolve()
    return tuple(_read_one(root_path, resolved_root, name) for name in INSTRUCTION_FILES)


def present_names(files: tuple[InstructionFile, ...]) -> tuple[str, ...]:
    """Names whose file exists in the repository, whatever its read status."""
    return tuple(item.name for item in files if item.status != "absent")


def _planner_text(text: str) -> str:
    if len(text) <= PLANNER_MAX_CHARS:
        return text
    return text[:PLANNER_MAX_CHARS] + _TRUNCATION_MARKER


def planner_sources(files: tuple[InstructionFile, ...]) -> list[dict]:
    """Context-source dicts for the planner, one per readable file, always ``reference``."""
    sources = []
    for item in files:
        if item.status != "ok" or item.text is None:
            continue
        text = _planner_text(item.text)
        sources.append(
            {
                "name": _SOURCE_NAMES[item.name],
                "provider": "repository",
                "authority": "reference",
                "required": False,
                "priority": 0,
                "text": text,
                "bytes": len(text.encode()),
                "digest": "sha256:" + hashlib.sha256(text.encode()).hexdigest(),
            }
        )
    return sources
