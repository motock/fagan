"""Capture a correction signal (ADR 0018, decisions 2 and 7).

:func:`capture_signal` is the one path that turns a correction into a stored
signal. It prepares the excerpt, applies the team's feature gate, and never
raises into the correction path that called it: a failure is logged by its
exception type and the answer is ``None``.

:func:`record_correction_signal` is the in-process entry the enterprise uses for
verified PR comments. It is scheduler-only and is not an MCP tool, HTTP route
or CLI command.

Nothing here logs or returns correction text: logs carry identifiers, counts,
exception types and reason tokens only.
"""

from __future__ import annotations

import logging
import re
import unicodedata
import uuid
from datetime import UTC, datetime
from typing import Any

from app.identity import LOCAL_OPERATOR
from pipeline.actor import (
    bind_namespace,
    current_namespace,
    current_principal,
    transport_bound,
)
from pipeline.authorization import DEFAULT_TEAM
from pipeline.ci_failing_tests import extract_failing_tests
from pipeline.context_sources import scan_for_secrets
from pipeline.parsers import _extract_blocking_finding_files
from pipeline.repo_identity import repo_identity_from_url
from pipeline.rule_learning_records import (
    EXCERPT_MAX,
    MAX_PATH_CHARS,
    MAX_SIGNAL_FILES,
    signal_records,
)
from pipeline.settings_store import effective_setting
from pipeline.store_records import (
    InvalidRecordKeyError,
    validate_namespace,
    validate_plan_name,
    validate_story_key,
)
from pipeline.story_evidence import redact

logger = logging.getLogger(__name__)

SETTING_KEY = "rule_proposals_enabled"
ORIGINATOR_MAX = 200
PR_COMMENT_SOURCE = "pr_comment"

_ANSI_SEQUENCE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_KEY_BLOCK_HEADER = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|^PuTTY-User-Key-File-\d+:",
    re.MULTILINE,
)
_BLANK_LINE_RUN = re.compile(r"\n{4,}")
_BLOCKING_LINE = re.compile(r"^\s*-?\s*Blocking:", re.IGNORECASE)
_MAX_FAILING_TESTS = 20


def _strip_control_characters(text: str) -> str:
    # Format characters (Cf) such as a zero width space would split a token past redact.
    return "".join(
        char
        for char in text
        if char in "\n\t" or unicodedata.category(char) not in ("Cc", "Cf")
    )


def prepare_excerpt(text: object) -> str:
    """Return the storable form of a correction's text, or ``""`` when it cannot be kept.

    A private key block is dropped outright, because redaction would only
    replace it with a placeholder. Any other secret that survives redaction
    also drops the text. Never raises.
    """
    if not isinstance(text, str):
        return ""
    cleaned = _strip_control_characters(_ANSI_SEQUENCE.sub("", text))
    if _KEY_BLOCK_HEADER.search(cleaned):
        return ""
    redacted = redact(cleaned)
    if scan_for_secrets(redacted):
        return ""
    return _BLANK_LINE_RUN.sub("\n\n\n", redacted)[:EXCERPT_MAX]


def _kept_files(files: Any) -> list[str]:
    kept: list[str] = []
    for path in files:
        if (
            not isinstance(path, str)
            or not 1 <= len(path) <= MAX_PATH_CHARS
            or "\x00" in path
        ):
            continue
        kept.append(path)
        if len(kept) == MAX_SIGNAL_FILES:
            break
    return kept


def _server_store() -> Any:
    # Imported here: pipeline.server imports this package's callers at load time.
    from pipeline import server

    return server._store


def _capture(
    plan_name: str,
    story_key: str,
    *,
    store: Any,
    source: str,
    originator: str,
    files: Any,
    text: str,
    ruling_ref: str | None,
    manifest: dict | None,
) -> str | None:
    namespace = current_namespace()
    if manifest is None:
        manifest = store.records().get_manifest(namespace, plan_name)
    if manifest is None:
        return None
    team = manifest.get("team") or DEFAULT_TEAM
    repo = repo_identity_from_url(manifest.get("repo_url")) or ""
    # Data minimisation: a team with the feature off keeps no correction text.
    if (
        effective_setting(SETTING_KEY, namespace=namespace, team=team, repo="")["value"]
        is not True
    ):
        return None
    capability = signal_records(store)
    if capability is None:
        return None
    signal_id = uuid.uuid4().hex
    capability.append_correction_signal(
        namespace,
        {
            "signal_id": signal_id,
            "ts": datetime.now(UTC).isoformat(),
            "team": team,
            "repo": repo,
            "plan": plan_name,
            "story_key": story_key,
            "source": source,
            "originator": originator,
            "files": _kept_files(files),
            "excerpt": prepare_excerpt(text),
            "ruling_ref": ruling_ref,
            "assignment": None,
            "lesson_id": None,
        },
    )
    return signal_id


def capture_signal(
    plan_name: str,
    story_key: str,
    *,
    source: str,
    originator: str,
    files: Any = (),
    text: str = "",
    ruling_ref: str | None = None,
    manifest: dict | None = None,
    store: Any = None,
) -> str | None:
    """Store one correction signal and return its id, or ``None`` when nothing was written.

    The manifest is read from the bound namespace unless ``manifest`` is given.
    The store is the server's unless ``store`` is given. Writes only when the
    team's ``rule_proposals_enabled`` setting is ``True`` and the store offers the
    correction-signal capability. Never raises.
    """
    try:
        return _capture(
            plan_name,
            story_key,
            store=_server_store() if store is None else store,
            source=source,
            originator=originator,
            files=files,
            text=text,
            ruling_ref=ruling_ref,
            manifest=manifest,
        )
    except Exception as exc:  # noqa: BLE001 - a correction path never raises; logged by type only
        logger.warning(
            "correction signal not recorded",
            extra={
                "plan": plan_name,
                "story_key": story_key,
                "source": source,
                "error_type": type(exc).__name__,
            },
        )
        return None


def _arguments_valid(
    namespace: object, plan_name: object, story_key: object, originator: object
) -> bool:
    if not (
        isinstance(namespace, str)
        and isinstance(plan_name, str)
        and isinstance(story_key, str)
    ):
        return False
    try:
        validate_namespace(namespace)
        validate_plan_name(plan_name)
        validate_story_key(story_key)
    except InvalidRecordKeyError:
        return False
    return isinstance(originator, str) and 1 <= len(originator) <= ORIGINATOR_MAX


def _has_story(manifest: dict | None, story_key: str) -> bool:
    if not isinstance(manifest, dict):
        return False
    stories = manifest.get("stories")
    return isinstance(stories, dict) and story_key in stories


def record_correction_signal(
    namespace: str,
    *,
    plan_name: str,
    story_key: str,
    originator: str,
    files: Any = (),
    text: str = "",
    store: Any = None,
) -> dict:
    """Record a verified PR comment as a correction signal. Scheduler-only.

    Answers ``{"ok": True, "signal_id": ...}`` or a refusal with a ``reason``:
    ``not_scheduler``, ``bad_argument``, ``no_such_story`` or ``not_recorded``.
    The source is always ``pr_comment``.
    """
    if transport_bound() or current_principal() is not LOCAL_OPERATOR:
        return {"ok": False, "reason": "not_scheduler"}
    if not _arguments_valid(namespace, plan_name, story_key, originator):
        return {"ok": False, "reason": "bad_argument"}

    store = _server_store() if store is None else store
    with bind_namespace(namespace):
        manifest = store.records().get_manifest(namespace, plan_name)
        if not _has_story(manifest, story_key):
            return {"ok": False, "reason": "no_such_story"}
        signal_id = capture_signal(
            plan_name,
            story_key,
            source=PR_COMMENT_SOURCE,
            originator=originator,
            files=files,
            text=text,
            manifest=manifest,
            store=store,
        )
    if signal_id is None:
        return {"ok": False, "reason": "not_recorded"}
    return {"ok": True, "signal_id": signal_id}


def capture_review_send_back(
    plan_name: str,
    story_key: str,
    *,
    reviewer_output: str,
    gate: str,
    manifest: dict | None,
) -> None:
    """Capture a reviewer send-back's blocking findings as one correction signal.

    A scope-gate bounce is the pipeline's own rule, not a reviewer correction,
    so it is not captured. Only ``Blocking:`` lines are kept: approvals and
    suggestions are not corrections. Never raises.
    """
    if gate == "scope_gate":
        return
    blocking = [line for line in reviewer_output.splitlines() if _BLOCKING_LINE.match(line)]
    if not blocking:
        return
    capture_signal(
        plan_name,
        story_key,
        source="review",
        originator="reviewer",
        files=_extract_blocking_finding_files(reviewer_output),
        text="\n".join(blocking),
        manifest=manifest,
    )


def capture_ci_rework(
    plan_name: str,
    story_key: str,
    *,
    gate_error: str,
    manifest: dict | None,
) -> None:
    """Capture a merge-gate CI failure that routed a story to rework. Never raises."""
    failing = [nodeid for nodeid, _summary in extract_failing_tests(gate_error)]
    failing_line = "failing tests: " + ", ".join(failing[:_MAX_FAILING_TESTS])
    capture_signal(
        plan_name,
        story_key,
        source="ci",
        originator="ci",
        text=failing_line + "\n" + gate_error,
        manifest=manifest,
    )


def _disagrees(record: dict[str, Any]) -> bool:
    """True when the human action in ``record`` overturns the ruling it links to.

    Judged by the same rule the overlord precedent pairs rulings with. A record
    with no usable ruling action or park class is not judged, so it is not a
    signal.
    """
    # Imported here: the precedent module reads the decisions through the
    # triage outcome writer, which is the caller of this module.
    from pipeline.overlord_precedent import _agrees

    ruling_action = record.get("ruling_action")
    park_class = record.get("park_class")
    if not (isinstance(ruling_action, str) and isinstance(park_class, str)):
        return False
    return not _agrees(park_class, ruling_action, record)


def _capture_resolution(plan_name: str, record: dict[str, Any]) -> None:
    story_key = record["story_key"]
    originator = record["decided_by"]
    files = record.get("files_added", [])
    ruling_ref = record.get("ruling_ref")
    rationale = record.get("rationale")
    if isinstance(rationale, str) and rationale:
        capture_signal(
            plan_name,
            story_key,
            source="human_guidance",
            originator=originator,
            files=files,
            text=rationale,
            ruling_ref=ruling_ref,
        )
    if ruling_ref is not None and _disagrees(record):
        text = f"overlord ruled {record['ruling_action']}; person chose {record['human_action']}"
        if isinstance(rationale, str) and rationale:
            text += "\n" + rationale
        capture_signal(
            plan_name,
            story_key,
            source="overturned_ruling",
            originator=originator,
            files=files,
            text=text,
            ruling_ref=ruling_ref,
        )


def capture_resolution(plan_name: str, record: dict[str, Any]) -> None:
    """Capture a human resolution as up to two correction signals. Never raises.

    An inferred backfill is not a person's answer, so it is never captured. A
    non-empty rationale is one ``human_guidance`` signal; a human action that
    disagrees with the ruling the record links to is one ``overturned_ruling``
    signal. A record can give both. The team's ``rule_proposals_enabled``
    setting decides whether anything is written.
    """
    if record.get("inferred"):
        return
    try:
        _capture_resolution(plan_name, record)
    except Exception as exc:  # noqa: BLE001 - a resolution path never raises; logged by type only
        logger.warning(
            "correction signal not recorded for resolution",
            extra={
                "plan": plan_name,
                "story_key": record.get("story_key"),
                "error_type": type(exc).__name__,
            },
        )
