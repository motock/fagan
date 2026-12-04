"""TDD tests for operator-declared token prices (``pipeline.usage_record.priced_cost``).

Prices are operator configuration: each model in ``model_registry.json`` may
declare ``input_usd_per_mtok`` and ``output_usd_per_mtok`` (US dollars per
million tokens). The cost is computed here, by the control plane, from the
registry alone. Every test stubs the registry with a fixture file through
``PIPELINE_MODEL_REGISTRY_PATH``; none of them reads the repository's own
registry, so a price change there can never break them.

Invariants pinned:

1. Both prices present -> the cost is the tokens' price-weighted sum.
2. Any missing price, unknown provider/model, or ambiguous tag -> ``None``
   (unknown), never ``0.0`` (which would claim the call was free).
3. A price of ``0`` is a declared free model, so its cost is ``0.0``.
4. A price that is not a finite number >= 0 is a registry validation error
   naming the provider and model.
5. Negative or non-numeric token counts -> ``None``.
6. The shipped registry files declare no prices.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import role_registry
from pipeline import usage_record

_PROVIDER = "openai"
_MODEL_TAG = "openai/gpt-5-mini"


def _entry(**prices: object) -> dict:
    return {"tag": _MODEL_TAG, **prices}


def _write_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, providers: dict
) -> Path:
    path = tmp_path / "model_registry.json"
    path.write_text(json.dumps({"providers": providers}))
    monkeypatch.setenv("PIPELINE_MODEL_REGISTRY_PATH", str(path))
    return path


def _priced_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **prices: object
) -> None:
    _write_registry(
        tmp_path,
        monkeypatch,
        {_PROVIDER: {"models": {"gpt5-mini": _entry(**prices)}}},
    )


def test_priced_cost_weights_each_token_side_by_its_price_per_million(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _priced_registry(
        tmp_path, monkeypatch, input_usd_per_mtok=2.0, output_usd_per_mtok=10.0
    )

    cost = usage_record.priced_cost(_PROVIDER, _MODEL_TAG, 1_000_000, 500_000)

    assert cost == pytest.approx(7.0)


def test_priced_cost_is_zero_for_zero_tokens_when_both_prices_are_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _priced_registry(
        tmp_path, monkeypatch, input_usd_per_mtok=2.0, output_usd_per_mtok=10.0
    )

    assert usage_record.priced_cost(_PROVIDER, _MODEL_TAG, 0, 0) == 0.0


def test_priced_cost_is_none_when_only_the_input_price_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _priced_registry(tmp_path, monkeypatch, input_usd_per_mtok=2.0)

    assert usage_record.priced_cost(_PROVIDER, _MODEL_TAG, 1000, 1000) is None


def test_priced_cost_is_none_when_only_the_output_price_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _priced_registry(tmp_path, monkeypatch, output_usd_per_mtok=10.0)

    assert usage_record.priced_cost(_PROVIDER, _MODEL_TAG, 1000, 1000) is None


def test_priced_cost_is_none_when_neither_price_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _priced_registry(tmp_path, monkeypatch)

    assert usage_record.priced_cost(_PROVIDER, _MODEL_TAG, 1000, 1000) is None


def test_priced_cost_is_none_for_a_model_the_registry_does_not_declare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _priced_registry(
        tmp_path, monkeypatch, input_usd_per_mtok=2.0, output_usd_per_mtok=10.0
    )

    assert (
        usage_record.priced_cost(_PROVIDER, "openai/gpt-unlisted", 1000, 1000) is None
    )


def test_priced_cost_is_none_for_a_provider_the_registry_does_not_declare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _priced_registry(
        tmp_path, monkeypatch, input_usd_per_mtok=2.0, output_usd_per_mtok=10.0
    )

    assert usage_record.priced_cost("gateway", _MODEL_TAG, 1000, 1000) is None


def test_priced_cost_is_zero_when_an_operator_declares_a_free_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _priced_registry(tmp_path, monkeypatch, input_usd_per_mtok=0, output_usd_per_mtok=0)

    assert usage_record.priced_cost(_PROVIDER, _MODEL_TAG, 1000, 1000) == 0.0


def test_priced_cost_is_none_when_the_tag_is_declared_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two entries sharing a tag have no single price for that call: unknown.
    _write_registry(
        tmp_path,
        monkeypatch,
        {
            _PROVIDER: {
                "models": {
                    "gpt5-mini": _entry(
                        input_usd_per_mtok=2.0, output_usd_per_mtok=10.0
                    ),
                    "gpt5-mini-copy": _entry(
                        input_usd_per_mtok=1.0, output_usd_per_mtok=1.0
                    ),
                }
            }
        },
    )

    assert usage_record.priced_cost(_PROVIDER, _MODEL_TAG, 1000, 1000) is None


def test_priced_cost_is_none_for_a_negative_token_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _priced_registry(
        tmp_path, monkeypatch, input_usd_per_mtok=2.0, output_usd_per_mtok=10.0
    )

    assert usage_record.priced_cost(_PROVIDER, _MODEL_TAG, -1, 1000) is None


def test_priced_cost_is_none_for_a_non_numeric_token_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _priced_registry(
        tmp_path, monkeypatch, input_usd_per_mtok=2.0, output_usd_per_mtok=10.0
    )

    assert usage_record.priced_cost(_PROVIDER, _MODEL_TAG, "1000", 1000) is None


def test_priced_cost_is_none_when_the_registry_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _priced_registry(
        tmp_path, monkeypatch, input_usd_per_mtok=-1.0, output_usd_per_mtok=10.0
    )

    assert usage_record.priced_cost(_PROVIDER, _MODEL_TAG, 1000, 1000) is None


# ---------- registry validation: a bad price is a loud error, never a silent zero ----------


def _load_with_price_text(tmp_path: Path, field: str, value_json: str) -> None:
    # The price is spliced in as raw JSON text, so NaN and Infinity reach the
    # parser as the literals an operator would actually write.
    template = {
        "providers": {
            "openai": {
                "models": {
                    "gpt5-mini": {
                        "tag": _MODEL_TAG,
                        "__price__": None,
                    }
                }
            }
        }
    }
    text = json.dumps(template).replace('"__price__": null', f'"{field}": {value_json}')
    path = tmp_path / "model_registry.json"
    path.write_text(text)
    role_registry.load_registry(path)


@pytest.mark.parametrize("field", ["input_usd_per_mtok", "output_usd_per_mtok"])
def test_registry_rejects_a_negative_price_naming_provider_and_model(
    tmp_path: Path, field: str
) -> None:
    with pytest.raises(role_registry.RoleRegistryError, match=r"openai.*gpt5-mini"):
        _load_with_price_text(tmp_path, field, "-1.0")


def test_registry_rejects_a_string_price_naming_provider_and_model(
    tmp_path: Path,
) -> None:
    with pytest.raises(role_registry.RoleRegistryError, match=r"openai.*gpt5-mini"):
        _load_with_price_text(tmp_path, "input_usd_per_mtok", '"2.0"')


def test_registry_rejects_a_nan_price_naming_provider_and_model(tmp_path: Path) -> None:
    with pytest.raises(role_registry.RoleRegistryError, match=r"openai.*gpt5-mini"):
        _load_with_price_text(tmp_path, "output_usd_per_mtok", "NaN")


def test_registry_rejects_an_infinite_price_naming_provider_and_model(
    tmp_path: Path,
) -> None:
    with pytest.raises(role_registry.RoleRegistryError, match=r"openai.*gpt5-mini"):
        _load_with_price_text(tmp_path, "output_usd_per_mtok", "Infinity")


# ---------- the shipped registry carries no prices ----------


def test_shipped_registry_files_declare_no_price_fields() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    shipped = sorted(repo_root.glob("model_registry*.json"))
    assert shipped, "expected the shipped model_registry.json at the repo root"
    for path in shipped:
        text = path.read_text()
        assert "usd_per_mtok" not in text, f"{path.name} must not ship prices"
