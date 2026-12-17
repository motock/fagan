"""The ``rule_proposer`` model role and its bounded single-shot call (ADR 0018).

Decision 8: the role resolves like every other role, and when nothing configures
it (registry, layer routing, ``PIPELINE_BACKEND_RULE_PROPOSER``) it takes the
``review`` role's resolution, so the proposer never silently uses the
overlord's model.

Decision 9: each call has a fixed input bound and a fixed output bound. The
output bound is passed to the backend as ``max_tokens``; the answer is also cut
to ``ANSWER_CHAR_LIMIT`` so a backend that ignores ``max_tokens`` cannot flood
the parser. The call is metered like any other role's call, attributed to the
plan and story the caller names.

Failures propagate: the batch that calls this fails closed.
"""

from __future__ import annotations

import os

from app import backend, role_registry
from app.role_registry import RoleResolution
from pipeline.config import DEFAULT_MODEL
from pipeline.persona import _persona_default_model
from pipeline.role_routing_scope import layer_routing_for_plan, layer_routing_kwargs
from pipeline.usage_record import usage_scope

RULE_PROPOSER_ROLE = "rule_proposer"
OUTPUT_TOKEN_LIMIT = 1000
INPUT_CHAR_LIMIT = 60000
ANSWER_CHAR_LIMIT = 16000


class RuleProposerInputTooLarge(ValueError):
    """The system and prompt together exceed INPUT_CHAR_LIMIT; nothing was sent."""


def _review_fallback_model() -> str:
    return _persona_default_model("code-reviewer") or DEFAULT_MODEL


def _rule_proposer_configured(registry: dict, layer_routing: dict) -> bool:
    """True when any source names a provider or model for the rule_proposer role."""
    layer_cfg = (layer_routing or {}).get(RULE_PROPOSER_ROLE, {})
    registry_cfg = registry.get("roles", {}).get(RULE_PROPOSER_ROLE, {})
    env_provider = os.environ.get(f"PIPELINE_BACKEND_{RULE_PROPOSER_ROLE.upper()}", "")
    return bool(
        layer_cfg.get("provider")
        or layer_cfg.get("model")
        or registry_cfg.get("provider")
        or registry_cfg.get("model")
        or env_provider.strip()
    )


def resolve_rule_proposer(plan_name: str) -> RoleResolution:
    """Resolve the rule_proposer role for ``plan_name``, falling back to review."""
    registry = role_registry.load_registry()
    layer_routing = layer_routing_for_plan(plan_name)
    role = (
        RULE_PROPOSER_ROLE
        if _rule_proposer_configured(registry, layer_routing)
        else "review"
    )
    return role_registry.resolve_role(
        role,
        registry=registry,
        model_fallback=_review_fallback_model,
        **layer_routing_kwargs(layer_routing),
    )


def call_rule_proposer(
    *, system: str, prompt: str, plan_name: str, story_key: str
) -> tuple[str, str]:
    """Run one bounded rule_proposer call; return ``(answer, model)``.

    ``plan_name`` and ``story_key`` are the plan and story of the newest evidence
    signal in the batch, so the call's usage is attributed to them.
    """
    if len(system) + len(prompt) > INPUT_CHAR_LIMIT:
        raise RuleProposerInputTooLarge(
            f"rule proposer input exceeds {INPUT_CHAR_LIMIT} characters"
        )
    resolution = resolve_rule_proposer(plan_name)
    with usage_scope(plan_name, story_key):
        answer = backend.get_backend(RULE_PROPOSER_ROLE, name=resolution.provider).complete(
            prompt=prompt,
            system=system,
            model=resolution.model,
            max_tokens=OUTPUT_TOKEN_LIMIT,
        )
    return answer[:ANSWER_CHAR_LIMIT], resolution.model
