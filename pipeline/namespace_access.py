"""Verify the namespace a request asks for, and audit every denial.

``verify_namespace`` decides whether a principal may reach the namespace it named,
using the accesses the namespace resolver reports for it. The check is fail
closed: a malformed request, an empty or unreadable resolver answer, and a
namespace outside the principal's accesses are all denials with a reason token.
The instance scope (``pipeline.scheduler_scope``) further refuses a namespace
the instance does not serve, and a malformed scope refuses every request.

Each denial appends one host audit record carrying the subject, the reason and
the requested value. A malformed value is recorded only as a SHA-256 prefix,
because it may be anything. A successful decision writes nothing. An audit
append that fails is logged and never changes the decision.
"""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TypeVar, cast

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.identity import Principal
from pipeline.actor import bind_namespace, bind_namespace_roles
from pipeline.audit import append_host_audit
from pipeline.namespace_resolver import (
    DefaultNamespaceResolver,
    NamespaceResolver,
    active_namespace_resolver,
    checked_accesses,
)
from pipeline.scheduler_scope import SchedulerScopeError, load_scope
from pipeline.store_records import InvalidRecordKeyError, validate_namespace

logger = logging.getLogger("pipeline.namespace_access")

#: The request header a caller names its namespace in. Every transport reads it.
NAMESPACE_HEADER = "x-fagan-namespace"

#: Reason tokens. Each denial carries exactly one of these.
NAMESPACE_MISSING = "namespace_missing"
NAMESPACE_MALFORMED = "namespace_malformed"
NAMESPACE_NOT_PERMITTED = "namespace_not_permitted"
NAMESPACE_ERROR = "namespace_error"
NAMESPACE_OUT_OF_SCOPE = "namespace_out_of_scope"

_AUDIT_ACTION = "namespace:verify"
_DIGEST_CHARS = 16


@dataclass(frozen=True)
class NamespaceDecision:
    """The outcome of one verification. A denial names no namespace and no roles."""

    allowed: bool
    namespace: str
    roles: frozenset[str]
    reason: str


def verify_namespace(
    principal: Principal,
    requested: str | None,
    resolver: NamespaceResolver | None = None,
) -> NamespaceDecision:
    """Return whether *principal* may reach the *requested* namespace.

    An empty *requested* selects the principal's one access, and is a denial
    when there are several. A malformed *requested* is refused before the
    resolver is consulted. Under a plugin resolver an agent principal reaches
    only the namespace equal to its ``team_scope``; under the default resolver
    an agent is scoped by the authorization check instead, as any principal is.
    """
    is_empty = requested is None or requested == ""
    is_valid = is_empty or _is_valid(requested)

    # The instance scope is read on every call, so a change to the environment
    # applies without a restart. A malformed scope denies every request.
    try:
        scope = load_scope(os.environ)
    except SchedulerScopeError:
        logger.error("namespace scope rejected reason=%s", NAMESPACE_ERROR)
        return _deny(principal, NAMESPACE_ERROR, requested, malformed=not is_valid)

    if not is_valid:
        return _deny(principal, NAMESPACE_MALFORMED, requested, malformed=True)

    try:
        active = resolver if resolver is not None else active_namespace_resolver()
        accesses = checked_accesses(active, principal)
    except Exception:  # noqa: BLE001 - any resolver failure denies, never allows
        logger.error("namespace resolver failed reason=%s", NAMESPACE_ERROR)
        return _deny(principal, NAMESPACE_ERROR, requested)

    if is_empty:
        if len(accesses) != 1:
            return _deny(principal, NAMESPACE_MISSING, requested)
        access = accesses[0]
    else:
        matches = [entry for entry in accesses if entry.namespace == requested]
        if not matches:
            return _deny(principal, NAMESPACE_NOT_PERMITTED, requested)
        access = matches[0]

    is_plugin_resolver = not isinstance(active, DefaultNamespaceResolver)
    if (
        is_plugin_resolver
        and principal.principal_type == "agent"
        and access.namespace != principal.team_scope
    ):
        return _deny(principal, NAMESPACE_NOT_PERMITTED, requested)

    if scope is not None and not scope.allows(access.namespace):
        return _deny(principal, NAMESPACE_OUT_OF_SCOPE, requested)
    return NamespaceDecision(True, access.namespace, access.roles, "")


class NamespaceDenied(Exception):
    """A request asked for a namespace it may not reach. Carries the reason token only."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@contextmanager
def enter_request_namespace(
    principal: Principal, requested: str | None
) -> Iterator[NamespaceDecision]:
    """Verify *requested* for *principal*, then bind its namespace for the request.

    A denial raises :class:`NamespaceDenied` before the body runs, so nothing
    namespace-scoped executes unless the namespace was verified.
    """
    decision = verify_namespace(principal, requested)
    if not decision.allowed:
        raise NamespaceDenied(decision.reason)
    with bind_namespace(decision.namespace), bind_namespace_roles(
        _scoped_roles(principal, decision)
    ):
        yield decision


def _scoped_roles(principal: Principal, decision: NamespaceDecision) -> frozenset[str]:
    """Return the roles a plugin resolver scoped to the request, or ``frozenset()``.

    Only a plugin resolver may scope a role to a namespace: the default
    resolver reports the principal's own token claims, which name no namespace
    and so grant nothing here. Only a human is scoped (an agent's authority
    comes from its team binding, not from a resolver's grant). Any failure to
    work this out binds nothing, so the request runs with no scoped roles.
    """
    try:
        is_plugin_resolver = not isinstance(
            active_namespace_resolver(), DefaultNamespaceResolver
        )
        if is_plugin_resolver and principal.principal_type == "human":
            return decision.roles
        return frozenset()
    except Exception:  # noqa: BLE001 - fail closed: no scoped roles on any error
        logger.warning("namespace roles not scoped reason=%s", NAMESPACE_ERROR)
        return frozenset()


_T = TypeVar("_T")


async def serve_in_request_namespace(
    principal: Principal,
    header_values: list[str],
    serve: Callable[[], Awaitable[_T]],
    refuse: Callable[[str], Awaitable[_T]],
) -> _T:
    """Serve one request inside the namespace its header names.

    *header_values* is every value of ``X-Fagan-Namespace``; none means no
    namespace is named. A repeated header is joined into one value that the
    namespace grammar refuses, so it is a malformed denial, never a choice
    between the two. A denial before *serve* runs is answered by ``refuse``
    with the reason token. A denial raised by *serve* itself propagates.
    """
    requested = ",".join(header_values) or None
    admitted = False
    try:
        with enter_request_namespace(principal, requested):
            admitted = True
            return await serve()
    except NamespaceDenied as denied:
        if admitted:
            raise
        return await refuse(denied.reason)


async def serve_http_in_namespace(
    principal: Principal,
    request: Request,
    correlation: str,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Serve one Starlette request inside the namespace its header names.

    A refused namespace is answered with a 403 carrying the reason token and
    *correlation*; the value the caller asked for is never echoed.
    """
    return await serve_in_request_namespace(
        principal,
        request.headers.getlist(NAMESPACE_HEADER),
        lambda: call_next(request),
        lambda reason: _namespace_denied_response(reason, correlation),
    )


async def _namespace_denied_response(reason: str, correlation: str) -> JSONResponse:
    """Build the 403 for a refused namespace: the reason token and the correlation id."""
    return JSONResponse(
        status_code=403, content={"detail": reason, "correlation_id": correlation}
    )


def _is_valid(requested: object) -> bool:
    """Return whether *requested* is a whole, valid namespace value."""
    try:
        # cast: validate_namespace rejects a non-str itself, which is the check here.
        validate_namespace(cast(str, requested))
    except InvalidRecordKeyError:
        return False
    return True


def _requested_field(requested: object, malformed: bool) -> object:
    """Return the value to record for *requested*, never a raw malformed one."""
    if not malformed:
        return "" if requested is None else requested
    if isinstance(requested, str):
        data = requested.encode("utf-8", "surrogatepass")
    else:
        data = type(requested).__name__.encode("utf-8")
    return hashlib.sha256(data).hexdigest()[:_DIGEST_CHARS]


def _deny(
    principal: Principal,
    reason: str,
    requested: object,
    *,
    malformed: bool = False,
) -> NamespaceDecision:
    """Audit one denial, then return it. The audit write cannot change the outcome."""
    try:
        append_host_audit(
            action=_AUDIT_ACTION,
            outcome="denied",
            detail={
                "subject": principal.subject,
                "reason": reason,
                "requested": _requested_field(requested, malformed),
                "correlation_id": principal.correlation_id,
            },
        )
    except Exception:  # noqa: BLE001 - an audit failure must not turn a denial into an allow
        logger.error("namespace denial audit append failed reason=%s", reason)
    return NamespaceDecision(False, "", frozenset(), reason)
