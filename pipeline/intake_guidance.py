"""Open questions from the decomposer, cleaned for a guidance record.

The product-analyst may add a top-level ``open_questions`` list beside a plan
when a request leaves a decision open. ``take_questions`` removes that key from
the plan, so the plan saved afterwards carries no unknown key, and returns the
questions cleaned for ``pipeline.plan_guidance.raise_guidance``.

The text comes from an outside ticket and is untrusted. A malformed value
yields no questions and never fails the intake: the key is removed either way.

``configured_delegate`` names the subject that configured a team's ticket
intake, the one plan delegate the intakes give a plan they make.
"""

from __future__ import annotations

import unicodedata
from typing import Any

from app.identity import LOCAL_OPERATOR, SYSTEM_SUBJECT_PREFIX
from pipeline.ownership import MAX_LENIENT_OWNER, _single_line
from pipeline.plan_guidance import MAX_QUESTION_CHARS, MAX_QUESTIONS

OPEN_QUESTIONS_KEY = "open_questions"
NO_DELEGATE_REASON = "no_configuring_subject"


def _strip_control(text: str) -> str:
    """Return ``text`` without Unicode control characters (category ``Cc``)."""
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cc")


def take_questions(plan: dict[str, Any]) -> list[str]:
    """Remove ``open_questions`` from ``plan`` and return its usable questions.

    Non-string entries and entries blank after cleaning are dropped. The result
    is capped at ``MAX_QUESTIONS`` and each question at ``MAX_QUESTION_CHARS``.
    """
    raw = plan.pop(OPEN_QUESTIONS_KEY, None)
    if not isinstance(raw, list):
        return []
    questions: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            continue
        text = _strip_control(entry).strip()[:MAX_QUESTION_CHARS].strip()
        if text:
            questions.append(text)
    return questions[:MAX_QUESTIONS]


def configured_delegate(configured_by: object) -> str | None:
    """Return the subject that configured a team, or ``None`` if it cannot hold a plan.

    The subject must be a single-line string of at most ``MAX_LENIENT_OWNER``
    characters once stripped, and must be a person's or service's own subject:
    not the local operator, and not a ``system:`` principal the platform mints.
    Anything else gives ``None``, and the intake plans with no delegate.
    """
    if not isinstance(configured_by, str) or not _single_line(configured_by):
        return None
    subject = configured_by.strip()
    if not subject or len(subject) > MAX_LENIENT_OWNER:
        return None
    if subject == LOCAL_OPERATOR.subject or subject.startswith(SYSTEM_SUBJECT_PREFIX):
        return None
    return subject
