"""One-time completion token an agent presents to close its own story.

The token is minted at dispatch and only its SHA-256 digest is stored, on the
story record under ``STORY_FIELD``. ``consume`` checks the presented token and
burns the field in one locked read-modify-write, so a second presentation is
refused. Neither the token nor its digest is ever logged or returned.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from .actor import current_namespace
from .manifest_revision import StaleManifestError
from .store_records import UnknownNamespaceError

logger = logging.getLogger(__name__)

STORY_FIELD = "agent_callback"
TOKEN_TTL_SECONDS = 24 * 3600
TOKEN_BYTES = 32
MAX_PRESENTED_LENGTH = 128

_IN_PROGRESS = "in_progress"


def mint(attempt: int, now: datetime) -> tuple[str, dict[str, Any]]:
    """Return ``(token, record)``; only ``record`` (the digest) is persisted."""
    _require_aware(now)
    _require_attempt(attempt)
    token = secrets.token_urlsafe(TOKEN_BYTES)
    record = {
        "sha256": hashlib.sha256(token.encode()).hexdigest(),
        "attempt": attempt,
        "expires_at": (now + timedelta(seconds=TOKEN_TTL_SECONDS)).isoformat(),
    }
    return token, record


def verify(record: object, presented: object, attempt: int, now: datetime) -> bool:
    """Return True only for the live, unexpired token of this attempt.

    Never raises: any malformed input is a refusal.
    """
    if not isinstance(record, dict):
        return False
    digest = record.get("sha256")
    recorded_attempt = record.get("attempt")
    expires_raw = record.get("expires_at")
    if not isinstance(digest, str) or not digest.isascii():
        return False
    if type(recorded_attempt) is not int or recorded_attempt != attempt:
        return False
    if not isinstance(expires_raw, str) or not _is_live(expires_raw, now):
        return False
    if not isinstance(presented, str) or not presented or not presented.isascii():
        return False
    if len(presented) > MAX_PRESENTED_LENGTH:
        return False
    presented_digest = hashlib.sha256(presented.encode()).hexdigest()
    return hmac.compare_digest(presented_digest, digest)


def consume(
    plan_name: str,
    story_key: str,
    attempt: int,
    presented: object,
    *,
    now: datetime | None = None,
    lock_attempts: int = 10,
    retry_s: float = 0.1,
) -> str:
    """Burn the story's token if *presented* is valid; return the outcome.

    Returns ``"accepted"``, ``"refused"``, ``"busy"`` (plan lock not acquired,
    or a concurrent write made the commit stale) or ``"unknown"`` (no such plan
    or story). A refusal is decided before any lock is requested: an unknown
    target, a story not in progress, or a token that does not verify is answered
    from the lock-free read, so an unauthenticated caller cannot create lock
    files or contend for a plan lock by naming a plan that does not exist or by
    presenting a wrong token. Only a token that verifies takes the plan lock,
    where it is verified again and burned. Nothing is written unless the token
    verifies.
    """
    from . import concurrency

    if now is None:
        now = datetime.now(UTC)
    story = _target_story(plan_name, story_key)
    if story is None:
        _log_unknown_target()
        return "unknown"
    if story.get("status") != _IN_PROGRESS:
        _log(plan_name, story_key, attempt, "refused", "not_in_progress")
        return "refused"
    if not verify(story.get(STORY_FIELD), presented, attempt, now):
        _log(plan_name, story_key, attempt, "refused", "token_rejected")
        return "refused"
    for tries_left in range(lock_attempts, 0, -1):
        with concurrency._plan_lock(plan_name) as acquired:
            if acquired:
                return _consume_locked(plan_name, story_key, attempt, presented, now)
        if tries_left > 1:
            time.sleep(retry_s)
    _log(plan_name, story_key, attempt, "busy", "lock_not_acquired")
    return "busy"


def _consume_locked(
    plan_name: str,
    story_key: str,
    attempt: int,
    presented: object,
    now: datetime,
) -> str:
    """Verify and burn under the plan lock. The caller holds the lock."""
    from . import concurrency, story_commit

    story = _target_story(plan_name, story_key)
    if story is None:
        _log_unknown_target()
        return "unknown"
    if story.get("status") != _IN_PROGRESS:
        _log(plan_name, story_key, attempt, "refused", "not_in_progress")
        return "refused"
    if not verify(story.get(STORY_FIELD), presented, attempt, now):
        _log(plan_name, story_key, attempt, "refused", "token_rejected")
        return "refused"
    burned = {key: value for key, value in story.items() if key != STORY_FIELD}
    try:
        story_commit.commit_story(plan_name, story_key, burned)
    except (StaleManifestError, concurrency.PlanLockReacquireTimeout) as exc:
        _log(plan_name, story_key, attempt, "busy", type(exc).__name__)
        return "busy"
    _log(plan_name, story_key, attempt, "accepted", "token_burned")
    return "accepted"


def _target_story(plan_name: str, story_key: str) -> dict[str, Any] | None:
    """Return the story record, or None when the namespace, plan or story is unknown.

    A read only: it takes no lock and creates no file.
    """
    from . import bound_records, server

    try:
        manifest = bound_records.get_manifest(server._store, plan_name)
    except UnknownNamespaceError:
        return None
    stories = manifest.get("stories") if manifest is not None else None
    story = stories.get(story_key) if isinstance(stories, dict) else None
    return story if isinstance(story, dict) else None


def _log_unknown_target() -> None:
    """Log the outcome only: an unknown plan or story name is caller-chosen."""
    logger.info("agent callback target unknown", extra={"outcome": "unknown"})


def _log(plan_name: str, story_key: str, attempt: int, outcome: str, reason: str) -> None:
    logger.info(
        "agent callback token consume",
        extra={
            "plan": plan_name,
            "story": story_key,
            "attempt": attempt,
            "namespace": current_namespace(),
            "outcome": outcome,
            "reason": reason,
        },
    )


def _is_live(expires_raw: str, now: datetime) -> bool:
    if now.utcoffset() is None:
        return False
    try:
        expires_at = datetime.fromisoformat(expires_raw)
    except ValueError:
        return False
    if expires_at.utcoffset() is None:
        return False
    return now < expires_at


def _require_aware(now: datetime) -> None:
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")


def _require_attempt(attempt: int) -> None:
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
        raise ValueError("attempt must be a non-negative int")
