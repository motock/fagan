"""Persona text per namespace, with the shipped file as the baseline.

Each shipped persona is a markdown file under AGENTS_DIR. The text between its
frontmatter and the ``<!-- pipeline-contract -->`` marker is editable guidance.
Everything after the marker is the contract the pipeline parses (the reviewer
verdict and Blocking lines, the overlord ruling fields, the story-run section).

With ``PIPELINE_PERSONA_PLUGIN`` unset every namespace gets the shipped text.
With a provider selected, it may supply the guidance for a namespace; the
shipped contract is always appended from the file, so a tenant cannot change
what the pipeline parses. Any failure to consult the provider, or an invalid
answer, yields the shipped text and one WARNING. A persona read never raises
past this module for a provider failure.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, cast

from app.plugin_loader import (
    load_plugin,
    plugin_spec,
    require_allowlist,
    require_methods,
)
from pipeline.actor import current_namespace

logger = logging.getLogger("pipeline")

MARKER = "<!-- pipeline-contract -->"
MAX_GUIDANCE_CHARS = 40000
PERSONA_PLUGIN_ENV = "PIPELINE_PERSONA_PLUGIN"

_SEAM = "persona"
_SCOPES = ("org", "team")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(?P<meta>.*?)\n---\s*\n", re.DOTALL)
_DESCRIPTION_RE = re.compile(r"^description:[ \t]*(.*)$", re.MULTILINE)
_MODEL_RE = re.compile(r"^model:\s*\"?([\w.-]+)\"?\s*$", re.MULTILINE)


class PersonaProvider(Protocol):
    def persona_guidance(self, namespace: str, name: str) -> dict | None: ...


def _agents_dir() -> Path:
    # Read at call time from pipeline.persona, where tests and the server patch
    # AGENTS_DIR. Imported here because pipeline.persona imports this module.
    from . import persona

    return persona.AGENTS_DIR


def shipped_persona(name: str) -> dict[str, Any]:
    """Return the shipped persona *name* as its guidance and contract parts.

    Raises FileNotFoundError when the persona has no shipped file.
    """
    key = name.lower()
    path = _agents_dir() / f"{key}.md"
    if not path.exists():
        raise FileNotFoundError(f"No persona named {name} at {path}")
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    match = _FRONTMATTER_RE.match(text)
    meta = match.group("meta") if match else ""
    body = text[match.end() :] if match else text
    guidance, _, contract = body.partition(MARKER)
    return {
        "name": key,
        "description": _frontmatter_description(meta),
        "model": _frontmatter_model(meta),
        "guidance": guidance.strip(),
        "contract": contract.strip(),
        "sha": hashlib.sha256(raw).hexdigest(),
    }


def shipped_personas() -> list[dict[str, Any]]:
    """Return every shipped persona, sorted by name."""
    return [
        shipped_persona(path.stem)
        for path in sorted(_agents_dir().glob("*.md"))
        if path.is_file()
    ]


def resolve_persona(name: str, namespace: str | None = None) -> dict[str, Any]:
    """Return the persona *name* text for *namespace* (default: the bound one).

    The result carries ``body`` (what the agent is given), ``source``
    (``shipped``, ``tenant`` or ``shipped_fallback``), ``scope`` and ``version``
    (set only for ``tenant``), ``sha`` (the digest of ``body``) and ``base_sha``
    (the digest of the shipped file).
    """
    shipped = shipped_persona(name)
    if plugin_spec(_SEAM) is None:
        return _shipped_result(shipped, "shipped")
    if namespace is None:
        namespace = current_namespace()
    try:
        answer = _ask_provider(namespace, shipped["name"])
    except Exception as exc:  # noqa: BLE001 - a persona read never raises for the provider
        _log_failure(shipped["name"], error_type=type(exc).__name__)
        return _shipped_result(shipped, "shipped_fallback")
    if answer is None:
        return _shipped_result(shipped, "shipped")
    reason = _invalid_answer_reason(answer)
    if reason is not None:
        _log_failure(shipped["name"], reason=reason)
        return _shipped_result(shipped, "shipped_fallback")
    body = _join(answer["guidance"].strip(), shipped["contract"])
    return {
        "body": body,
        "source": "tenant",
        "scope": answer["scope"],
        "version": answer["version"],
        "sha": _sha(body),
        "base_sha": shipped["sha"],
    }


def provenance(name: str) -> dict[str, Any]:
    """Return where persona *name*'s text comes from, for the bound namespace.

    Shaped for the story record: ``name``, ``source``, ``scope``, ``version``
    and ``sha``. The body and the shipped digest are left out. Recording is
    observation only, so a persona file that is missing or unreadable records
    ``source`` ``unavailable`` with no digest instead of failing the review.
    """
    try:
        resolved = resolve_persona(name)
    except (OSError, ValueError) as exc:
        logger.warning(
            "persona file unavailable; recording no provenance",
            extra={"persona": name.lower(), "error_type": type(exc).__name__},
        )
        return {
            "name": name.lower(),
            "source": "unavailable",
            "scope": None,
            "version": None,
            "sha": None,
        }
    return provenance_of(name, resolved)


def provenance_of(name: str, resolved: dict[str, Any]) -> dict[str, Any]:
    """Return the story-record shape of an already resolved persona *resolved*."""
    return {
        "name": name.lower(),
        "source": resolved["source"],
        "scope": resolved["scope"],
        "version": resolved["version"],
        "sha": resolved["sha"],
    }


def _ask_provider(namespace: str, name: str) -> Any:
    require_allowlist(_SEAM)
    # plugin_spec() is not None in the caller, so load_plugin returns a factory.
    provider = cast(Callable, load_plugin(_SEAM))()
    require_methods(provider, ("persona_guidance",), "persona provider")
    return provider.persona_guidance(namespace, name)


def _invalid_answer_reason(answer: object) -> str | None:
    if not isinstance(answer, dict):
        return "not_a_mapping"
    guidance = answer.get("guidance")
    if not isinstance(guidance, str) or not guidance.strip():
        return "invalid_guidance"
    if len(guidance) > MAX_GUIDANCE_CHARS:
        return "guidance_too_long"
    if MARKER in guidance:
        return "guidance_has_marker"
    version = answer.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        return "invalid_version"
    if answer.get("scope") not in _SCOPES:
        return "invalid_scope"
    return None


def _shipped_result(shipped: dict[str, Any], source: str) -> dict[str, Any]:
    body = _join(shipped["guidance"], shipped["contract"])
    return {
        "body": body,
        "source": source,
        "scope": None,
        "version": None,
        "sha": _sha(body),
        "base_sha": shipped["sha"],
    }


def _join(guidance: str, contract: str) -> str:
    return f"{guidance}\n\n{contract}" if contract else guidance


def _sha(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _log_failure(persona: str, **detail: str) -> None:
    logger.warning(
        "persona provider failed; using shipped persona",
        extra={"persona": persona, **detail},
    )


def _frontmatter_description(meta: str) -> str | None:
    match = _DESCRIPTION_RE.search(meta)
    if match is None:
        return None
    value = match.group(1).strip()
    if not value.startswith('"'):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return value.strip('"')


def _frontmatter_model(meta: str) -> str | None:
    match = _MODEL_RE.search(meta)
    return match.group(1) if match else None
