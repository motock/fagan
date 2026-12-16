"""Companion-file advisory: a story omits a file its repository always changes with it.

A repository declares ``companion_files`` rules in ``.fagan.json``. A rule
says that when a story's declared ``files`` match ``when_files`` or its brief
contains one of the ``when_brief`` literals, the paths in ``needs`` belong in
``files`` too. The scope gate bounces a branch that changes an undeclared
file, so ingest and plan review warn about the gap. The warning is advisory:
it never edits ``files`` and never blocks.
"""

from __future__ import annotations

import logging
from pathlib import Path

from pipeline.repo_config import load_repo_config
from pipeline.scope_gate import _matches_test_glob

logger = logging.getLogger(__name__)

_SHOWN_PATHS = 10
_TEXT_PREFIX = "declare these files too, or the scope gate will send the story back: "


def missing_companions(story: dict, rules: list[dict]) -> list[dict]:
    """Return ``[{"needs", "why"}]`` for each applying rule with undeclared paths.

    A story with no ``files`` or an empty one is ungated by the scope gate, so
    it returns ``[]``. A path is reported once even when several rules need it.
    """
    files = story.get("files")
    if not isinstance(files, list) or not files:
        return []
    declared_files = [f for f in files if isinstance(f, str)]
    declared = set(declared_files)
    brief = story.get("agent_instructions")
    reported: set[str] = set()
    gaps = []
    for rule in rules:
        if not _rule_applies(rule, declared_files, brief):
            continue
        needs = [
            path
            for path in dict.fromkeys(rule.get("needs") or [])
            if path not in declared and path not in reported
        ]
        if not needs:
            continue
        reported.update(needs)
        gaps.append({"needs": needs, "why": rule.get("why") or ""})
    return gaps


def _rule_applies(rule: dict, files: list[str], brief) -> bool:
    globs = rule.get("when_files")
    phrases = rule.get("when_brief")
    if not globs and not phrases:
        return False
    if globs and not any(_matches_test_glob(f, tuple(globs)) for f in files):
        return False
    if phrases:
        if not isinstance(brief, str):
            return False
        if not any(phrase in brief for phrase in phrases):
            return False
    return True


def companion_gaps(story: dict, repo_root) -> list[dict]:
    """Return the story's companion gaps from its repository's ``.fagan.json``.

    Never raises. A missing config, or an unusable one, gives ``[]``; an
    unusable config logs one WARNING with the error type only, because the
    error text can echo the repository's rule content.
    """
    if not repo_root:
        return []
    try:
        config = load_repo_config(Path(repo_root))
    except Exception as error:  # noqa: BLE001 - an advisory must never break ingest or review
        logger.warning("companion_files not applied: %s", type(error).__name__)
        return []
    rules = (config or {}).get("companion_files") or []
    return missing_companions(story, rules)


def companion_text(gaps: list[dict]) -> str:
    """Render gaps as one sentence naming up to ten paths, then a count."""
    items = [
        (path, gap.get("why") or "") for gap in gaps for path in gap.get("needs", [])
    ]
    shown = [f"{path} ({why})" if why else path for path, why in items[:_SHOWN_PATHS]]
    text = _TEXT_PREFIX + "; ".join(shown)
    if len(items) > _SHOWN_PATHS:
        text += f"; and {len(items) - _SHOWN_PATHS} more"
    return text
