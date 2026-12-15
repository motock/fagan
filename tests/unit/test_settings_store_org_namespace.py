"""The org layer is read from the default namespace, where ``set_setting`` writes it.

An org id is unique in the deployment, so one org record serves every team of
that org. The team layer stays in the plan's own namespace.

The file Store serves only the default namespace and refuses any other, so a
plan in ``acme/web`` cannot be exercised against it. The records view here is a
namespace-keyed fake at the Store boundary; the resolver runs for real.
"""

from __future__ import annotations

import pytest

from pipeline import settings_store
from pipeline.policy_settings import reset_policy_settings_cache
from pipeline.settings_store import (
    effective_setting,
    effective_settings,
    read_layers,
)
from pipeline.store_records import DEFAULT_NAMESPACE

TEAM_NAMESPACE = "acme/web"
REPO = "github.com/acme/app"
KEY = "grade_xdist_workers"


class _NamespacedSettings:
    """Settings records keyed by namespace, scope, scope id and repo."""

    def __init__(self):
        self._rows = {}

    def get_settings(self, namespace, scope, scope_id, repo):
        return self._rows.get((namespace, scope, scope_id, repo))

    def put_settings(
        self,
        namespace,
        scope,
        scope_id,
        repo,
        values,
        allow_loosen,
        updated_by,
        expected_version,
    ):
        record = {"values": dict(values), "allow_loosen": list(allow_loosen)}
        self._rows[(namespace, scope, scope_id, repo)] = record
        return record


class _FakeStore:
    def __init__(self, settings):
        self._settings = settings

    def records(self):
        return self._settings


@pytest.fixture(autouse=True)
def _no_provider(monkeypatch):
    monkeypatch.delenv("PIPELINE_SETTINGS_PLUGIN", raising=False)
    reset_policy_settings_cache()
    yield
    reset_policy_settings_cache()


@pytest.fixture
def records(monkeypatch):
    settings = _NamespacedSettings()
    monkeypatch.setattr(settings_store, "_store", _FakeStore(settings))
    return settings


def _put(records, namespace, scope, scope_id="", values=None):
    return records.put_settings(
        namespace, scope, scope_id, "", values or {}, [], "ops", None
    )


def _ask(key=KEY, *, namespace=TEAM_NAMESPACE, team="web", org="acme"):
    return effective_setting(key, namespace=namespace, team=team, repo=REPO, org=org)


def test_should_apply_org_record_from_default_namespace_to_team_namespace_plan(records):
    _put(records, DEFAULT_NAMESPACE, "org", "acme", {KEY: 2})

    result = _ask()

    assert (result["value"], result["source"]) == (2, "org")


def test_should_not_apply_org_record_stored_only_in_team_namespace(records):
    _put(records, TEAM_NAMESPACE, "org", "acme", {KEY: 2})

    result = _ask()

    assert (result["value"], result["source"]) == (1, "safe_default")


def test_should_not_apply_another_orgs_default_namespace_record(records):
    _put(records, DEFAULT_NAMESPACE, "org", "acme", {KEY: 2})

    result = _ask(org="globex")

    assert (result["value"], result["source"]) == (1, "safe_default")


def test_should_not_read_org_layer_when_plan_names_no_org(records):
    _put(records, DEFAULT_NAMESPACE, "org", "acme", {KEY: 2})

    result = _ask(org="")

    assert (result["value"], result["source"]) == (1, "safe_default")


def test_should_read_team_record_from_plan_namespace_only(records):
    _put(records, TEAM_NAMESPACE, "team", "web", {"rework_on_ci_fail": True})
    _put(records, "other/team", "team", "web", {"rework_on_ci_fail": False})

    own = _ask("rework_on_ci_fail")
    assert (own["value"], own["source"]) == (True, "team")


def test_should_not_read_team_record_from_another_namespace(records):
    _put(records, "other/team", "team", "web", {"rework_on_ci_fail": True})

    result = _ask("rework_on_ci_fail")

    assert result["source"] == "safe_default"


def test_should_agree_across_effective_setting_for_org_record(records):
    _put(records, DEFAULT_NAMESPACE, "org", "acme", {KEY: 2})

    single = _ask()
    listed = effective_settings(TEAM_NAMESPACE, "web", REPO, org="acme")[KEY]

    assert (single["value"], single["source"]) == (listed["value"], listed["source"])


def test_should_agree_across_effective_settings_for_org_record(records):
    _put(records, DEFAULT_NAMESPACE, "org", "acme", {KEY: 2})

    listed = effective_settings(TEAM_NAMESPACE, "web", REPO, org="acme")

    assert (listed[KEY]["value"], listed[KEY]["source"]) == (2, "org")


def test_should_agree_across_read_layers_for_org_record(records):
    _put(records, DEFAULT_NAMESPACE, "org", "acme", {KEY: 2})

    layers = read_layers(TEAM_NAMESPACE, team="web", repo=REPO, org="acme")

    assert layers["org"][KEY] == 2
