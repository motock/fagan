"""Service-layer authorization: where the pipeline asks the policy for a decision.

ADR 0009 puts authorization in the service, not the transport, so the
dashboard, chat and MCP adapters cannot bypass it. ``app/policy.py`` supplies
the ``Authorizer`` and the fail-closed ``is_allowed`` wrapper; this module is
the single place the service asks, so every enforced operation shares one
semantics:

* enforcement is ON unless ``PIPELINE_POLICY_ENFORCE`` is set to an explicit
  disabling value -- the default is the restrictive one;
* a refusal is returned to the caller as ``{"ok": False, "error": ...}``, the
  shape every mutating service operation already returns;
* a refusal is recorded in the plan's notification sidecar, so an operator can
  see who was turned away and from what, before the audit stream exists;
* a denial always reaches the audit stream; an allowed decision does unless the
  caller passes ``record_allowed=False``, which exists for the high-frequency
  operations whose allowed records would bury the chain;
* anything unexpected -- an unreadable manifest, a policy that raises -- lands
  denied, never allowed.
"""

from __future__ import annotations

import logging
import os

from app.policy import (  # noqa: F401 (activate_authorizer re-exported for pipeline callers)
    Action,
    Resource,
    activate_authorizer,
    default_authorizer,
    is_allowed,
)

from .actor import current_namespace_roles, current_principal
from .audit import append_host_audit, record_audit
from .telemetry import record_authz_decision

logger = logging.getLogger("pipeline")

#: Enforcement is on by default; only these values turn it off.
ENFORCE_ENV = "PIPELINE_POLICY_ENFORCE"
_DISABLING_VALUES = frozenset({"0", "false", "no", "off", "disabled"})

#: The team a plan belongs to when it declares none. One implicit team keeps
#: local mode a single-operator deployment; ADR 0009's tenant chain is only
#: populated once the shared control plane exists.
DEFAULT_TEAM = "local"

_warned_disabled = False


def enforcement_enabled(environ: dict[str, str] | None = None) -> bool:
    """Return whether a refusal must be enforced.

    Only an explicit disabling value turns enforcement off; an unset, empty,
    unrecognized or misspelled value keeps it on, so a typo can never silently
    disable a security control.
    """
    env = os.environ if environ is None else environ
    return str(env.get(ENFORCE_ENV, "")).strip().lower() not in _DISABLING_VALUES


def resource_for(manifest: dict | None, plan_name: str, story_key: str | None) -> Resource:
    """Build the ADR 0009 scope chain for one operation."""
    data = manifest if isinstance(manifest, dict) else {}
    team = str(data.get("team") or DEFAULT_TEAM)
    return Resource(
        team=team,
        repo=str(data.get("repo_root") or ""),
        plan=plan_name,
        story=story_key or "",
        owner=str(data.get("owner") or ""),
        delegates=tuple(data.get("delegates") or ()),
        namespace_roles=current_namespace_roles(),
    )


def _load_manifest(plan_name: str) -> dict:
    """Read the plan manifest, or an empty dict when it cannot be read."""
    try:
        from .store import build_store

        return build_store().get_manifest(plan_name)
    except Exception as exc:  # noqa: BLE001 - an unreadable manifest must not allow
        logger.warning("plan manifest unreadable for authorization: %s", type(exc).__name__)
        return {}


def _record_denial(
    action: str,
    principal_subject: str,
    plan_name: str,
    story_key: str | None,
    reason: str = "",
) -> None:
    """Append an ``authorization_denied`` record to the plan's sidecar.

    ``reason`` names *why* the denial happened when the policy was never the
    arbiter (the agent guard below sets ``agent_principal``), so an operator can
    tell a policy refusal from a structural one.
    """
    try:
        from .persistence import _notify_user

        suffix = f" ({reason})" if reason else ""
        _notify_user(
            plan_name,
            f"authorization denied: {action} by {principal_subject}{suffix}",
            story_key=story_key,
            severity="warning",
            event="authorization_denied",
        )
    except Exception:  # noqa: BLE001 - recording a denial is best-effort
        logger.warning(
            "could not record authorization denial action=%s plan=%s", action, plan_name
        )


#: ADR 0014 decision 3: an agent may draft, patch and dispatch, but the two
#: decisions that need a human accountable for them -- approving a plan's work
#: and writing configuration -- are never an agent's. Rejecting stays allowed:
#: refusing work is safe, and a stuck plan must be unblockable without a human.
AGENT_FORBIDDEN_ACTIONS = frozenset({"plan:approve", "config:write"})


def _manifest_team(manifest: dict | None) -> str:
    """Return the plan's declared team, or ``""`` when it declares none.

    Distinct from ``resource_for``'s ``Resource.team``, which substitutes
    ``DEFAULT_TEAM`` for a missing one: the agent scope check below must tell
    "this plan belongs to no team" from "this plan belongs to the local team".
    """
    data = manifest if isinstance(manifest, dict) else {}
    return str(data.get("team") or "").strip()


def _team_scope_covers(team_scope: str, team: str) -> bool:
    """Return whether *team_scope* names *team* (its ``<team-id>`` segment).

    ``Resource`` carries no org field, so the ``<org-id>`` segment is not
    compared here; the team id is the boundary the plan manifest declares.
    """
    _org, _, scope_team = team_scope.partition("/")
    return bool(team) and scope_team == team


def _agent_structural_denial(
    principal, action_label: str, team: str | None = None
) -> str:
    """Return the structural denial reason for *principal*, or ``""``.

    One place for every rule that refuses an agent without asking the policy,
    because the rules are structural rather than a grant an operator can hand
    out. Two production paths reach them: ``authorize`` decides a plan-scoped
    operation and ``refusal_for_host_config`` decides a host-scoped write
    (``set_role_default``, ``record_security_audit``) against an empty resource.
    Both call this before the authorizer, so no operator plugin can grant an
    agent an approval, a configuration write, or another team's work.

    ADR 0014 decision 3 says a team agent acts only inside its team scope, so an
    agent is confined to plans whose manifest declares its own team id. ``team``
    is that declared team for a plan-scoped decision and ``None`` for a
    host-scoped one, which has no plan to scope. The check fails closed: an
    agent is refused on a plan that declares no team at all.
    """
    if principal.principal_type != "agent":
        return ""
    if action_label in AGENT_FORBIDDEN_ACTIONS:
        return "agent_principal"
    if team is not None and not _team_scope_covers(principal.team_scope, team):
        return "agent_team_scope"
    return ""


def authorize(
    action: Action | str,
    *,
    plan_name: str,
    story_key: str | None = None,
    manifest: dict | None = None,
    record_allowed: bool = True,
) -> dict | None:
    """Return a refusal dict when *action* is denied, or ``None`` when allowed.

    ``record_allowed=False`` keeps the decision but skips the ``allowed`` audit
    record; denials are always recorded (sidecar, audit and warning log), because
    a denial is what an investigator needs. The option exists for operations that
    run on a high-frequency schedule -- ``checkpoint`` in particular, which every
    agent tick and every MCP ``checkpoint_story`` call reaches -- where writing
    an ``allowed`` record per call would bury the audit chain in noise without
    adding a fact worth having. Refusals of those operations stay fully audited.
    """
    global _warned_disabled

    if not enforcement_enabled():
        if not _warned_disabled:
            _warned_disabled = True
            logger.warning(
                "%s disables policy enforcement; every action is allowed",
                ENFORCE_ENV,
            )
        return None

    action_label = action.value if isinstance(action, Action) else str(action)
    principal = current_principal()
    if manifest is None:
        manifest = _load_manifest(plan_name)
    # ADR 0014 decision 3: this refusal sits in ``authorize`` rather than in the
    # policy because it is structural, not a grant an operator can hand out.
    # Consulting the authorizer first would let an allow-everything plugin
    # hand an agent the approval a human is accountable for, or another team's
    # work, and would record a denial the policy never actually made.
    denial_reason = _agent_structural_denial(
        principal, action_label, _manifest_team(manifest)
    )
    if denial_reason:
        allowed = False
    else:
        allowed = is_allowed(
            default_authorizer(),
            principal,
            action,
            resource_for(manifest, plan_name, story_key),
        )
    # The decision is final here, so record it once with the action label and
    # the outcome word only. The principal is deliberately not a label: it is
    # PII, and per-subject series would grow without bound. It stays in the
    # audit record and the denial warning.
    record_authz_decision(action_label, "allowed" if allowed else "denied")
    if allowed:
        if record_allowed:
            record_audit(
                plan_name,
                action=action_label,
                outcome="allowed",
                target={"plan": plan_name, "story": story_key or ""},
                detail={"principal": principal.subject},
            )
        return None
    _record_denial(
        action_label, principal.subject, plan_name, story_key, reason=denial_reason
    )
    record_audit(
        plan_name,
        action=action_label,
        outcome="denied",
        target={"plan": plan_name, "story": story_key or ""},
        detail={"principal": principal.subject},
    )
    logger.warning(
        "authorization denied action=%s principal=%s plan=%s story=%s",
        action_label,
        principal.subject,
        plan_name,
        story_key or "",
    )
    return {
        "ok": False,
        "forbidden": True,
        "action": action_label,
        "error": (
            f"not authorized: {action_label} on plan {plan_name!r} "
            f"(principal {principal.subject!r})"
        ),
    }


def would_authorize(
    action: Action | str,
    *,
    plan_name: str,
    manifest: dict,
) -> bool:
    """Return what :func:`authorize` would decide for the current principal.

    A read-only answer for a client that shows controls: it writes no audit
    record, no denial record, no metric and no log line on a plain denial, so
    asking never leaves a trace that the caller tried. It is advisory: an
    operation is still authorized when it is attempted. It follows the same
    order as :func:`authorize`, and any failure answers ``False``.
    """
    if not enforcement_enabled():
        return True
    action_label = action.value if isinstance(action, Action) else str(action)
    try:
        principal = current_principal()
        if _agent_structural_denial(principal, action_label, _manifest_team(manifest)):
            return False
        return (
            default_authorizer().allow(
                principal, action, resource_for(manifest, plan_name, None)
            )
            is True
        )
    except Exception:  # noqa: BLE001 - an advisory answer must fail closed, never raise
        logger.warning("authorization check failed for action=%s", action_label)
        return False


def refusal_for_host_config(action: Action | str, what: str) -> dict | None:
    """Return a refusal dict for a host-scoped write, or ``None``.

    A host-scoped write changes state that belongs to no single plan, so there
    is no plan to scope the decision to. It is decided against an empty
    resource, which ``LocalPolicy`` grants only to the local operator, and the
    decision is recorded in the host-scoped chain
    (``<PLAN_DIR>/.audit.host.jsonl``) because no plan chain can own it.
    ``what`` names the write in that record. ADR 0014 decision 3 refuses
    ``config:write`` for an agent principal here, before the authorizer, exactly
    as ``authorize`` does for a plan-scoped action.

    Callers: ``set_role_default`` (rewrites ``model_registry.json``, the
    default model for every role on this host) and ``record_security_audit``
    (writes the per-repository audit record the periodic security-audit
    reminder trusts).
    """
    global _warned_disabled

    if not enforcement_enabled():
        if not _warned_disabled:
            _warned_disabled = True
            logger.warning(
                "%s disables policy enforcement; every action is allowed",
                ENFORCE_ENV,
            )
        return None

    label = action.value if isinstance(action, Action) else str(action)
    principal = current_principal()
    # ADR 0014 decision 3: an agent never writes configuration. This is the same
    # structural refusal ``authorize`` applies, needed here because the host-wide
    # writes below (role defaults, the security-audit record) are decided against
    # an empty resource and never pass through ``authorize``. Asking the
    # authorizer first would let an allow-everything plugin grant it.
    agent_refusal = _agent_structural_denial(principal, label)
    allowed = not agent_refusal and is_allowed(
        default_authorizer(), principal, action, resource_for({}, "", None)
    )
    detail = {"what": what, "principal": principal.subject}
    if agent_refusal:
        detail["reason"] = agent_refusal
    try:
        append_host_audit(
            action=label,
            outcome="allowed" if allowed else "denied",
            detail=detail,
        )
    except OSError:
        logger.warning("host audit append failed for a %s decision", label)
    if allowed:
        return None
    logger.warning(
        "authorization denied action=%s principal=%s target=%s reason=%s",
        label,
        principal.subject,
        what,
        agent_refusal or "policy",
    )
    return {
        "ok": False,
        "forbidden": True,
        "action": label,
        "error": (
            f"not authorized: {label} for {what} "
            f"(principal {principal.subject!r})"
        ),
    }
