"""TDD tests for the rule_proposer model role (ADR 0018 decisions 8 and 9).

Covers: the role's membership in PIPELINE_ROLES, its resolution (own config,
then the review role as fallback), the bounded single-shot call helper
(input bound, output token bound, answer truncation, metering), and the
versioned prompt constants.

No network and no real model call: ``app.backend.get_backend`` is replaced by
a fake backend object, and the usage sidecar is redirected to ``tmp_path``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

import pipeline.persistence

# pipeline.server is imported first: the pipeline package has a pre-existing
# import cycle that this import order settles (see test_usage_record.py).
import pipeline.server  # import-order cycle breaker
from app import backend as backend_mod
from app import role_registry
from pipeline import config_provenance as cp
from pipeline import rule_proposal_model as rpm
from pipeline import rule_proposal_prompts as prompts
from pipeline import usage_record
from pipeline.context_sources import _PREAMBLE as CONTEXT_PREAMBLE

PLAN = "demo-plan"
STORY = "story-1"
MODEL_REVIEW = "review-model-friendly"


class _FakeBackend:
    """Records the call and returns a canned answer; no network."""

    def __init__(self, answer: str = "ok") -> None:
        self.answer = answer
        self.calls: list[dict] = []

    def complete(self, prompt, *, system, model, max_tokens=None, **_kwargs):
        self.calls.append(
            {"prompt": prompt, "system": system, "model": model, "max_tokens": max_tokens}
        )
        # A real driver records usage under the bound scope; mirror that here
        # so the metering test observes the attribution the helper set up.
        usage_record.record_usage(
            role=rpm.RULE_PROPOSER_ROLE,
            backend="fake",
            model=model,
            input_tokens=3,
            output_tokens=5,
        )
        return self.answer


@pytest.fixture
def plan_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(pipeline.persistence, "PLAN_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def fake_backend(monkeypatch: pytest.MonkeyPatch) -> _FakeBackend:
    fake = _FakeBackend()
    seen: dict[str, str | None] = {}

    def _get_backend(role=None, *, name=None):
        seen["role"] = role
        seen["name"] = name
        return fake

    monkeypatch.setattr(backend_mod, "get_backend", _get_backend)
    fake.seen = seen  # type: ignore[attr-defined]
    return fake


@pytest.fixture
def no_role_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("PIPELINE_BACKEND_RULE_PROPOSER", "PIPELINE_BACKEND_REVIEW"):
        monkeypatch.delenv(var, raising=False)


def _registry(roles: dict) -> dict:
    return {
        "providers": {
            "claude": {"models": {"sonnet": {"tag": "claude-sonnet-x"}}},
            "ollama": {"models": {"qwen-small": {"tag": "qwen:7b"}}},
        },
        "roles": roles,
    }


# ---------------------------------------------------------------------------
# 1. Role membership
# ---------------------------------------------------------------------------
def test_rule_proposer_is_a_pipeline_role() -> None:
    assert "rule_proposer" in cp.PIPELINE_ROLES


def test_rule_proposer_sits_immediately_before_chat() -> None:
    index = cp.PIPELINE_ROLES.index("rule_proposer")
    assert cp.PIPELINE_ROLES[index + 1] == "chat"


# ---------------------------------------------------------------------------
# 2. Resolution: own config first, review role as the fallback
# ---------------------------------------------------------------------------
def test_registry_entry_for_rule_proposer_is_used(monkeypatch, no_role_env) -> None:
    registry = _registry(
        {
            "rule_proposer": {"provider": "ollama", "model": "qwen-small"},
            "review": {"provider": "claude", "model": "sonnet"},
        }
    )
    monkeypatch.setattr(role_registry, "load_registry", lambda *a, **k: registry)

    resolution = rpm.resolve_rule_proposer(PLAN)

    assert (resolution.provider, resolution.model) == ("ollama", "qwen:7b")


def test_review_resolution_is_used_when_rule_proposer_unconfigured(
    monkeypatch, no_role_env
) -> None:
    registry = _registry({"review": {"provider": "ollama", "model": "qwen-small"}})
    monkeypatch.setattr(role_registry, "load_registry", lambda *a, **k: registry)

    resolution = rpm.resolve_rule_proposer(PLAN)

    assert (resolution.provider, resolution.model) == ("ollama", "qwen:7b")


def test_env_var_configures_rule_proposer_provider(monkeypatch, no_role_env) -> None:
    registry = _registry({"review": {"provider": "claude", "model": "sonnet"}})
    monkeypatch.setattr(role_registry, "load_registry", lambda *a, **k: registry)
    monkeypatch.setenv("PIPELINE_BACKEND_RULE_PROPOSER", "claude")

    resolution = rpm.resolve_rule_proposer(PLAN)

    # The env var picks the provider; the registry's review model belongs to
    # the review role, so the model comes from the caller's own fallback.
    assert resolution.provider == "claude"
    assert resolution.model == rpm._review_fallback_model()


def test_neither_configured_uses_the_same_fallback_as_review(
    monkeypatch, no_role_env
) -> None:
    registry = _registry({})
    monkeypatch.setattr(role_registry, "load_registry", lambda *a, **k: registry)

    proposer = rpm.resolve_rule_proposer(PLAN)
    review = role_registry.resolve_role(
        "review",
        registry=registry,
        model_fallback=rpm._review_fallback_model,
    )

    assert proposer == review
    assert proposer.provider == "claude"
    assert proposer.model


# ---------------------------------------------------------------------------
# 3. The bounded call helper
# ---------------------------------------------------------------------------
def test_call_passes_system_prompt_and_output_bound(
    monkeypatch, no_role_env, fake_backend, plan_dir
) -> None:
    monkeypatch.setattr(rpm, "resolve_rule_proposer", lambda plan: _Res("claude", "m1"))

    answer, model = rpm.call_rule_proposer(
        system="SYS", prompt="PROMPT", plan_name=PLAN, story_key=STORY
    )

    assert (answer, model) == ("ok", "m1")
    assert fake_backend.seen == {"role": "rule_proposer", "name": "claude"}
    assert fake_backend.calls == [
        {"prompt": "PROMPT", "system": "SYS", "model": "m1", "max_tokens": 1000}
    ]


class _Res:
    def __init__(self, provider: str, model: str) -> None:
        self.provider = provider
        self.model = model


def test_input_over_the_character_limit_is_refused_before_any_call(
    monkeypatch, fake_backend, plan_dir
) -> None:
    monkeypatch.setattr(rpm, "resolve_rule_proposer", lambda plan: _Res("claude", "m1"))
    too_big = "x" * (rpm.INPUT_CHAR_LIMIT + 1)

    with pytest.raises(rpm.RuleProposerInputTooLarge):
        rpm.call_rule_proposer(
            system="", prompt=too_big, plan_name=PLAN, story_key=STORY
        )

    assert fake_backend.calls == []


def test_input_exactly_at_the_character_limit_is_accepted(
    monkeypatch, fake_backend, plan_dir
) -> None:
    monkeypatch.setattr(rpm, "resolve_rule_proposer", lambda plan: _Res("claude", "m1"))
    system = "s" * 10
    prompt = "p" * (rpm.INPUT_CHAR_LIMIT - len(system))

    rpm.call_rule_proposer(system=system, prompt=prompt, plan_name=PLAN, story_key=STORY)

    assert len(fake_backend.calls) == 1


def test_system_and_prompt_lengths_count_together_toward_the_limit(
    monkeypatch, fake_backend, plan_dir
) -> None:
    monkeypatch.setattr(rpm, "resolve_rule_proposer", lambda plan: _Res("claude", "m1"))

    with pytest.raises(rpm.RuleProposerInputTooLarge):
        rpm.call_rule_proposer(
            system="s" * (rpm.INPUT_CHAR_LIMIT // 2 + 1),
            prompt="p" * (rpm.INPUT_CHAR_LIMIT // 2 + 1),
            plan_name=PLAN,
            story_key=STORY,
        )

    assert fake_backend.calls == []


def test_oversized_answer_is_truncated_to_the_answer_limit(
    monkeypatch, fake_backend, plan_dir
) -> None:
    monkeypatch.setattr(rpm, "resolve_rule_proposer", lambda plan: _Res("claude", "m1"))
    fake_backend.answer = "a" * 50000

    answer, _ = rpm.call_rule_proposer(
        system="", prompt="p", plan_name=PLAN, story_key=STORY
    )

    assert len(answer) == 16000
    assert answer == "a" * 16000


def test_call_is_metered_to_the_given_plan_and_story(
    monkeypatch, fake_backend, plan_dir
) -> None:
    monkeypatch.setattr(rpm, "resolve_rule_proposer", lambda plan: _Res("claude", "m1"))

    rpm.call_rule_proposer(system="", prompt="p", plan_name=PLAN, story_key=STORY)

    records = [
        json.loads(line)
        for line in (plan_dir / f"{PLAN}.usage.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert len(records) == 1
    assert records[0]["plan"] == PLAN
    assert records[0]["story_key"] == STORY
    assert records[0]["role"] == "rule_proposer"


def test_backend_failure_propagates_to_the_caller(
    monkeypatch, plan_dir
) -> None:
    class _Boom:
        def complete(self, prompt, *, system, model, max_tokens=None, **_kw):
            raise RuntimeError("provider down")

    monkeypatch.setattr(rpm, "resolve_rule_proposer", lambda plan: _Res("claude", "m1"))
    monkeypatch.setattr(backend_mod, "get_backend", lambda role=None, *, name=None: _Boom())

    with pytest.raises(RuntimeError, match="provider down"):
        rpm.call_rule_proposer(system="", prompt="p", plan_name=PLAN, story_key=STORY)


# ---------------------------------------------------------------------------
# 4. Versioned prompts
# ---------------------------------------------------------------------------
def test_prompt_versions_are_pinned() -> None:
    assert prompts.ASSIGN_PROMPT_VERSION == "assign-v1"
    assert prompts.DRAFT_PROMPT_VERSION == "draft-v1"


@pytest.mark.parametrize("name", ["ASSIGN_SYSTEM", "DRAFT_SYSTEM"])
def test_prompt_sha256_is_stable_and_matches_the_text(name: str) -> None:
    text = getattr(prompts, name)
    expected = hashlib.sha256(text.encode()).hexdigest()

    assert prompts.prompt_sha256(text) == expected
    assert prompts.prompt_sha256(getattr(prompts, name)) == expected


def test_assign_and_draft_prompts_differ() -> None:
    assert prompts.prompt_sha256(prompts.ASSIGN_SYSTEM) != prompts.prompt_sha256(
        prompts.DRAFT_SYSTEM
    )


def test_data_preamble_reuses_the_context_sources_wording() -> None:
    assert prompts.DATA_PREAMBLE == CONTEXT_PREAMBLE


def test_assign_prompt_states_the_closed_output_contract() -> None:
    for token in ('"assignments"', "signal_id", "lesson_id", "new_lesson", "covered", "none"):
        assert token in prompts.ASSIGN_SYSTEM


def test_draft_prompt_states_the_closed_output_contract() -> None:
    for token in ('"rule_text"', '"target_file"', '"no_rule"', "400"):
        assert token in prompts.DRAFT_SYSTEM


def test_draft_prompt_shows_evidence_as_a_json_list() -> None:
    assert '"evidence": ["<signal_id>", ...]' in prompts.DRAFT_SYSTEM
    assert '"evidence": "' not in prompts.DRAFT_SYSTEM


def test_draft_prompt_limits_evidence_to_signal_ids_from_the_input() -> None:
    assert "copied exactly from the input" in prompts.DRAFT_SYSTEM
    assert "no other id" in prompts.DRAFT_SYSTEM


def test_draft_prompt_states_the_300_character_rationale_limit() -> None:
    assert "rationale is at most 300 characters" in prompts.DRAFT_SYSTEM


def test_draft_prompt_requires_one_category_from_the_closed_list() -> None:
    assert "exactly one value from the closed category list" in prompts.DRAFT_SYSTEM


def test_draft_prompt_limits_target_file_to_a_policy_name_or_a_md_file() -> None:
    assert "name of one of the policy files in the input" in prompts.DRAFT_SYSTEM
    assert "lowercase letters, digits" in prompts.DRAFT_SYSTEM
    assert '".md"' in prompts.DRAFT_SYSTEM
