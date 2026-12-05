"""Tests for operator-declared OpenAI-compatible providers in
model_registry.json: a providers.<name> entry with kind
"openai_compatible" and an https base_url.

Covers: load_registry's validation (accept and refuse), the
openai_compatible_providers() helper, and role routing to a declared
provider's model. The base URL check here is syntax only; the public
address check happens at call time.
"""
import json

import pytest

from app import inference_providers
from app import role_registry as rr

BUILT_IN_PROVIDERS = sorted(inference_providers._PROVIDERS)
SECRET = "sk-or-test-secret-value"


def _write(tmp_path, providers, roles=None):
    path = tmp_path / "model_registry.json"
    data = {"providers": providers}
    if roles is not None:
        data["roles"] = roles
    path.write_text(json.dumps(data))
    return path


def _entry(base_url="https://openrouter.ai/api/v1", **extra):
    return {"kind": "openai_compatible", "base_url": base_url, **extra}


# ---------- accepted declarations ----------
def test_valid_compatible_provider_loads_and_helper_returns_it(tmp_path):
    path = _write(tmp_path, {
        "openrouter": _entry(display_name="OpenRouter"),
    })
    data = rr.load_registry(path)
    assert data["providers"]["openrouter"]["kind"] == "openai_compatible"
    assert rr.openai_compatible_providers(data) == {
        "openrouter": {
            "base_url": "https://openrouter.ai/api/v1",
            "display_name": "OpenRouter",
        },
    }


def test_helper_display_name_defaults_to_provider_name(tmp_path):
    path = _write(tmp_path, {"openrouter": _entry()})
    assert rr.openai_compatible_providers(rr.load_registry(path)) == {
        "openrouter": {
            "base_url": "https://openrouter.ai/api/v1",
            "display_name": "openrouter",
        },
    }


def test_base_url_with_path_prefix_is_accepted(tmp_path):
    path = _write(tmp_path, {"openrouter": _entry("https://openrouter.ai/api/v1")})
    assert rr.load_registry(path)["providers"]["openrouter"]["base_url"] == (
        "https://openrouter.ai/api/v1"
    )


def test_base_url_with_explicit_443_port_is_accepted(tmp_path):
    path = _write(tmp_path, {"openrouter": _entry("https://openrouter.ai:443/api/v1")})
    assert rr.load_registry(path)["providers"]["openrouter"]["kind"] == "openai_compatible"


@pytest.mark.parametrize("name", ["ab", "openrouter_2", "a" * 31])
def test_provider_name_at_pattern_boundaries_is_accepted(tmp_path, name):
    path = _write(tmp_path, {name: _entry()})
    assert name in rr.openai_compatible_providers(rr.load_registry(path))


def test_entry_without_kind_loads_byte_identical(tmp_path):
    raw = {
        "providers": {
            "claude": {"models": {"opus": {"tag": "opus"}}},
            "mlx": {"models": {"qwen": {"tag": "some/path"}}},
        },
        "roles": {"review": {"provider": "mlx", "model": "qwen"}},
    }
    path = tmp_path / "model_registry.json"
    path.write_text(json.dumps(raw))
    assert rr.load_registry(path) == raw


def test_role_routed_to_compatible_provider_model_validates(tmp_path):
    path = _write(
        tmp_path,
        {
            "openrouter": {
                "kind": "openai_compatible",
                "base_url": "https://openrouter.ai/api/v1",
                "models": {"gpt-mini": {"tag": "openai/gpt-5-mini"}},
            },
        },
        roles={"review": {"provider": "openrouter", "model": "gpt-mini"}},
    )
    resolution = rr.resolve_role("review", registry=rr.load_registry(path))
    assert (resolution.provider, resolution.model) == ("openrouter", "openai/gpt-5-mini")


def test_helper_on_empty_registry_returns_empty_dict():
    assert rr.openai_compatible_providers({}) == {}


# ---------- refused declarations: provider name ----------
@pytest.mark.parametrize(
    "name",
    [
        "a",                # one character: pattern needs two or more
        "a" * 32,           # over the 31-character maximum
        "OpenRouter",       # capital letter
        "1openrouter",      # leading digit
        "open-router",      # hyphen is not allowed
    ],
)
def test_invalid_provider_name_is_refused_naming_the_key(tmp_path, name):
    path = _write(tmp_path, {name: _entry()})
    with pytest.raises(rr.RoleRegistryError, match=f"providers.{name}"):
        rr.load_registry(path)


@pytest.mark.parametrize("name", BUILT_IN_PROVIDERS)
def test_built_in_provider_name_is_refused(tmp_path, name):
    path = _write(tmp_path, {name: _entry()})
    with pytest.raises(rr.RoleRegistryError, match=f"providers.{name}"):
        rr.load_registry(path)


# ---------- refused declarations: base_url ----------
@pytest.mark.parametrize(
    "base_url",
    [
        "http://openrouter.ai/api/v1",                 # plain http
        "https://openrouter.ai:8443/api/v1",           # port other than 443
        "https://openrouter.ai/api/v1/",               # trailing slash
        "https://openrouter.ai/api/v1?key=1",          # query
        "https://openrouter.ai/api/v1#frag",           # fragment
        f"https://user:{SECRET}@openrouter.ai/api/v1", # userinfo
        "https://openrouter.ai/api v1",                # whitespace
        "https:///api/v1",                             # empty host
        "https://openrouter.ai/" + "a" * 179,          # 201 characters
    ],
    ids=[
        "http-scheme", "port-8443", "trailing-slash", "query", "fragment",
        "userinfo", "whitespace", "empty-host", "over-200-chars",
    ],
)
def test_invalid_base_url_is_refused_without_echoing_it(tmp_path, base_url):
    path = _write(tmp_path, {"openrouter": _entry(base_url)})
    with pytest.raises(rr.RoleRegistryError) as excinfo:
        rr.load_registry(path)
    message = str(excinfo.value)
    assert "providers.openrouter.base_url" in message
    assert base_url not in message
    assert SECRET not in message


def test_missing_base_url_is_refused_naming_the_key(tmp_path):
    path = _write(tmp_path, {"openrouter": {"kind": "openai_compatible"}})
    with pytest.raises(rr.RoleRegistryError, match="providers.openrouter.base_url"):
        rr.load_registry(path)


def test_non_string_base_url_is_refused_naming_the_key(tmp_path):
    path = _write(tmp_path, {"openrouter": _entry(443)})
    with pytest.raises(rr.RoleRegistryError, match="providers.openrouter.base_url"):
        rr.load_registry(path)


# ---------- refused declarations: kind and display_name ----------
def test_unknown_kind_value_is_refused_without_echoing_it(tmp_path):
    path = _write(tmp_path, {"openrouter": {
        "kind": "anthropic_messages",
        "base_url": "https://openrouter.ai/api/v1",
    }})
    with pytest.raises(rr.RoleRegistryError) as excinfo:
        rr.load_registry(path)
    assert "providers.openrouter.kind" in str(excinfo.value)
    assert "anthropic_messages" not in str(excinfo.value)


def test_display_name_over_40_characters_is_refused_without_echoing_it(tmp_path):
    long_name = "x" * 41
    path = _write(tmp_path, {"openrouter": _entry(display_name=long_name)})
    with pytest.raises(rr.RoleRegistryError) as excinfo:
        rr.load_registry(path)
    assert "providers.openrouter.display_name" in str(excinfo.value)
    assert long_name not in str(excinfo.value)


def test_display_name_with_control_character_is_refused(tmp_path):
    path = _write(tmp_path, {"openrouter": _entry(display_name="Open\nRouter")})
    with pytest.raises(rr.RoleRegistryError, match="providers.openrouter.display_name"):
        rr.load_registry(path)


def test_empty_display_name_is_refused(tmp_path):
    path = _write(tmp_path, {"openrouter": _entry(display_name="")})
    with pytest.raises(rr.RoleRegistryError, match="providers.openrouter.display_name"):
        rr.load_registry(path)
