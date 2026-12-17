"""The rule-proposal sink seam (``PIPELINE_RULE_PROPOSAL_PLUGIN``, ADR 0018 decisions 7 and 9).

The sink loads only through the plugin allowlist and must provide ``deliver``.
A configured sink that fails to load is a broken marker, never "no sink". The
optional ``allows`` and ``policy_target`` methods are validated: any exception
or non-bool veto is False, and a malformed policy target is None.
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path

import pytest

from app.plugin_loader import ALLOWLIST_ENV
from pipeline import rule_proposal_sink
from pipeline.rule_proposal_sink import (
    allows,
    is_broken,
    load_sink,
    validated_policy_target,
)

SINK_ENV = "PIPELINE_RULE_PROPOSAL_PLUGIN"
NS = "team-a"
TEAM = "team-zeta-7"
HEX = "a" * 64

_SINK = """\
class Sink:
    def deliver(self, namespace, proposal):
        return None
@@EXTRA@@


def build():
    return Sink()
"""


def _install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str = "") -> str:
    """Write a fresh sink module, select it and allowlist it; return its module name."""
    name = "rule_sink_" + uuid.uuid4().hex
    (tmp_path / f"{name}.py").write_text(_SINK.replace("@@EXTRA@@", extra), encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv(SINK_ENV, f"{name}:build")
    monkeypatch.setenv(ALLOWLIST_ENV, name)
    return name


@pytest.fixture(autouse=True)
def _no_sink_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SINK_ENV, raising=False)
    monkeypatch.delenv(ALLOWLIST_ENV, raising=False)


class TestLoad:
    def test_should_load_no_sink_when_the_variable_is_unset(self) -> None:
        assert load_sink() is None

    def test_should_load_a_sink_that_provides_deliver(self, tmp_path, monkeypatch) -> None:
        _install(tmp_path, monkeypatch)

        sink = load_sink()

        assert sink is not None
        assert not is_broken(sink)
        assert callable(getattr(sink, "deliver", None))

    def test_should_mark_a_sink_without_deliver_as_broken(self, tmp_path, monkeypatch, caplog) -> None:
        name = "rule_sink_" + uuid.uuid4().hex
        (tmp_path / f"{name}.py").write_text(
            "class Sink:\n    pass\n\n\ndef build():\n    return Sink()\n", encoding="utf-8"
        )
        monkeypatch.syspath_prepend(str(tmp_path))
        monkeypatch.setenv(SINK_ENV, f"{name}:build")
        monkeypatch.setenv(ALLOWLIST_ENV, name)

        with caplog.at_level(logging.WARNING):
            sink = load_sink()

        assert is_broken(sink)
        assert "rule proposal sink" in caplog.text
        assert "deliver" not in caplog.text

    def test_should_mark_a_module_outside_the_allowlist_as_broken(
        self, tmp_path, monkeypatch
    ) -> None:
        _install(tmp_path, monkeypatch)
        monkeypatch.setenv(ALLOWLIST_ENV, "some_other_module")

        assert is_broken(load_sink())

    def test_should_mark_a_sink_with_no_allowlist_as_broken(self, tmp_path, monkeypatch) -> None:
        _install(tmp_path, monkeypatch)
        monkeypatch.delenv(ALLOWLIST_ENV, raising=False)

        assert is_broken(load_sink())

    def test_should_mark_a_factory_that_raises_as_broken_by_type_only(
        self, tmp_path, monkeypatch, caplog
    ) -> None:
        name = "rule_sink_" + uuid.uuid4().hex
        (tmp_path / f"{name}.py").write_text(
            "def build():\n    raise RuntimeError('token sk-live-123')\n", encoding="utf-8"
        )
        monkeypatch.syspath_prepend(str(tmp_path))
        monkeypatch.setenv(SINK_ENV, f"{name}:build")
        monkeypatch.setenv(ALLOWLIST_ENV, name)

        with caplog.at_level(logging.WARNING):
            sink = load_sink()

        assert is_broken(sink)
        assert [r.error_type for r in caplog.records] == ["RuntimeError"]
        assert "sk-live-123" not in caplog.text


class TestAllows:
    def test_should_allow_when_the_sink_has_no_allows_method(self, tmp_path, monkeypatch) -> None:
        _install(tmp_path, monkeypatch)

        assert allows(load_sink(), NS, TEAM) is True

    def test_should_allow_when_allows_returns_true(self, tmp_path, monkeypatch) -> None:
        _install(tmp_path, monkeypatch, "    def allows(self, namespace, team):\n        return True")

        assert allows(load_sink(), NS, TEAM) is True

    def test_should_refuse_when_allows_returns_false(self, tmp_path, monkeypatch) -> None:
        _install(tmp_path, monkeypatch, "    def allows(self, namespace, team):\n        return False")

        assert allows(load_sink(), NS, TEAM) is False

    def test_should_treat_an_allows_exception_as_refusal(self, tmp_path, monkeypatch, caplog) -> None:
        _install(
            tmp_path,
            monkeypatch,
            "    def allows(self, namespace, team):\n        raise ValueError('org-secret-policy')",
        )

        with caplog.at_level(logging.WARNING):
            verdict = allows(load_sink(), NS, TEAM)

        assert verdict is False
        assert [r.error_type for r in caplog.records] == ["ValueError"]
        assert "org-secret-policy" not in caplog.text

    @pytest.mark.parametrize("answer", ["yes", 1, None, [True]])
    def test_should_refuse_when_allows_returns_a_non_bool(
        self, tmp_path, monkeypatch, answer
    ) -> None:
        _install(
            tmp_path,
            monkeypatch,
            f"    def allows(self, namespace, team):\n        return {answer!r}",
        )

        assert allows(load_sink(), NS, TEAM) is False


def _target(**overrides) -> dict:
    target = {
        "scope": "team",
        "files": [{"name": "rules.md", "text": "policy", "sha256": HEX}],
        "remaining_chars": 100,
    }
    target.update(overrides)
    return target


def _sink_returning(tmp_path, monkeypatch, value_expression: str):
    _install(
        tmp_path,
        monkeypatch,
        f"    def policy_target(self, namespace, team, repo):\n        return {value_expression}",
    )
    return load_sink()


class TestPolicyTarget:
    def test_should_return_a_well_formed_target(self, tmp_path, monkeypatch) -> None:
        sink = _sink_returning(tmp_path, monkeypatch, repr(_target()))

        assert validated_policy_target(sink, NS, TEAM, None) == _target()

    def test_should_return_none_when_the_method_is_absent(self, tmp_path, monkeypatch) -> None:
        _install(tmp_path, monkeypatch)

        assert validated_policy_target(load_sink(), NS, TEAM, None) is None

    @pytest.mark.parametrize(
        "bad",
        [
            _target(scope="org"),
            _target(files="rules.md"),
            _target(files=[{"name": "rules.md", "text": "x", "sha256": HEX}] * 11),
            _target(files=["rules.md"]),
            _target(files=[{"name": "rules.md", "text": "x", "sha256": "not-a-digest"}]),
            _target(files=[{"name": 1, "text": "x", "sha256": HEX}]),
            _target(remaining_chars=-1),
            _target(remaining_chars=True),
            _target(remaining_chars="100"),
            "a string, not a dict",
        ],
    )
    def test_should_return_none_for_a_malformed_target(self, tmp_path, monkeypatch, bad) -> None:
        sink = _sink_returning(tmp_path, monkeypatch, repr(bad))

        assert validated_policy_target(sink, NS, TEAM, None) is None

    def test_should_return_none_when_the_method_raises(self, tmp_path, monkeypatch, caplog) -> None:
        _install(
            tmp_path,
            monkeypatch,
            "    def policy_target(self, namespace, team, repo):\n        raise OSError('/etc/secret')",
        )

        with caplog.at_level(logging.WARNING):
            result = validated_policy_target(load_sink(), NS, TEAM, None)

        assert result is None
        assert [r.error_type for r in caplog.records] == ["OSError"]
        assert "/etc/secret" not in caplog.text


def test_module_exposes_the_seam_name() -> None:
    assert rule_proposal_sink.SEAM == "rule_proposal"
