"""Plan ownership records (ADR 0006, ADR 0009).

An owner is one named principal; delegates are additional principals the owner
named. Both are stored on the manifest at ingest and default to today's
behaviour: the ingester owns the plan and delegates nothing.
"""

from __future__ import annotations

import re
from typing import Any

from app.identity import LOCAL_OPERATOR

from .audit import record_audit

#: A subject: one line, 1-64 characters, no control characters. The owner is
#: interpolated into the line-oriented notifications log, so a newline would
#: forge a line there. This is the same 1-64 character bound and one-line
#: intent as ``actor.CORRELATION_ID_RE``, with a wider charset because a
#: subject may be an email address or ``ops:oncall``.
#:
#: Defined here, once, and imported by ``pipeline.service_decisions``: both the
#: ingest boundary and the routing read-back must accept exactly the same
#: subjects, so the two copies must not drift apart.
SUBJECT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@:-]{0,63}")

#: Cap on an owner that is *not* held to ``SUBJECT_RE`` (the ingester default,
#: an OIDC ``issuer#sub`` principal). Wide enough for any real issuer URL plus a
#: subject claim, small enough that it cannot bury neighbouring log records.
MAX_LENIENT_OWNER = 256

#: An OIDC principal, ``<issuer>#<sub>``, as ``app/oidc.py`` builds it: an http
#: or https issuer URL, one ``#``, and a non-empty subject. No whitespace and no
#: second ``#``, so the value is one token in a log line.
OIDC_PRINCIPAL_RE = re.compile(r"https?://[^\s#]+#[^\s#]+")

#: Everything a line-oriented log must never see: C0 controls (which include
#: ``\n``, ``\r`` and the ANSI escape), DEL, C1 controls, and the Unicode line
#: and paragraph separators. Checked on the raw value, before stripping, because
#: stripping would hide a trailing newline.
_FORBIDDEN_CHARS = frozenset(
    map(chr, range(0x20))  # C0 controls: \n \r \t \x1b and friends
) | {"\x7f"}  # DEL
_FORBIDDEN_CHARS |= frozenset(map(chr, range(0x80, 0xA0)))  # C1 controls: \x85
_FORBIDDEN_CHARS |= {"\u2028", "\u2029"}  # LINE/PARAGRAPH SEPARATOR

#: The refusal an invalid owner gets. It is the message ingest already returned
#: for a non-string owner, reused verbatim because the ingest path turns exactly
#: this ``ValueError`` into its structured ``{"ok": False}`` refusal.
OWNER_REFUSAL = "invalid owner: must be a non-empty string"


def _single_line(value: str) -> bool:
    """Return whether *value* is safe to write as one line of a log.

    No C0/C1 control character, no DEL, no Unicode line separator - so a value
    that passes cannot start a new record or steer a terminal. Checked on the
    raw value, before any stripping, because stripping would hide a trailing
    newline.
    """
    return not (_FORBIDDEN_CHARS & set(value))


def subject_or_none(value: object) -> str | None:
    """Return *value* as a routing subject, or ``None`` when it is not one.

    The shared shape bound: a single line of ``SUBJECT_RE``. Non-strings are
    rejected outright rather than coerced - ``str()`` would turn ``123`` into a
    routable ``"123"``.
    """
    if not isinstance(value, str) or not _single_line(value):
        return None
    candidate = value.strip()
    return candidate if SUBJECT_RE.fullmatch(candidate) else None


def oidc_principal_or_none(value: object) -> str | None:
    """Return *value* as an OIDC principal ``<issuer>#<sub>``, or ``None``.

    The shape ``app/oidc.py`` gives a login subject. It must be one line with
    no surrounding whitespace, at most ``MAX_LENIENT_OWNER`` characters, and
    match ``OIDC_PRINCIPAL_RE``. Non-strings are refused rather than coerced.
    """
    if not isinstance(value, str) or not _single_line(value):
        return None
    if value != value.strip() or len(value) > MAX_LENIENT_OWNER:
        return None
    return value if OIDC_PRINCIPAL_RE.fullmatch(value) else None


def ownership_from_plan(plan: dict[str, Any], ingested_by: str) -> dict[str, Any]:
    """Return the ``owner``/``delegates`` pair to persist for *plan*.

    ``owner`` defaults to whoever ingested the plan, so an existing plan that
    carries neither field behaves exactly as it does today. A plan that names
    an owner keeps it across re-ingests unless the plan names a different one.
    ``delegates`` is a list of subjects; a malformed value is a rejection rather
    than a silent empty list, because a dropped delegate silently removes
    someone's authority.
    """
    # An owner the plan names is interpolated into the line-oriented
    # notifications log, so it must be a single-line subject; anything else is
    # refused here, at the boundary. ValueError, not TypeError: the ingest path
    # turns this into its structured {"ok": False} refusal, which only catches
    # ValueError.
    # Two shapes are accepted: a routing subject, and an OIDC principal
    # ``<issuer>#<sub>`` (the form an OIDC login subject takes, which a
    # subject bound cannot hold). The principal is safe here for the same
    # reason the subject is: it is one line with no whitespace, and it is
    # capped at MAX_LENIENT_OWNER, so the notifications log, which is
    # line-oriented, cannot be given a new record or a long one.
    named_owner = plan.get("owner")
    if named_owner:
        if (
            subject_or_none(named_owner) is None
            and oidc_principal_or_none(named_owner) is None
        ):
            raise ValueError(OWNER_REFUSAL)
        owner = named_owner
    else:
        # The ingester is not required to be a routing subject: an OIDC
        # principal is ``f"{issuer}#{sub}"``, and ``#`` and ``/`` are outside
        # SUBJECT_RE, so a shape bound here would break ingest for every
        # authenticated OIDC caller. The log-safety bound still applies - no
        # control character, nothing a line-oriented record cannot hold, and a
        # length cap - because this value is written to the notifications log
        # too. Routing re-validates against SUBJECT_RE when the record is read
        # back, so a non-conforming owner cannot reach the log twice over.
        if not isinstance(ingested_by, str) or not _single_line(ingested_by):
            raise ValueError(OWNER_REFUSAL)
        if not ingested_by.strip():
            raise ValueError(OWNER_REFUSAL)
        if len(ingested_by.strip()) > MAX_LENIENT_OWNER:
            raise ValueError(OWNER_REFUSAL)
        owner = ingested_by
    delegates = plan.get("delegates") or []
    if not isinstance(delegates, list):
        # ValueError, not TypeError: the ingest path turns this into its
        # structured {"ok": False} refusal, which only catches ValueError.
        raise ValueError(  # noqa: TRY004 - ingest's refusal path catches ValueError
            "invalid delegates: must be a list of subjects"
        )
    cleaned: list[str] = []
    for delegate in delegates:
        if not isinstance(delegate, str) or not delegate.strip():
            raise ValueError("invalid delegates: every entry must be a subject")
        cleaned.append(delegate)
    return {"owner": owner, "delegates": cleaned}


def resolve_ownership(
    plan_name: str, plan: dict[str, Any], prior: dict[str, Any], actor: str
) -> dict[str, Any]:
    """Return the ``owner``/``delegates`` to persist for this ingest.

    Ownership is authority -- an owner may approve, reject and merge -- so the
    plan file, which ``save_plan`` writes for any caller, cannot be what grants
    it. On every later ingest the
    manifest's ownership stands unless the plan names a different one, and that
    change is allowed only for the current owner or the local operator. Any
    other caller gets a ``ValueError``, which ingest returns as its structured
    refusal. Every attempted change is audited, allowed or denied. On the first
    ingest only the local operator may name an owner that differs from the
    caller or supply delegates; any other caller owns the plan they created,
    delegates nothing, and any naming thus ignored is recorded as
    ``plan:ownership_change`` with outcome ``ignored``.
    """
    requested = ownership_from_plan(plan, actor)
    # Normalise the owner: a whitespace variant would produce a manifest no
    # principal can match, and once an ownership is set only the owner or the
    # local operator can repair it. ``ownership_from_plan`` keeps validating
    # the shape; normalisation belongs here, on the way to the manifest.
    requested["owner"] = requested["owner"].strip()
    if not prior:
        # ADR 0006 decision 1: the owner is the authenticated caller at
        # ingest. A plan file is writable by any caller, so only the local
        # operator may name a different owner or any delegates on the first
        # ingest; everyone else owns the plan they created and delegates
        # nothing.
        if actor != LOCAL_OPERATOR.subject:
            if requested["owner"] != actor or requested["delegates"]:
                record_audit(
                    plan_name,
                    action="plan:ownership_change",
                    outcome="ignored",
                    detail={
                        "ignored_owner": requested["owner"],
                        "ignored_delegates": len(requested["delegates"]),
                    },
                )
            return {"owner": actor, "delegates": []}
        return requested
    current = {
        "owner": str(prior.get("owner") or ""),
        "delegates": list(prior.get("delegates") or []),
    }
    plan_owner = plan.get("owner")
    proposed = {
        "owner": str(plan_owner).strip() if plan_owner else current["owner"],
        "delegates": requested["delegates"]
        if "delegates" in plan
        else current["delegates"],
    }
    if proposed == current:
        return current
    allowed = actor == LOCAL_OPERATOR.subject or (
        bool(current["owner"]) and actor == current["owner"]
    )
    record_audit(
        plan_name,
        action="plan:ownership_change",
        outcome="allowed" if allowed else "denied",
        detail={
            "from_owner": current["owner"],
            "to_owner": proposed["owner"],
            "delegates_changed": proposed["delegates"] != current["delegates"],
        },
    )
    if not allowed:
        raise ValueError(
            "changing a plan's owner or delegates requires its current owner"
        )
    return proposed
