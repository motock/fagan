"""The effective-config view resolves settings in the namespace bound for the call."""

import pytest

from pipeline import ci
from pipeline.actor import bind_namespace

BOUND = "team/a"
PLAN = "plan-x"


@pytest.fixture
def asked(monkeypatch):
    """Record the namespace the view passes to ``effective_settings``."""
    seen = []

    def fake_effective_settings(namespace, team, repo):
        seen.append(namespace)
        return {}

    monkeypatch.setattr("pipeline.settings_store.effective_settings", fake_effective_settings)
    return seen


def _stub_manifest(monkeypatch, manifest):
    monkeypatch.setattr("pipeline.persistence._plan_manifest", lambda name: manifest)


def test_plan_without_namespace_key_uses_bound_namespace(asked, monkeypatch):
    _stub_manifest(monkeypatch, {})
    with bind_namespace(BOUND):
        ci._get_effective_config_impl(PLAN)
    assert asked == [BOUND]


def test_no_plan_uses_bound_namespace(asked):
    with bind_namespace(BOUND):
        ci._get_effective_config_impl()
    assert asked == [BOUND]


def test_nothing_bound_asks_for_default_namespace(asked, monkeypatch):
    _stub_manifest(monkeypatch, {})
    ci._get_effective_config_impl(PLAN)
    ci._get_effective_config_impl()
    assert asked == [ci.DEFAULT_NAMESPACE, ci.DEFAULT_NAMESPACE]


def test_manifest_namespace_wins_over_bound(asked, monkeypatch):
    _stub_manifest(monkeypatch, {"namespace": "team/b"})
    with bind_namespace(BOUND):
        ci._get_effective_config_impl(PLAN)
    assert asked == ["team/b"]
