"""TDD tests: usage records are labelled with the real provider and priced.

Calls made through ``OllamaDriver`` (which also carries ``openai``, ``gateway``,
``lmstudio``, ``mlx`` and ``litellm``) used to record ``backend="ollama"`` with
``cost_usd=None`` regardless of the provider that served them, so spend on the
``openai`` provider was invisible to any spend limit. These tests pin that:

1. A call through a non-Ollama provider records that provider's name as the
   backend, with the cost computed from the registry's declared prices.
2. An Ollama call with no declared prices records exactly today's row.
3. The review loop and the review sidecar carry the same backend and cost.

Every test stubs the registry through ``PIPELINE_MODEL_REGISTRY_PATH`` and the
plan directory through ``pipeline.persistence.PLAN_DIR``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import pipeline.persistence
import pipeline.server  # must precede other pipeline imports: pre-existing import cycle
from app import backend as b
from pipeline import usage_record

_PLAN = "plan-priced"
_STORY = "story-priced"


@pytest.fixture(autouse=True)
def _use_real_ollama_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    # tests/unit/conftest.py swaps OllamaDriver.complete for a no-op in modules
    # outside its allowlist; these tests measure the real accounting path.
    monkeypatch.setattr(b.OllamaDriver, "complete", _REAL_COMPLETE)


_REAL_COMPLETE = b.OllamaDriver.complete


@pytest.fixture
def plan_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(pipeline.persistence, "PLAN_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Write a fixture registry and point the pipeline at it; return a setter."""

    def _set(providers: dict) -> None:
        path = tmp_path / "model_registry.json"
        path.write_text(json.dumps({"providers": providers}))
        monkeypatch.setenv("PIPELINE_MODEL_REGISTRY_PATH", str(path))

    return _set


def _priced_openai(registry) -> None:
    registry(
        {
            "openai": {
                "models": {
                    "gpt5-mini": {
                        "tag": "openai/gpt-5-mini",
                        "input_usd_per_mtok": 2.0,
                        "output_usd_per_mtok": 10.0,
                    }
                }
            }
        }
    )


def _lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _usage_rows(plan_dir: Path) -> list[dict]:
    return _lines(plan_dir / f"{_PLAN}.usage.jsonl")


def test_openai_envelope_records_openai_backend_and_priced_cost(
    plan_dir: Path, registry
) -> None:
    _priced_openai(registry)
    envelope = {
        "prompt_eval_count": 1_000_000,
        "eval_count": 500_000,
        "total_duration": 0,
    }

    with usage_record.usage_scope(_PLAN, _STORY, attempt=1):
        usage_record.record_ollama_envelope(
            envelope, model="openai/gpt-5-mini", role="dispatch", provider="openai"
        )

    rows = _usage_rows(plan_dir)
    assert len(rows) == 1
    assert rows[0]["backend"] == "openai"
    assert rows[0]["cost_usd"] == pytest.approx(7.0)


def test_ollama_envelope_without_declared_prices_keeps_todays_record(
    plan_dir: Path, registry
) -> None:
    registry({})
    envelope = {"prompt_eval_count": 7, "eval_count": 3, "total_duration": 2_000_000}

    with usage_record.usage_scope(_PLAN, _STORY, attempt=1):
        usage_record.record_ollama_envelope(
            envelope, model="qwen2.5:7b", role="dispatch", provider="ollama"
        )

    rows = _usage_rows(plan_dir)
    assert len(rows) == 1
    row = rows[0]
    row.pop("ts")
    assert row == {
        "plan": _PLAN,
        "story_key": _STORY,
        "attempt": 1,
        "correlation_id": None,
        "role": "dispatch",
        "backend": "ollama",
        "model": "qwen2.5:7b",
        "served_model": None,
        "input_tokens": 7,
        "output_tokens": 3,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "cost_usd": None,
        "duration_ms": 2.0,
    }


def test_review_loop_records_the_driver_provider_as_backend(
    plan_dir: Path, registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _priced_openai(registry)
    monkeypatch.setenv("PIPELINE_LOCAL_ENDPOINT", "http://localhost:1")
    driver = b.OllamaDriver(provider_name="openai")
    final_turn = {
        "message": {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "function": {
                        "name": "submit_review",
                        "arguments": {"verdict": "APPROVE", "summary": "clean"},
                    }
                }
            ],
        },
        "prompt_eval_count": 1_000_000,
        "eval_count": 500_000,
        "total_duration": 0,
    }
    monkeypatch.setattr(driver, "_chat", lambda messages, model, tools=None: final_turn)

    with usage_record.usage_scope(_PLAN, _STORY, attempt=1):
        driver.complete(
            "review the branch",
            system="reviewer body",
            model="openai/gpt-5-mini",
            allowed_tools="Bash,Read",
            cwd=str(tmp_path),
        )

    rows = _usage_rows(plan_dir)
    assert rows, "the review turn must append a usage row"
    assert {row["backend"] for row in rows} == {"openai"}
    assert rows[-1]["cost_usd"] == pytest.approx(7.0)


def test_review_sidecar_carries_the_provider_backend_and_priced_total(
    tmp_path: Path, registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    _priced_openai(registry)
    monkeypatch.setenv("PIPELINE_LOCAL_ENDPOINT", "http://localhost:1")
    driver = b.OllamaDriver(provider_name="openai")

    driver.record_token_usage(
        {
            "input_tokens": 1_000_000,
            "output_tokens": 500_000,
            "duration_ns": 2_000_000,
            "model": "openai/gpt-5-mini",
        },
        cell_dir=str(tmp_path),
        role="review",
        step=1,
    )

    rows = _lines(tmp_path / "review_token_costs.jsonl")
    assert len(rows) == 1
    assert rows[0]["backend"] == "openai"
    assert rows[0]["total_cost_usd"] == pytest.approx(7.0)
