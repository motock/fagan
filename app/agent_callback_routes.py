"""Token-authenticated completion callback: ``POST /agent-callback/v1/done``.

An agent that finishes its story posts its one-time completion token here and
the dashboard publishes ``agent_done`` for it. The path sits outside the
tenant-data prefixes, so no API key is checked: the token is the only
credential, and the namespace comes from the validated body. Deny by default:
the route answers 404 unless ``PIPELINE_SCAN_SIGNALS_AT_SOURCE`` is on.

Tokens are never logged or audited; only their outcome is.

A refused token is charged to a bucket keyed on the story it names, never to
the client address: every loopback caller shares one address, so a client-keyed
failure bucket would let one agent's wrong tokens block every other agent's
genuine callback. Once a story's bucket is spent, its further refusals are not
audited; they answer the same 404 as any refusal, so the response never shows
whether the named story exists. A correct token is always checked, whatever the
bucket holds. The per-client request bucket is the only flood limit, and the
only source of a 429.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.credentials import is_default_namespace
from pipeline import agent_callback_token, audit, event_wiring, events, scan_cadence
from pipeline.actor import bind_namespace
from pipeline.rate_limit import RateLimiter
from pipeline.store_records import (
    validate_namespace,
    validate_plan_name,
    validate_story_key,
)

logger = logging.getLogger(__name__)

PATH = "/agent-callback/v1/done"
REQUESTS_PER_MINUTE = 300
FAILED_ATTEMPTS_PER_MINUTE = 10
MAX_BODY_BYTES = 2048
MAX_TOKEN_LENGTH = 128
MAX_ATTEMPT = 1_000_000
_FIELDS = frozenset({"namespace", "plan", "story_key", "attempt", "token"})
_NOT_FOUND = {"detail": "Not Found"}
_INVALID = {"detail": "invalid request"}
_TOO_MANY = {"detail": "too many requests"}
_TRY_AGAIN = {"detail": "try again"}

_limiter: RateLimiter | None = None
_limiter_lock = threading.Lock()


@dataclass(frozen=True)
class _Callback:
    namespace: str | None
    plan: str
    story_key: str
    attempt: int
    token: str = field(repr=False)


class _Malformed(Exception):
    """A body that failed validation; ``reason`` names the failed check, never the value."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _BodyTooLarge(Exception):
    """The body exceeded ``MAX_BODY_BYTES``."""


def _rate_limiter() -> RateLimiter:
    """Return the one limiter this process shares across callback requests."""
    global _limiter
    with _limiter_lock:
        if _limiter is None:
            _limiter = RateLimiter(FAILED_ATTEMPTS_PER_MINUTE, REQUESTS_PER_MINUTE)
        return _limiter


def _client_class(client: str) -> str:
    """Log-safe class of a client address: never the address itself."""
    try:
        return "loopback" if ipaddress.ip_address(client).is_loopback else "remote"
    except ValueError:
        return "unknown"


def _text(value: object, check: Callable[[str], object]) -> str:
    """Return *value* when it is a string that *check* accepts."""
    if not isinstance(value, str):
        raise _Malformed("type")
    try:
        check(value)
    except ValueError as exc:
        raise _Malformed("value") from exc
    return value


def _attempt(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_ATTEMPT:
        raise _Malformed("attempt")
    return value


def _token(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_TOKEN_LENGTH:
        raise _Malformed("token")
    return value


def _parse_callback(raw: bytes) -> _Callback:
    """Return the validated callback, or raise ``_Malformed``."""
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise _Malformed("not_json") from exc
    if not isinstance(body, dict) or frozenset(body) != _FIELDS:
        raise _Malformed("fields")
    namespace = body["namespace"]
    if namespace is not None:
        namespace = _text(namespace, validate_namespace)
    return _Callback(
        namespace=namespace,
        plan=_text(body["plan"], validate_plan_name),
        story_key=_text(body["story_key"], validate_story_key),
        attempt=_attempt(body["attempt"]),
        token=_token(body["token"]),
    )


def _request_shape_refusal(request: Request) -> str | None:
    """Return why the request's shape is refused, or None for the agent's own POST shape.

    The agent posts JSON with no ``Origin`` and no forwarding header. A browser
    or a proxy adds one of these, so they are refused before the body is read.
    """
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        return "content_type"
    if "origin" in request.headers:
        return "origin"
    if "x-forwarded-for" in request.headers or "forwarded" in request.headers:
        return "forwarded"
    return None


async def _read_capped(request: Request) -> bytes:
    """Read the body, refusing as soon as it passes ``MAX_BODY_BYTES``."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise _BodyTooLarge()
        chunks.append(chunk)
    return b"".join(chunks)


def _namespace_scope(namespace: str | None) -> AbstractContextManager[None]:
    return nullcontext() if namespace is None else bind_namespace(namespace)


def _publish_agent_done(callback: _Callback) -> None:
    """Publish ``agent_done``; a failure is logged by class and never raised."""
    identity = f"agent_done:{callback.namespace or 'default'}:{callback.plan}:{callback.story_key}:{callback.attempt}"
    # Stamp only a non-default namespace: an explicit "default" stamp would make
    # the wake key (namespace, plan) differ from every other publisher's (None, plan).
    namespace = None if callback.namespace is None or is_default_namespace(callback.namespace) else callback.namespace
    event = events.make_event(
        "agent_done",
        callback.plan,
        story_key=callback.story_key,
        payload={"source": "callback", "attempt": callback.attempt},
        event_id=hashlib.sha256(identity.encode()).hexdigest(),
        namespace=namespace,
    )
    try:
        event_wiring.get_bus().publish(event)
    except Exception as exc:  # noqa: BLE001 - the 60 s backstop recovers a lost publish
        logger.warning(
            "agent callback publish failed; the backstop will recover it",
            extra={"plan": callback.plan, "story": callback.story_key, "error": type(exc).__name__},
        )


def _target_key(callback: _Callback) -> str:
    """Return the refusal-bucket key for the story a callback names.

    A null namespace and the default namespace name the same story, so both
    charge the same bucket.
    """
    namespace = callback.namespace
    if namespace is None or is_default_namespace(namespace):
        namespace = "default"
    return f"target:{namespace}|{callback.plan}|{callback.story_key}"


def _record_outcome(callback: _Callback, outcome: str) -> None:
    """Write one audit record for *outcome*. The caller holds the namespace scope."""
    audit.record_audit(
        callback.plan,
        action="agent_callback",
        outcome=outcome,
        target={"story": callback.story_key, "attempt": callback.attempt},
    )


def _verify_and_publish(callback: _Callback) -> str:
    """Burn the token inside the request namespace; publish and audit on acceptance.

    Runs in the threadpool, so it never calls the rate limiter, which has no
    lock of its own. A ``refused`` outcome is charged and audited by the handler
    on the event loop. ``unknown`` names no story and is neither charged nor
    audited, so an unauthenticated caller cannot write to any tenant's audit
    chain through it.
    """
    with _namespace_scope(callback.namespace):
        outcome = agent_callback_token.consume(
            callback.plan, callback.story_key, callback.attempt, callback.token
        )
        if outcome == "accepted":
            _publish_agent_done(callback)
            _record_outcome(callback, outcome)
    return outcome


def _audit_refusal(callback: _Callback) -> None:
    """Audit a refusal the handler has charged to its story bucket, in the request namespace."""
    with _namespace_scope(callback.namespace):
        _record_outcome(callback, "refused")


def _rate_limited(client: str) -> JSONResponse:
    logger.warning("agent callback rate limited", extra={"client_class": _client_class(client)})
    return JSONResponse(status_code=429, content=_TOO_MANY)


async def agent_done_callback(request: Request) -> JSONResponse:
    if not scan_cadence.signals_at_source_enabled():
        return JSONResponse(status_code=404, content=_NOT_FOUND)
    limiter = _rate_limiter()
    client = limiter.client_ip(dict(request.scope))
    if not limiter.check_request(client).allowed:
        return _rate_limited(client)
    refusal = _request_shape_refusal(request)
    if refusal is not None:
        logger.warning(
            "agent callback rejected",
            extra={"reason": refusal, "client_class": _client_class(client)},
        )
        return JSONResponse(status_code=400, content=_INVALID)
    try:
        raw = await _read_capped(request)
    except _BodyTooLarge:
        logger.warning("agent callback body too large", extra={"client_class": _client_class(client)})
        return JSONResponse(status_code=413, content={"detail": "payload too large"})
    try:
        callback = _parse_callback(raw)
    except _Malformed as exc:
        logger.warning(
            "agent callback rejected",
            extra={"reason": exc.reason, "client_class": _client_class(client)},
        )
        return JSONResponse(status_code=400, content=_INVALID)
    outcome = await run_in_threadpool(_verify_and_publish, callback)
    if outcome == "busy":
        return JSONResponse(status_code=503, content=_TRY_AGAIN)
    if outcome == "accepted":
        return JSONResponse(status_code=202, content={"ok": True})
    if outcome == "refused":
        if limiter.record_failed_auth(_target_key(callback)).allowed:
            await run_in_threadpool(_audit_refusal, callback)
        else:
            logger.warning(
                "agent callback refusal bucket spent",
                extra={"client_class": _client_class(client)},
            )
    return JSONResponse(status_code=404, content=_NOT_FOUND)


def register_agent_callback(app: FastAPI) -> None:
    """Mount the callback route; it is kept out of the OpenAPI document."""
    app.add_api_route(PATH, agent_done_callback, methods=["POST"], include_in_schema=False)
