"""``GET /api/plans/{plan_name}/permissions`` tells a caller what it may do.

The route is read-only and grants nothing. Each key is the answer
``pipeline.authorization.would_authorize`` gives for the caller on that plan,
so a console shows exactly the controls core will accept:

* ``approve`` -> ``plan:approve``, ``reject`` -> ``plan:reject``,
  ``release_merge`` -> ``story:merge``, ``answer_decision`` -> ``decision:answer``,
  ``pause`` -> ``plan:pause``;
* ``resolve_guidance`` -> the action :func:`pipeline.plan_guidance.guidance_action`
  names, the same choice ``resolve_guidance`` makes;
* ``approve`` and ``reject`` are false for a caller whose ``auth_method`` is not
  ``oidc``, because the deciding routes refuse such a caller before the policy
  is asked.

A missing plan and an invalid key are one fixed 404. A call writes no audit
record and no denial record.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import pipeline.namespace_access as access_module
import pipeline.namespace_resolver as resolver_module
from app import auth, oidc_login, policy
from app import dashboard as d
from app.identity import ROLE_APPROVER, IdentityError, Principal
from app.oidc import OidcProvider
from app.plugin_loader import ALLOWLIST_ENV
from pipeline import (
    actor,
    audit,
    audit_file,
    authorization,
    persistence,
    server,
    view_scope,
)
from pipeline.namespace_resolver import NAMESPACE_RESOLVER_PLUGIN_ENV, NamespaceAccess
from pipeline.store import FileRecords
from pipeline.view_scope import VIEW_SCOPE_PLUGIN_ENV

PERMISSIONS = "/api/plans/{}/permissions"
NAMESPACE = "acme/beta"
NOT_FOUND = {"detail": "plan not found"}
DENIED = "view_scope_denied"
SIX_KEYS = {"approve", "reject", "resolve_guidance", "release_merge", "answer_decision", "pause"}

_TOKENS = {
    "tok-alice": Principal(subject="alice", auth_method="oidc"),
    "tok-dana": Principal(subject="dana", auth_method="oidc"),
    "tok-lead": Principal(subject="lead", auth_method="oidc"),
    "tok-member": Principal(subject="member", auth_method="oidc"),
    "tok-erin": Principal(
        subject="erin", roles=frozenset({ROLE_APPROVER}), auth_method="oidc"
    ),
    "tok-bot": Principal(
        subject="bot",
        auth_method="oidc",
        principal_type="agent",
        team_scope=NAMESPACE,
    ),
    "tok-shared": Principal(
        subject=policy.LOCAL_OPERATOR_SUBJECT, auth_method="api_key"
    ),
}

#: What the stub plugin resolver answers per subject. Anyone else reaches nothing.
_PLUGIN_ACCESSES = {
    "lead": (NamespaceAccess(NAMESPACE, frozenset({ROLE_APPROVER})),),
    "member": (NamespaceAccess(NAMESPACE, frozenset({"author", "owner"})),),
}


class _StubOidcProvider(OidcProvider):
    """Maps tokens to principals with no network I/O (mirrors the decide tests)."""

    def __init__(self) -> None:
        pass

    def authenticate(self, credential: str | None) -> Principal:
        principal = _TOKENS.get(credential or "")
        if principal is None:
            raise IdentityError("invalid token")
        return principal


class _TeamResolver:
    """A plugin resolver: each subject's accesses come from ``_PLUGIN_ACCESSES``."""

    def accesses(self, principal: Principal):
        return _PLUGIN_ACCESSES.get(principal.subject, ())


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    """Reset OIDC, resolver and view-scope state; keep the host audit out of the repo."""
    oidc_login.reset_state()
    monkeypatch.delenv(NAMESPACE_RESOLVER_PLUGIN_ENV, raising=False)
    monkeypatch.delenv(VIEW_SCOPE_PLUGIN_ENV, raising=False)
    monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
    monkeypatch.delenv(authorization.ENFORCE_ENV, raising=False)
    resolver_module._PLUGIN_RESOLVERS.clear()
    view_scope._PLUGIN_SCOPES.clear()
    monkeypatch.setattr(access_module, "append_host_audit", lambda **kwargs: kwargs)
    yield
    oidc_login.reset_state()
    resolver_module._PLUGIN_RESOLVERS.clear()
    view_scope._PLUGIN_SCOPES.clear()


@pytest.fixture
def team_resolver(monkeypatch):
    """Register the stub plugin resolver for one test (see the team-approver tests)."""
    resolver_module._PLUGIN_RESOLVERS["test-team-resolver"] = _TeamResolver()
    monkeypatch.setattr(FileRecords, "_refuse_other_namespace", lambda self, ns: None)
    monkeypatch.setattr(
        audit_file.FileAuditLog, "_require_default", staticmethod(lambda namespace: None)
    )
    yield
    resolver_module._PLUGIN_RESOLVERS.clear()


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    path = tmp_path / ".dashboard_api_key"
    monkeypatch.setattr(auth, "API_KEY_PATH", path)
    return path


@pytest.fixture
def oidc_identity(monkeypatch):
    monkeypatch.setattr(d, "_identity", _StubOidcProvider())
    monkeypatch.setattr(
        d,
        "_oidc_login_config",
        oidc_login.OidcLoginConfig(
            enabled=True,
            client_id="pipeline-dashboard",
            redirect_uri="https://dashboard.example/auth/callback",
            issuer="https://issuer.example",
        ),
    )


@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    """A private plan directory per test: no manifest, decision or audit leaks."""
    monkeypatch.setattr(server, "PLAN_DIR", tmp_path)
    monkeypatch.setattr(persistence, "PLAN_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def enforcement_on(monkeypatch):
    monkeypatch.setenv(authorization.ENFORCE_ENV, "on")


@pytest.fixture
def client(key_file, oidc_identity, enforcement_on):
    return TestClient(d.app)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _manifest(**overrides) -> dict:
    """A plan owned by ``alice`` with ``dana`` as its delegate."""
    manifest = {
        "repo_root": "/repo",
        "owner": "alice",
        "delegates": ["dana"],
        "stories": {},
    }
    manifest.update(overrides)
    return manifest


def _write_manifest(plan_dir: Path, name: str, manifest: dict | None = None) -> None:
    (plan_dir / f"{name}.manifest.json").write_text(
        json.dumps(_manifest() if manifest is None else manifest)
    )


def _snapshot(plan_dir: Path) -> dict[str, bytes]:
    """Every file under the plan directory, byte for byte."""
    return {
        str(path.relative_to(plan_dir)): path.read_bytes()
        for path in sorted(plan_dir.rglob("*"))
        if path.is_file()
    }


def _all(value: bool) -> dict[str, bool]:
    return {key: value for key in SIX_KEYS}


# --------------------------------------------------------------------------- #
# A-F: what each kind of caller is told
# --------------------------------------------------------------------------- #


def test_owner_is_told_every_permission_is_granted(client, plan_dir):
    _write_manifest(plan_dir, "alpha")

    response = client.get(PERMISSIONS.format("alpha"), headers=_bearer("tok-alice"))

    assert response.json()["permissions"] == _all(True)


def test_delegate_is_told_it_may_decide_but_not_settle_guidance(client, plan_dir):
    _write_manifest(plan_dir, "alpha")

    response = client.get(PERMISSIONS.format("alpha"), headers=_bearer("tok-dana"))

    assert response.json()["permissions"] == {**_all(True), "resolve_guidance": False}


def test_team_approver_who_is_neither_owner_nor_delegate_is_told_all_granted(
    client, plan_dir, team_resolver
):
    _write_manifest(plan_dir, "alpha")

    response = client.get(PERMISSIONS.format("alpha"), headers=_bearer("tok-lead"))

    assert response.json()["permissions"] == _all(True)


def test_team_member_who_is_neither_owner_nor_delegate_is_told_all_denied(
    client, plan_dir, team_resolver
):
    _write_manifest(plan_dir, "alpha")

    response = client.get(PERMISSIONS.format("alpha"), headers=_bearer("tok-member"))

    assert response.status_code == 200
    assert response.json()["permissions"] == _all(False)


def test_token_approver_role_without_a_plugin_scope_is_told_all_denied(client, plan_dir):
    _write_manifest(plan_dir, "alpha")

    response = client.get(PERMISSIONS.format("alpha"), headers=_bearer("tok-erin"))

    assert response.json()["permissions"] == _all(False)


def test_agent_delegate_is_told_it_may_not_approve(client, plan_dir):
    _write_manifest(plan_dir, "alpha", _manifest(delegates=["bot"], team="beta"))

    response = client.get(PERMISSIONS.format("alpha"), headers=_bearer("tok-bot"))

    assert response.json()["permissions"]["approve"] is False


def test_agent_delegate_is_told_it_may_release_a_merge(client, plan_dir):
    _write_manifest(plan_dir, "alpha", _manifest(delegates=["bot"], team="beta"))

    response = client.get(PERMISSIONS.format("alpha"), headers=_bearer("tok-bot"))

    assert response.json()["permissions"]["release_merge"] is True


# --------------------------------------------------------------------------- #
# G: one fixed 404 for a missing plan and an invalid key
# --------------------------------------------------------------------------- #


def test_missing_plan_is_the_fixed_404(client, plan_dir):
    response = client.get(PERMISSIONS.format("ghost"), headers=_bearer("tok-alice"))

    assert response.status_code == 404
    assert response.json() == NOT_FOUND


def test_invalid_plan_key_is_the_same_fixed_404(client, plan_dir):
    # ``a b`` is outside ``[A-Za-z0-9._-]``, so the key is rejected before any I/O.
    response = client.get(PERMISSIONS.format("a b"), headers=_bearer("tok-alice"))

    assert response.status_code == 404
    assert response.json() == NOT_FOUND


# --------------------------------------------------------------------------- #
# H: the response shape is exact
# --------------------------------------------------------------------------- #


def test_response_has_exactly_the_plan_and_permissions_keys(client, plan_dir):
    _write_manifest(plan_dir, "alpha")

    body = client.get(PERMISSIONS.format("alpha"), headers=_bearer("tok-alice")).json()

    assert set(body) == {"plan", "permissions"}
    assert body["plan"] == "alpha"
    assert set(body["permissions"]) == SIX_KEYS


# --------------------------------------------------------------------------- #
# I: a read writes nothing
# --------------------------------------------------------------------------- #


def test_a_call_writes_no_audit_or_denial_record(client, plan_dir, team_resolver):
    _write_manifest(plan_dir, "alpha")
    stranger = Principal(subject="member", auth_method="oidc")
    with actor.bind_principal(stranger):
        authorization.authorize(
            "plan:approve", plan_name="alpha", manifest=_manifest()
        )
    before = _snapshot(plan_dir)
    audit_before = Path(audit.audit_path("alpha")).read_bytes()

    response = client.get(PERMISSIONS.format("alpha"), headers=_bearer("tok-member"))

    assert response.json()["permissions"] == _all(False)
    assert _snapshot(plan_dir) == before
    assert Path(audit.audit_path("alpha")).read_bytes() == audit_before


# --------------------------------------------------------------------------- #
# J: enforcement disabled
# --------------------------------------------------------------------------- #


def test_enforcement_disabled_grants_all_but_approve_and_reject_for_a_non_oidc_caller(
    client, plan_dir, monkeypatch
):
    monkeypatch.setenv(authorization.ENFORCE_ENV, "off")
    _write_manifest(plan_dir, "alpha")

    response = client.get(PERMISSIONS.format("alpha"), headers=_bearer("tok-shared"))

    assert response.json()["permissions"] == {
        **_all(True),
        "approve": False,
        "reject": False,
    }


# --------------------------------------------------------------------------- #
# K: would_authorize fails closed
# --------------------------------------------------------------------------- #


def test_would_authorize_is_false_without_raising_when_the_authorizer_raises(
    monkeypatch,
):
    class _Broken:
        def allow(self, principal, action, resource=None):
            raise RuntimeError("policy backend unavailable")

    monkeypatch.setenv(authorization.ENFORCE_ENV, "on")
    monkeypatch.setattr(authorization, "default_authorizer", lambda: _Broken())

    decided = authorization.would_authorize(
        policy.Action.PLAN_APPROVE, plan_name="alpha", manifest=_manifest()
    )

    assert decided is False


# --------------------------------------------------------------------------- #
# Plan view gate: a caller outside the view scope gets the gate's 403
# --------------------------------------------------------------------------- #


def _install_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    name = f"view_scope_permissions_{uuid.uuid4().hex}"
    (tmp_path / f"{name}.py").write_text(body)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv(VIEW_SCOPE_PLUGIN_ENV, f"{name}:build")
    monkeypatch.setenv(ALLOWLIST_ENV, name)


_HIDE_DEFAULT_NAMESPACE = (
    "class Scope:\n"
    "    def visible(self, principal):\n"
    '        return frozenset({"alpha"})\n\n\n'
    "def build():\n"
    "    return Scope()\n"
)


def test_permissions_outside_the_view_scope_get_the_gate_403(
    client, plan_dir, tmp_path, monkeypatch
):
    _install_scope(tmp_path, monkeypatch, _HIDE_DEFAULT_NAMESPACE)
    _write_manifest(plan_dir, "alpha")

    response = client.get(PERMISSIONS.format("alpha"), headers=_bearer("tok-alice"))

    assert response.status_code == 403
    assert response.json()["detail"] == DENIED
    assert "permissions" not in response.json()
