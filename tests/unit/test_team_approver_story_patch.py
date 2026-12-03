"""A team approver may patch a story of a plan in its namespace.

A parked story on a plan that no team member owns could not have its brief
corrected: ``story:patch`` was outside ``TEAM_APPROVER_ACTIONS``. This file
covers that one widening and the permissions route that reports it. Every
other plan action stays with the owner, the delegates and the local operator.

A principal holds ``approver`` in a namespace only when a namespace resolver
*plugin* scopes it there. The default resolver's token roles never count.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import pipeline.namespace_access as access_module
import pipeline.namespace_resolver as resolver_module
from app import auth, oidc_login, policy
from app import dashboard as d
from app.identity import ROLE_APPROVER, IdentityError, Principal
from app.oidc import OidcProvider
from app.policy import Action, LocalPolicy, Resource
from pipeline import audit_file, authorization, plan_approval
from pipeline.namespace_resolver import NAMESPACE_RESOLVER_PLUGIN_ENV, NamespaceAccess
from pipeline.plan_approval import canonical_digest
from pipeline.store import FileRecords

REDIRECT_URI = "https://dashboard.example/auth/callback"
ISSUER = "https://issuer.example"
NAMESPACE = "acme/beta"
PATCH = "/api/plans/{}/stories/{}/patch"
PERMISSIONS = "/api/plans/{}/permissions"

LEAD = Principal(subject="lead", auth_method="oidc")
MEMBER = Principal(subject="member", auth_method="oidc")
LEAD_ROLES = frozenset({ROLE_APPROVER})
MEMBER_ROLES = frozenset({"author", "owner"})

#: A plan owned by the local operator with no delegates, in the lead's namespace.
TEAM_PLAN = Resource(
    plan="alpha", owner="local-operator", delegates=(), namespace_roles=LEAD_ROLES
)

#: Every action a team approver must still be denied on a plan it neither owns nor delegates.
UNWIDENED_ACTIONS = [
    Action.STORY_INTERRUPT,
    Action.STORY_MARK_DONE,
    Action.PLAN_DISPATCH,
    Action.PLAN_INGEST,
    Action.CONFIG_WRITE,
]

_TOKENS = {
    "tok-lead": Principal(subject="lead", auth_method="oidc", roles=frozenset()),
    "tok-member": Principal(subject="member", auth_method="oidc"),
    "tok-alice": Principal(subject="alice", auth_method="oidc"),
}

#: What the stub plugin resolver answers per subject. Anyone else reaches nothing.
_PLUGIN_ACCESSES = {
    "lead": (NamespaceAccess(NAMESPACE, LEAD_ROLES),),
    "member": (NamespaceAccess(NAMESPACE, MEMBER_ROLES),),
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


def _plan_resource(**overrides) -> Resource:
    fields = {
        "plan": "alpha",
        "owner": "local-operator",
        "delegates": (),
        "namespace_roles": LEAD_ROLES,
    }
    fields.update(overrides)
    return Resource(**fields)


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    """Reset OIDC session state and the resolver cache; keep the audit chain out."""
    oidc_login.reset_state()
    monkeypatch.delenv(NAMESPACE_RESOLVER_PLUGIN_ENV, raising=False)
    resolver_module._PLUGIN_RESOLVERS.clear()
    monkeypatch.setattr(access_module, "append_host_audit", lambda **kwargs: kwargs)
    yield
    oidc_login.reset_state()
    resolver_module._PLUGIN_RESOLVERS.clear()


@pytest.fixture
def team_resolver(monkeypatch):
    """Register the stub plugin resolver for one test (see test_team_approver_plan_approval)."""
    resolver_module._PLUGIN_RESOLVERS["test-team-resolver"] = _TeamResolver()
    monkeypatch.setattr(FileRecords, "_refuse_other_namespace", lambda self, ns: None)
    monkeypatch.setattr(
        audit_file.FileAuditLog,
        "_require_default",
        staticmethod(lambda namespace: None),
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
            redirect_uri=REDIRECT_URI,
            issuer=ISSUER,
        ),
    )


@pytest.fixture
def gate_on(monkeypatch):
    monkeypatch.setenv(plan_approval.APPROVAL_ENV, "on")


@pytest.fixture
def enforcement_on(monkeypatch):
    monkeypatch.setenv(authorization.ENFORCE_ENV, "on")


@pytest.fixture
def client(key_file, oidc_identity, gate_on, enforcement_on):
    return TestClient(d.app)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _base_manifest(**overrides) -> dict:
    """A plan owned by the local operator with no delegates and one story."""
    manifest = {
        "repo_root": "/repo",
        "context": {},
        "role_config": {"reviewer": "local-operator"},
        "owner": policy.LOCAL_OPERATOR_SUBJECT,
        "delegates": [],
        "ingested_by": policy.LOCAL_OPERATOR_SUBJECT,
        "guidance": {
            "status": "resolved",
            "questions": [],
            "source_kind": "jira",
            "source_ref": "PROJ-7",
            "request_excerpt": "Ship the export.",
        },
        "stories": {
            "ship": {
                "summary": "ship it",
                "risk": "low",
                "backend": "claude",
                "agent_instructions": "Do the thing.\n",
            }
        },
    }
    manifest.update(overrides)
    return manifest


def _write_plan(plan_dir: Path, name: str, manifest: dict | None = None) -> None:
    (plan_dir / f"{name}.manifest.json").write_text(
        json.dumps(_base_manifest() if manifest is None else manifest)
    )


def _write_approved(plan_dir: Path, name: str) -> None:
    """A plan whose approval is current: its stored digest matches its content."""
    manifest = _base_manifest()
    manifest["approval"] = {
        "status": "approved",
        "digest": canonical_digest(manifest),
        "digest_version": plan_approval.APPROVAL_DIGEST_VERSION,
        "warnings_seen": [],
    }
    _write_plan(plan_dir, name, manifest)


def _stored(plan_dir: Path, name: str) -> dict:
    return json.loads((plan_dir / f"{name}.manifest.json").read_text())


def _approval(plan_dir: Path, name: str) -> dict:
    return _stored(plan_dir, name).get("approval") or {}


def _owned_by_alice(plan_dir: Path, name: str) -> None:
    """A plan owned by ``alice`` with no delegates, the owner's own view."""
    _write_plan(plan_dir, name, _base_manifest(owner="alice"))


# --------------------------------------------------------------------------- #
# A: a team approver may patch a story of a teammate's plan
# --------------------------------------------------------------------------- #


def test_team_approver_is_allowed_story_patch_on_a_teammates_plan() -> None:
    assert LocalPolicy().allow(LEAD, Action.STORY_PATCH, TEAM_PLAN) is True


# --------------------------------------------------------------------------- #
# B: through the HTTP surface, a team approver corrects a parked brief
# --------------------------------------------------------------------------- #


def test_team_approver_patches_the_brief_of_a_teammates_story(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir, "alpha")

    response = client.post(
        PATCH.format("alpha", "ship"),
        json={"agent_instructions": "corrected brief"},
        headers=_bearer("tok-lead"),
    )

    assert response.status_code == 200
    assert _stored(plan_dir, "alpha")["stories"]["ship"]["agent_instructions"] == (
        "corrected brief"
    )


# --------------------------------------------------------------------------- #
# C: a brief changed by a team approver still resets an approved plan
# --------------------------------------------------------------------------- #


def test_team_approver_patch_resets_an_approved_plan_to_pending(
    client, plan_dir, team_resolver
) -> None:
    _write_approved(plan_dir, "alpha")

    response = client.post(
        PATCH.format("alpha", "ship"),
        json={"agent_instructions": "corrected brief"},
        headers=_bearer("tok-lead"),
    )

    assert response.status_code == 200
    assert _approval(plan_dir, "alpha")["status"] == "pending_approval"


# --------------------------------------------------------------------------- #
# D: a team member without approver is denied story patch
# --------------------------------------------------------------------------- #


def test_team_member_is_denied_story_patch_on_a_teammates_plan() -> None:
    member_plan = _plan_resource(namespace_roles=MEMBER_ROLES)

    assert LocalPolicy().allow(MEMBER, Action.STORY_PATCH, member_plan) is False


def test_team_member_gets_403_on_a_story_patch_on_a_teammates_plan(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir, "alpha")

    response = client.post(
        PATCH.format("alpha", "ship"),
        json={"agent_instructions": "corrected brief"},
        headers=_bearer("tok-member"),
    )

    assert response.status_code == 403
    assert _stored(plan_dir, "alpha")["stories"]["ship"]["agent_instructions"] == (
        "Do the thing.\n"
    )


# --------------------------------------------------------------------------- #
# E: the default resolver's token roles never grant story patch
# --------------------------------------------------------------------------- #


def test_token_approver_is_denied_story_patch_under_the_default_resolver() -> None:
    token_approver = Principal(
        subject="erin", roles=frozenset({ROLE_APPROVER}), auth_method="oidc"
    )
    unscoped_plan = _plan_resource(namespace_roles=frozenset())

    assert (
        LocalPolicy().allow(token_approver, Action.STORY_PATCH, unscoped_plan) is False
    )


# --------------------------------------------------------------------------- #
# F: an agent is never a team approver, whatever the resolver says
# --------------------------------------------------------------------------- #


def test_agent_is_denied_story_patch_even_when_the_resolver_grants_approver() -> None:
    bot = Principal(
        subject="bot",
        auth_method="oidc",
        principal_type="agent",
        team_scope=NAMESPACE,
    )

    assert LocalPolicy().allow(bot, Action.STORY_PATCH, TEAM_PLAN) is False


# --------------------------------------------------------------------------- #
# G: the team approver is still denied every other action outside the set
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("action", UNWIDENED_ACTIONS)
def test_team_approver_is_denied_actions_the_widening_does_not_cover(
    action: Action,
) -> None:
    assert LocalPolicy().allow(LEAD, action, TEAM_PLAN) is False


# --------------------------------------------------------------------------- #
# H: the permissions route reports patch_story
# --------------------------------------------------------------------------- #


def test_permissions_tell_a_team_approver_it_may_patch_a_story(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir, "alpha", _base_manifest(owner="alice"))

    response = client.get(PERMISSIONS.format("alpha"), headers=_bearer("tok-lead"))

    assert response.json()["permissions"]["patch_story"] is True


def test_permissions_tell_a_team_member_it_may_not_patch_a_story(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir, "alpha", _base_manifest(owner="alice"))

    response = client.get(PERMISSIONS.format("alpha"), headers=_bearer("tok-member"))

    assert response.json()["permissions"]["patch_story"] is False


def test_permissions_tell_the_owner_it_may_patch_a_story(client, plan_dir) -> None:
    _owned_by_alice(plan_dir, "alpha")

    response = client.get(PERMISSIONS.format("alpha"), headers=_bearer("tok-alice"))

    assert response.json()["permissions"]["patch_story"] is True
