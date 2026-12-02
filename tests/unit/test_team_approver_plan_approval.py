"""A team approver reads, approves, rejects and settles a plan in its namespace.

A principal holds the core role ``approver`` in a namespace only when a
namespace resolver *plugin* scopes it there. The default resolver's roles are
unscoped token claims and grant nothing here. A team approver may read the
plan review (``can_review``), approve and reject it, and resolve its guidance;
it gets no other owner action.

The plugin resolver is stubbed by replacing ``active_namespace_resolver`` in
``pipeline.namespace_access`` (the name the request path calls), so no plugin
module needs to be allowlisted.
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
from pipeline import (
    actor,
    audit_file,
    authorization,
    persistence,
    plan_approval,
    server,
)
from pipeline.namespace_access import NamespaceDenied, enter_request_namespace
from pipeline.namespace_resolver import (
    NAMESPACE_RESOLVER_PLUGIN_ENV,
    NamespaceAccess,
)
from pipeline.plan_approval import canonical_digest
from pipeline.store import FileRecords

REDIRECT_URI = "https://dashboard.example/auth/callback"
ISSUER = "https://issuer.example"

APPROVE = "/api/plans/{}/review/approve"
REQUEST_CHANGES = "/api/plans/{}/review/request-changes"
REVIEW = "/api/plans/{}/review"
RESOLVE = "/api/plans/{}/guidance/resolve"

NAMESPACE = "acme/beta"

_TOKENS = {
    "tok-lead": Principal(
        subject="lead", auth_method="oidc", roles=frozenset()
    ),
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
}

#: What the stub plugin resolver answers per subject. Anyone else reaches nothing.
_PLUGIN_ACCESSES = {
    "lead": (NamespaceAccess(NAMESPACE, frozenset({ROLE_APPROVER})),),
    "member": (NamespaceAccess(NAMESPACE, frozenset({"author", "owner"})),),
    "bot": (NamespaceAccess(NAMESPACE, frozenset({ROLE_APPROVER})),),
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
    """Register the stub plugin resolver as this process's resolver for one test.

    ``active_namespace_resolver`` returns a cached plugin before it reads the
    environment, so a cache entry is the whole seam. The plan view scope asks
    the same resolver, so it sees the namespace too.

    The file layout serves only the default namespace: its record view and its
    audit log refuse any other namespace before a decision can be written. These
    tests stub those two refusals, so ``acme/beta`` reaches the decision path
    the way a namespace-capable store would. The policy under test reads neither
    the store's namespace check nor the audit namespace.
    """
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
            redirect_uri=REDIRECT_URI,
            issuer=ISSUER,
        ),
    )


@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "PLAN_DIR", tmp_path)
    monkeypatch.setattr(persistence, "PLAN_DIR", tmp_path)
    return tmp_path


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


def _guidance_record(status: str) -> dict:
    return {
        "status": status,
        "questions": ["Which database?"],
        "source_kind": "jira",
        "source_ref": "PROJ-7",
        "request_excerpt": "Ship the billing export.",
    }


def _base_manifest(**overrides) -> dict:
    """A plan owned by the local operator with no delegates.

    Its guidance is resolved, because an approval waits for open guidance. The
    settle test writes a ``needed`` record instead.
    """
    manifest = {
        "repo_root": "/repo",
        "context": {},
        "role_config": {"reviewer": "local-operator"},
        "owner": policy.LOCAL_OPERATOR_SUBJECT,
        "delegates": [],
        "ingested_by": policy.LOCAL_OPERATOR_SUBJECT,
        "guidance": _guidance_record("resolved"),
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


def _write_pending(plan_dir: Path, name: str, manifest: dict | None = None) -> str:
    base = dict(_base_manifest() if manifest is None else manifest)
    base.pop("approval", None)
    digest = canonical_digest(base)
    base["approval"] = {
        "status": "pending_approval",
        "digest": digest,
        "digest_version": plan_approval.APPROVAL_DIGEST_VERSION,
        "warnings_seen": [],
    }
    (plan_dir / f"{name}.manifest.json").write_text(json.dumps(base))
    return digest


def _stored(plan_dir: Path, name: str) -> dict:
    return json.loads((plan_dir / f"{name}.manifest.json").read_text())


def _approval(plan_dir: Path, name: str) -> dict:
    return _stored(plan_dir, name).get("approval") or {}


def _decisions(plan_dir: Path, name: str) -> list:
    path = plan_dir / f"{name}.decisions.json"
    if not path.exists():
        return []
    return json.loads(path.read_text())


# --------------------------------------------------------------------------- #
# A-D: a team approver reads, approves, rejects and settles
# --------------------------------------------------------------------------- #


def test_team_approver_reads_the_review_with_the_guidance_record(
    client, plan_dir, team_resolver
):
    _write_pending(plan_dir, "alpha")

    response = client.get(REVIEW.format("alpha"), headers=_bearer("tok-lead"))

    assert response.status_code == 200
    assert response.json()["guidance"]["status"] == "resolved"


def test_team_approver_approves_the_current_digest(client, plan_dir, team_resolver):
    digest = _write_pending(plan_dir, "alpha")

    response = client.post(
        APPROVE.format("alpha"), json={"digest": digest}, headers=_bearer("tok-lead")
    )

    assert response.status_code == 200
    assert _approval(plan_dir, "alpha")["status"] == "approved"
    assert _decisions(plan_dir, "alpha")[0]["decided_by"] == "lead"


def test_team_approver_requests_changes_with_a_reason(client, plan_dir, team_resolver):
    digest = _write_pending(plan_dir, "alpha")

    response = client.post(
        REQUEST_CHANGES.format("alpha"),
        json={"digest": digest, "reason": "split the export story"},
        headers=_bearer("tok-lead"),
    )

    assert response.status_code == 200
    assert _approval(plan_dir, "alpha")["status"] == "changes_requested"


def test_team_approver_settles_the_guidance_record(client, plan_dir, team_resolver):
    _write_pending(plan_dir, "alpha", _base_manifest(guidance=_guidance_record("needed")))

    response = client.post(
        RESOLVE.format("alpha"), json={"note": "use postgres"}, headers=_bearer("tok-lead")
    )

    assert response.status_code == 200
    record = _stored(plan_dir, "alpha")["guidance"]
    assert record["status"] == "resolved"
    assert record["resolved_by"] == "lead"


# --------------------------------------------------------------------------- #
# E: a team member without approver is still refused on every route
# --------------------------------------------------------------------------- #


def test_team_member_gets_404_on_the_review(client, plan_dir, team_resolver):
    _write_pending(plan_dir, "alpha")

    response = client.get(REVIEW.format("alpha"), headers=_bearer("tok-member"))

    assert response.status_code == 404


def test_team_member_gets_403_on_approve(client, plan_dir, team_resolver):
    digest = _write_pending(plan_dir, "alpha")

    response = client.post(
        APPROVE.format("alpha"), json={"digest": digest}, headers=_bearer("tok-member")
    )

    assert response.status_code == 403
    assert _approval(plan_dir, "alpha")["status"] == "pending_approval"


def test_team_member_gets_403_on_request_changes(client, plan_dir, team_resolver):
    digest = _write_pending(plan_dir, "alpha")

    response = client.post(
        REQUEST_CHANGES.format("alpha"),
        json={"digest": digest, "reason": "no"},
        headers=_bearer("tok-member"),
    )

    assert response.status_code == 403
    assert _approval(plan_dir, "alpha")["status"] == "pending_approval"


def test_team_member_gets_403_on_guidance_resolve(client, plan_dir, team_resolver):
    _write_pending(plan_dir, "alpha", _base_manifest(guidance=_guidance_record("needed")))

    response = client.post(
        RESOLVE.format("alpha"), json={}, headers=_bearer("tok-member")
    )

    assert response.status_code == 403
    assert _stored(plan_dir, "alpha")["guidance"]["status"] == "needed"


# --------------------------------------------------------------------------- #
# F: under the default resolver, a token-claimed approver is still refused
# --------------------------------------------------------------------------- #


def test_default_resolver_approver_token_role_gets_404_on_the_review(
    client, plan_dir
):
    _write_pending(plan_dir, "alpha")

    response = client.get(REVIEW.format("alpha"), headers=_bearer("tok-erin"))

    assert response.status_code == 404


def test_default_resolver_approver_token_role_gets_403_on_approve(client, plan_dir):
    digest = _write_pending(plan_dir, "alpha")

    response = client.post(
        APPROVE.format("alpha"), json={"digest": digest}, headers=_bearer("tok-erin")
    )

    assert response.status_code == 403
    assert _approval(plan_dir, "alpha")["status"] == "pending_approval"


# --------------------------------------------------------------------------- #
# G: an agent never receives scoped roles, even when the resolver grants them
# --------------------------------------------------------------------------- #


def test_agent_receives_no_scoped_roles_in_the_request(team_resolver):
    agent = _TOKENS["tok-bot"]

    with enter_request_namespace(agent, None):
        roles = actor.current_namespace_roles()

    assert roles == frozenset()


def test_agent_approve_is_refused_even_when_the_resolver_grants_approver(
    client, plan_dir, team_resolver
):
    digest = _write_pending(plan_dir, "alpha")

    response = client.post(
        APPROVE.format("alpha"), json={"digest": digest}, headers=_bearer("tok-bot")
    )

    assert response.status_code == 403
    assert _approval(plan_dir, "alpha")["status"] == "pending_approval"


# --------------------------------------------------------------------------- #
# H: is_team_approver answers only for a human login holding approver
# --------------------------------------------------------------------------- #


def _lead(**overrides) -> Principal:
    fields = {"subject": "lead", "auth_method": "oidc"}
    fields.update(overrides)
    return Principal(**fields)


def test_is_team_approver_is_true_for_a_human_oidc_principal_with_approver():
    assert policy.is_team_approver(_lead(), frozenset({ROLE_APPROVER})) is True


def test_is_team_approver_is_false_for_an_empty_auth_method():
    principal = _lead(auth_method="")

    assert policy.is_team_approver(principal, frozenset({ROLE_APPROVER})) is False


def test_is_team_approver_is_false_for_the_none_auth_method():
    principal = _lead(auth_method="none")

    assert policy.is_team_approver(principal, frozenset({ROLE_APPROVER})) is False


def test_is_team_approver_is_false_for_a_system_subject():
    principal = _lead(subject="system:scheduler")

    assert policy.is_team_approver(principal, frozenset({ROLE_APPROVER})) is False


def test_is_team_approver_is_false_for_the_system_auth_method():
    principal = _lead(auth_method="system")

    assert policy.is_team_approver(principal, frozenset({ROLE_APPROVER})) is False


def test_is_team_approver_is_false_for_a_non_frozenset_roles_value():
    assert policy.is_team_approver(_lead(), {ROLE_APPROVER}) is False


def test_is_team_approver_is_false_without_the_approver_role():
    assert policy.is_team_approver(_lead(), frozenset({"author"})) is False


# --------------------------------------------------------------------------- #
# I: the policy widens approve and reject only; can_view is unchanged
# --------------------------------------------------------------------------- #

_OTHER_ACTIONS = [
    action
    for action in Action
    if action not in (Action.PLAN_APPROVE, Action.PLAN_REJECT)
]


@pytest.mark.parametrize("action", _OTHER_ACTIONS, ids=lambda a: a.value)
def test_local_policy_denies_a_team_approver_every_other_action(action):
    resource = Resource(
        owner=policy.LOCAL_OPERATOR_SUBJECT,
        namespace_roles=frozenset({ROLE_APPROVER}),
    )

    assert LocalPolicy().allow(_lead(), action, resource) is False


def test_local_policy_allows_a_team_approver_to_approve_and_reject():
    resource = Resource(
        owner=policy.LOCAL_OPERATOR_SUBJECT,
        namespace_roles=frozenset({ROLE_APPROVER}),
    )
    policy_under_test = LocalPolicy()

    assert policy_under_test.allow(_lead(), Action.PLAN_APPROVE, resource) is True
    assert policy_under_test.allow(_lead(), Action.PLAN_REJECT, resource) is True


def test_can_view_is_false_for_a_team_approver():
    resource = Resource(
        owner=policy.LOCAL_OPERATOR_SUBJECT,
        namespace_roles=frozenset({ROLE_APPROVER}),
    )

    assert policy.can_view(_lead(), resource) is False


def test_can_review_is_true_for_a_team_approver():
    resource = Resource(
        owner=policy.LOCAL_OPERATOR_SUBJECT,
        namespace_roles=frozenset({ROLE_APPROVER}),
    )

    assert policy.can_review(_lead(), resource) is True


# --------------------------------------------------------------------------- #
# J: the bound namespace roles, and their binding rules
# --------------------------------------------------------------------------- #


def test_namespace_roles_are_empty_when_nothing_is_bound():
    assert actor.current_namespace_roles() == frozenset()


def test_namespace_roles_are_empty_after_the_context_exits():
    with actor.bind_namespace_roles(frozenset({ROLE_APPROVER})):
        pass

    assert actor.current_namespace_roles() == frozenset()


def test_bind_namespace_roles_rejects_a_list():
    with pytest.raises(ValueError), actor.bind_namespace_roles([ROLE_APPROVER]):
        pass


# --------------------------------------------------------------------------- #
# K: a denied namespace binds nothing
# --------------------------------------------------------------------------- #


def test_a_denied_namespace_binds_no_roles(team_resolver):
    with pytest.raises(NamespaceDenied), enter_request_namespace(_lead(), "initech/gamma"):
        pass

    assert actor.current_namespace_roles() == frozenset()


# --------------------------------------------------------------------------- #
# Binding rules behind A-G: plugin roles are bound, default roles are not
# --------------------------------------------------------------------------- #


def test_plugin_resolver_binds_the_scoped_roles_with_the_namespace(team_resolver):
    with enter_request_namespace(_lead(), None):
        bound_namespace = actor.current_namespace()
        bound_roles = actor.current_namespace_roles()

    assert bound_namespace == NAMESPACE
    assert bound_roles == frozenset({ROLE_APPROVER})


def test_default_resolver_binds_no_scoped_roles_even_with_approver_claimed(
    monkeypatch,
):
    monkeypatch.setattr(
        access_module,
        "active_namespace_resolver",
        lambda: access_module.DefaultNamespaceResolver(),
    )
    erin = Principal(
        subject="erin", roles=frozenset({ROLE_APPROVER}), auth_method="oidc"
    )

    with enter_request_namespace(erin, None):
        bound_roles = actor.current_namespace_roles()

    assert bound_roles == frozenset()


def test_plugin_resolver_grants_no_scoped_roles_to_an_agent(team_resolver):
    with enter_request_namespace(_TOKENS["tok-bot"], None):
        bound_roles = actor.current_namespace_roles()

    assert bound_roles == frozenset()


def test_scoped_roles_fail_closed_when_the_resolver_raises_on_the_second_read(
    monkeypatch,
):
    # verify_namespace reads the resolver first (the plugin answers), then the
    # scoped-roles check reads it again and the stub has nothing left to give.
    answers = iter([_TeamResolver()])
    monkeypatch.setattr(
        access_module, "active_namespace_resolver", lambda: next(answers)
    )

    with enter_request_namespace(_lead(), None):
        bound_roles = actor.current_namespace_roles()

    assert bound_roles == frozenset()
