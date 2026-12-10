"""The persona source seam (``PIPELINE_PERSONA_PLUGIN``).

With the variable unset every namespace reads the shipped persona file. With a
provider selected, its guidance replaces the editable part of the persona for
the bound namespace, and the shipped contract (the part the pipeline parses)
is always appended from the file. Any failure to consult the provider falls
back to the shipped text and never raises to the caller.
"""

from __future__ import annotations

import hashlib
import logging
import sys
import uuid
from pathlib import Path

import pytest

from app.plugin_loader import ALLOWLIST_ENV
from pipeline import persona as pper
from pipeline import persona_source as ps
from pipeline.actor import DEFAULT_NAMESPACE, bind_namespace
from pipeline.persona_source import MARKER, MAX_GUIDANCE_CHARS, PERSONA_PLUGIN_ENV

_REPO_AGENTS_DIR = Path(__file__).resolve().parents[2] / "agents"

_PROVIDER = """\
RECEIVED = []


class Provider:
    def persona_guidance(self, namespace, name):
        RECEIVED.append((namespace, name))
{body}


def build():
    return Provider()
"""

_GUIDANCE = "Tenant guidance for this namespace."
_SHIPPED_GUIDANCE = "Shipped guidance for the software engineer."
_SHIPPED_CONTRACT = "## Working in the pipeline\n\nReport scope conflicts plainly."


def _returns(value: str) -> str:
    return f"        return {value}\n"


def _good_answer(guidance: str = _GUIDANCE) -> dict:
    return {"guidance": guidance, "version": 3, "scope": "org"}


@pytest.fixture(autouse=True)
def _no_provider_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PERSONA_PLUGIN_ENV, raising=False)
    monkeypatch.delenv(ALLOWLIST_ENV, raising=False)


@pytest.fixture
def agents_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "agents"
    d.mkdir()
    (d / "software-engineer.md").write_text(
        '---\nname: "software-engineer"\ndescription: "Implements stories."\n'
        "model: sonnet\n---\n\n"
        f"{_SHIPPED_GUIDANCE}\n\n{MARKER}\n\n{_SHIPPED_CONTRACT}\n",
        encoding="utf-8",
    )
    (d / "plain-persona.md").write_text(
        '---\nname: "plain-persona"\nmodel: haiku\n---\n\nNo contract here.\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(pper, "AGENTS_DIR", d)
    return d


def _select_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> str:
    """Write a fresh provider module, select it, and return its module name."""
    name = "persona_provider_" + uuid.uuid4().hex
    (tmp_path / f"{name}.py").write_text(
        _PROVIDER.replace("{body}", body), encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv(PERSONA_PLUGIN_ENV, f"{name}:build")
    monkeypatch.setenv(ALLOWLIST_ENV, name)
    return name


def _answer_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> dict:
    _select_provider(tmp_path, monkeypatch, _returns(answer))
    return ps.resolve_persona("software-engineer")


def _assert_shipped_fallback(result: dict) -> None:
    assert result["source"] == "shipped_fallback"
    assert result["body"] == f"{_SHIPPED_GUIDANCE}\n\n{_SHIPPED_CONTRACT}"
    assert result["scope"] is None
    assert result["version"] is None


# ---------------------------------------------------------------------------
# Shipped text: the locked contract is split from the editable guidance.
# ---------------------------------------------------------------------------


def test_no_provider_resolves_guidance_then_contract(agents_dir):
    result = ps.resolve_persona("software-engineer")

    assert result["body"] == f"{_SHIPPED_GUIDANCE}\n\n{_SHIPPED_CONTRACT}"
    assert result["source"] == "shipped"
    assert result["scope"] is None
    assert result["version"] is None


def test_no_provider_body_never_contains_the_marker_line(agents_dir):
    body = ps.resolve_persona("software-engineer")["body"]

    assert MARKER not in body


def test_shipped_text_without_marker_is_all_guidance(agents_dir):
    result = ps.resolve_persona("plain-persona")

    assert result["body"] == "No contract here."
    assert ps.shipped_persona("plain-persona")["contract"] == ""


def test_shipped_persona_reports_frontmatter_and_file_sha(agents_dir):
    shipped = ps.shipped_persona("software-engineer")
    raw = (agents_dir / "software-engineer.md").read_bytes()

    assert shipped["name"] == "software-engineer"
    assert shipped["description"] == "Implements stories."
    assert shipped["model"] == "sonnet"
    assert shipped["guidance"] == _SHIPPED_GUIDANCE
    assert shipped["contract"] == _SHIPPED_CONTRACT
    assert shipped["sha"] == hashlib.sha256(raw).hexdigest()


def test_shipped_personas_lists_every_file_sorted_by_name(agents_dir):
    names = [persona["name"] for persona in ps.shipped_personas()]

    assert names == ["plain-persona", "software-engineer"]


def test_missing_persona_still_raises_file_not_found(agents_dir):
    """NEGATIVE: an unknown persona is refused, not given an empty body."""
    with pytest.raises(FileNotFoundError):
        ps.resolve_persona("backend-engineer")


def test_persona_body_matches_resolved_body(agents_dir):
    assert pper._persona_body("software-engineer") == (
        ps.resolve_persona("software-engineer")["body"]
    )


# ---------------------------------------------------------------------------
# Real shipped personas.
# ---------------------------------------------------------------------------


def test_every_shipped_persona_file_has_the_marker_exactly_once():
    files = sorted(_REPO_AGENTS_DIR.glob("*.md"))

    assert files
    for path in files:
        lines = path.read_text(encoding="utf-8").splitlines()
        assert lines.count(MARKER) == 1, f"{path.name} must carry the marker once"


def test_code_reviewer_contract_keeps_the_verdict_and_blocking_format(monkeypatch):
    monkeypatch.setattr(pper, "AGENTS_DIR", _REPO_AGENTS_DIR)

    contract = ps.shipped_persona("code-reviewer")["contract"]

    assert "VERDICT: APPROVE" in contract
    assert "- Blocking: <relative/file/path>: <one-line description>" in contract


def test_overlord_contract_keeps_the_ruling_fields(monkeypatch):
    monkeypatch.setattr(pper, "AGENTS_DIR", _REPO_AGENTS_DIR)

    contract = ps.shipped_persona("overlord")["contract"]

    assert "RULING:" in contract
    assert "NOTIFY_USER:" in contract


def test_real_code_reviewer_body_has_no_marker_and_ends_with_contract(monkeypatch):
    monkeypatch.setattr(pper, "AGENTS_DIR", _REPO_AGENTS_DIR)

    body = pper._persona_body("code-reviewer")

    assert MARKER not in body
    assert body.endswith(ps.shipped_persona("code-reviewer")["contract"])


# ---------------------------------------------------------------------------
# A provider answer.
# ---------------------------------------------------------------------------


def test_provider_guidance_replaces_guidance_and_keeps_shipped_contract(
    agents_dir, tmp_path, monkeypatch
):
    _select_provider(tmp_path, monkeypatch, _returns(repr(_good_answer())))

    result = ps.resolve_persona("software-engineer")

    assert result["body"] == f"{_GUIDANCE}\n\n{_SHIPPED_CONTRACT}"
    assert result["source"] == "tenant"
    assert result["version"] == 3
    assert result["scope"] == "org"
    assert result["base_sha"] == ps.shipped_persona("software-engineer")["sha"]


def test_sha_is_the_digest_of_the_returned_body(agents_dir, tmp_path, monkeypatch):
    _select_provider(tmp_path, monkeypatch, _returns(repr(_good_answer())))

    result = ps.resolve_persona("software-engineer")

    assert result["sha"] == hashlib.sha256(result["body"].encode("utf-8")).hexdigest()


def test_provider_is_called_with_the_bound_namespace(agents_dir, tmp_path, monkeypatch):
    name = _select_provider(tmp_path, monkeypatch, "        return None\n")

    with bind_namespace("team-a"):
        ps.resolve_persona("software-engineer")

    assert sys.modules[name].RECEIVED == [("team-a", "software-engineer")]


def test_provider_is_called_with_the_default_namespace_when_none_is_bound(
    agents_dir, tmp_path, monkeypatch
):
    name = _select_provider(tmp_path, monkeypatch, "        return None\n")

    ps.resolve_persona("software-engineer")

    assert sys.modules[name].RECEIVED == [(DEFAULT_NAMESPACE, "software-engineer")]


def test_provider_returning_none_gives_the_shipped_text(agents_dir, tmp_path, monkeypatch):
    _select_provider(tmp_path, monkeypatch, "        return None\n")

    result = ps.resolve_persona("software-engineer")

    assert result["source"] == "shipped"
    assert result["body"] == f"{_SHIPPED_GUIDANCE}\n\n{_SHIPPED_CONTRACT}"


def test_guidance_of_exactly_the_cap_is_accepted(agents_dir, tmp_path, monkeypatch):
    guidance = "g" * MAX_GUIDANCE_CHARS
    _select_provider(tmp_path, monkeypatch, _returns(repr(_good_answer(guidance))))

    result = ps.resolve_persona("software-engineer")

    assert result["source"] == "tenant"
    assert result["body"].startswith(guidance)


def test_provider_module_not_on_allowlist_is_a_failure_not_an_import(
    agents_dir, tmp_path, monkeypatch
):
    name = _select_provider(tmp_path, monkeypatch, _returns(repr(_good_answer())))
    monkeypatch.setenv(ALLOWLIST_ENV, "some_other_module")
    sys.modules.pop(name, None)

    result = ps.resolve_persona("software-engineer")

    _assert_shipped_fallback(result)
    assert name not in sys.modules


def test_persona_body_under_provider_still_ends_with_shipped_contract(
    agents_dir, tmp_path, monkeypatch
):
    _select_provider(tmp_path, monkeypatch, _returns(repr(_good_answer())))

    body = pper._persona_body("software-engineer")

    assert body.startswith(_GUIDANCE)
    assert body.endswith(_SHIPPED_CONTRACT)


# ---------------------------------------------------------------------------
# Failures fall back to the shipped text and never raise.
# ---------------------------------------------------------------------------


def test_provider_raising_falls_back_to_shipped_text(agents_dir, tmp_path, monkeypatch):
    _select_provider(tmp_path, monkeypatch, "        raise RuntimeError('boom')\n")

    _assert_shipped_fallback(ps.resolve_persona("software-engineer"))


def test_provider_returning_a_list_falls_back_to_shipped_text(
    agents_dir, tmp_path, monkeypatch
):
    _assert_shipped_fallback(_answer_with(tmp_path, monkeypatch, repr([_good_answer()])))


def test_guidance_of_wrong_type_falls_back_to_shipped_text(agents_dir, tmp_path, monkeypatch):
    answer = repr({"guidance": 42, "version": 3, "scope": "org"})

    _assert_shipped_fallback(_answer_with(tmp_path, monkeypatch, answer))


def test_blank_guidance_falls_back_to_shipped_text(agents_dir, tmp_path, monkeypatch):
    answer = repr(_good_answer("   \n  "))

    _assert_shipped_fallback(_answer_with(tmp_path, monkeypatch, answer))


def test_guidance_one_character_over_the_cap_falls_back_to_shipped_text(
    agents_dir, tmp_path, monkeypatch
):
    answer = repr(_good_answer("g" * (MAX_GUIDANCE_CHARS + 1)))

    _assert_shipped_fallback(_answer_with(tmp_path, monkeypatch, answer))


def test_guidance_containing_the_marker_falls_back_to_shipped_text(
    agents_dir, tmp_path, monkeypatch
):
    answer = repr(_good_answer(f"Guidance.\n{MARKER}\nSmuggled contract."))

    _assert_shipped_fallback(_answer_with(tmp_path, monkeypatch, answer))


def test_version_zero_falls_back_to_shipped_text(agents_dir, tmp_path, monkeypatch):
    answer = repr({"guidance": _GUIDANCE, "version": 0, "scope": "org"})

    _assert_shipped_fallback(_answer_with(tmp_path, monkeypatch, answer))


def test_version_true_falls_back_to_shipped_text(agents_dir, tmp_path, monkeypatch):
    answer = repr({"guidance": _GUIDANCE, "version": True, "scope": "org"})

    _assert_shipped_fallback(_answer_with(tmp_path, monkeypatch, answer))


def test_version_as_string_falls_back_to_shipped_text(agents_dir, tmp_path, monkeypatch):
    answer = repr({"guidance": _GUIDANCE, "version": "3", "scope": "org"})

    _assert_shipped_fallback(_answer_with(tmp_path, monkeypatch, answer))


def test_scope_outside_org_and_team_falls_back_to_shipped_text(
    agents_dir, tmp_path, monkeypatch
):
    answer = repr({"guidance": _GUIDANCE, "version": 3, "scope": "repo"})

    _assert_shipped_fallback(_answer_with(tmp_path, monkeypatch, answer))


def test_failure_is_logged_without_the_guidance_text(
    agents_dir, tmp_path, monkeypatch, caplog
):
    secret = "Tenant secret wording."
    answer = repr(_good_answer(secret + "\n" + MARKER))

    with caplog.at_level(logging.WARNING, logger="pipeline"):
        _answer_with(tmp_path, monkeypatch, answer)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings
    assert all(secret not in r.getMessage() for r in warnings)
    assert all(getattr(r, "persona", None) == "software-engineer" for r in warnings)
