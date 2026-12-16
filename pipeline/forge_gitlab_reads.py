"""Pure parsers for the GitLab read verbs (``test_report``, ``pr_notes``).

Kept apart from :mod:`pipeline.forge_gitlab` so the adapter stays small: these
functions take an already-decoded JSON payload and never touch the network or
a process. Every text field is untrusted and goes through
:func:`pipeline.forge.sanitize_untrusted`.

A malformed payload is refused as a whole, never partly read: a count that is
missing, negative or not an integer makes the test report ``None``, and a
note without an author id is dropped rather than attributed to nobody.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from .forge import (
    MAX_CASE_TEXT,
    MAX_FAILING_CASES,
    MAX_NOTE_BODY,
    MAX_NOTES,
    PrNote,
    TestCase,
    TestReport,
    sanitize_untrusted,
)

# Report field -> the GitLab ``test_report`` count it is read from.
_COUNT_FIELDS = (
    ("total", "total_count"),
    ("passed", "success_count"),
    ("failed", "failed_count"),
    ("skipped", "skipped_count"),
    ("errored", "error_count"),
)

# The GitLab case statuses that are listed in ``failing``.
_FAILING_STATUSES = frozenset({"failed", "error"})


def _count(value: Any) -> int | None:
    """``value`` when it is a non-negative integer, else None.

    ``bool`` is an ``int`` subclass in Python, so it is refused explicitly.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _text(value: Any, limit: int) -> str:
    """A sanitized, bounded copy of ``value``; "" when it is not a string."""
    return sanitize_untrusted(value, limit) if isinstance(value, str) else ""


def parse_test_report(payload: Any) -> TestReport | None:
    """A :class:`TestReport` from GitLab's ``test_report`` JSON, or None.

    None when the payload is not an object, any count is not a non-negative
    integer, or ``test_suites`` (or a suite's ``test_cases``) is not a list.
    Only failed and errored cases are kept, at most :data:`MAX_FAILING_CASES`.
    """
    if not isinstance(payload, dict):
        return None
    counts: dict[str, int] = {}
    for field, key in _COUNT_FIELDS:
        count = _count(payload.get(key))
        if count is None:
            return None
        counts[field] = count

    suites = payload.get("test_suites")
    if not isinstance(suites, list):
        return None
    failing: list[TestCase] = []
    for suite in suites:
        if not isinstance(suite, dict):
            return None
        cases = suite.get("test_cases")
        if not isinstance(cases, list):
            return None
        suite_name = _text(suite.get("name"), MAX_CASE_TEXT)
        for case in cases:
            if not isinstance(case, dict):
                return None
            status = case.get("status")
            if not isinstance(status, str) or status not in _FAILING_STATUSES:
                continue
            if len(failing) == MAX_FAILING_CASES:
                continue
            failing.append(
                TestCase(
                    suite=suite_name,
                    name=_text(case.get("name"), MAX_CASE_TEXT),
                    status=status,
                    message=_text(case.get("system_output"), MAX_CASE_TEXT),
                )
            )
    return TestReport(**counts, failing=tuple(failing))


def _parse_time(text: Any) -> datetime | None:
    """An ISO-8601 timestamp as an aware datetime, or None.

    A timestamp without an offset is read as UTC, so every value compares.
    """
    if not isinstance(text, str):
        return None
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when


def parse_notes(payload: Any, since: str | None) -> list[PrNote]:
    """Human notes from GitLab's merge-request ``notes`` JSON, oldest first.

    System notes are dropped, as is any note without an author id, username
    or body or with an unparseable ``created_at``. ``since`` keeps notes
    created strictly after it. At most :data:`MAX_NOTES` oldest notes return.

    Raises ``ValueError`` when ``since`` is not an ISO-8601 timestamp: that is
    a caller error, and a silent "no notes" would hide it.
    """
    cutoff = None
    if since is not None:
        cutoff = _parse_time(since)
        if cutoff is None:
            raise ValueError("since must be an ISO-8601 timestamp")
    if not isinstance(payload, list):
        return []

    dated: list[tuple[datetime, PrNote]] = []
    for note in payload:
        if not isinstance(note, dict) or note.get("system") is True:
            continue
        author = note.get("author")
        if not isinstance(author, dict):
            continue
        author_id = author.get("id")
        if isinstance(author_id, bool) or not isinstance(author_id, (int, str)):
            continue
        if author_id == "":
            continue
        when = _parse_time(note.get("created_at"))
        body = note.get("body")
        if when is None or not isinstance(body, str):
            continue
        if cutoff is not None and when <= cutoff:
            continue
        dated.append(
            (
                when,
                PrNote(
                    author_forge_id=sanitize_untrusted(str(author_id), MAX_CASE_TEXT),
                    author_username=_text(author.get("username"), MAX_CASE_TEXT),
                    created_at=sanitize_untrusted(note["created_at"], MAX_CASE_TEXT),
                    body=sanitize_untrusted(body, MAX_NOTE_BODY),
                ),
            )
        )
    dated.sort(key=lambda item: item[0])
    return [note for _, note in dated[:MAX_NOTES]]
