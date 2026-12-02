"""A team approver works the human gates of a plan in its namespace.

After tia-02 a team approver may approve and reject a plan. This file covers
the next three human gates -- releasing a held merge (``story:merge``),
answering a decision (``decision:answer``) and pausing a plan (``plan:pause``)
-- and checks that every other plan action stays with the owner, the delegates
and the local operator.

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
from app import auth, oidc_login
from app import dashboard as d
from app.identity import ROLE_APPROVER, IdentityError, Principal
from app.oidc import OidcProvider
from app.policy import Action, LocalPolicy, Resource
from pipeline import audit_file
from pipeline.namespace_resolver import NAMESPACE_RESOLVER_PLUGIN_ENV, NamespaceAccess
from pipeline.store import FileRecords

REDIRECT_URI = "https://dashboard.example/auth/callback"
ISSUER = "https://issuer.example"
NAMESPACE = "acme/beta"
DECISIONS = "/api/plans/{}/decisions"

LEAD = Principal(subject="lead", auth_method="oidc")
MEMBER = Principal(subject="member", auth_method="oidc")
LEAD_ROLES = frozenset({ROLE_APPROVER})
MEMBER_ROLES = frozenset({"author", "owner"})

#: A plan owned by the local operator with no delegates, in the lead's namespace.
TEAM_PLAN = Resource(
    plan="alpha", owner="local-operator", delegates=(), namespace_roles=LEAD_ROLES
)

GATED_ACTIONS = [Action.STORY_MERGE, Action.DECISION_ANSWER, Action.PLAN_PAUSE]

#: Every action outside the team-approver set. Owner and delegate rules still apply
#: to some of these, but a team approver who is neither gets nothing here.
UNWIDENED_ACTIONS = [
    Action.PLAN_INGEST,
    Action.PLAN_DISPATCH,
    Action.STORY_PATCH,
    Action.STORY_INTERRUPT,
    Action.STORY_MARK_DONE,
    Action.CONFIG_WRITE,
]

_TOKENS = {
    "tok-lead": Principal(subject="lead", auth_method="oidc", roles=frozenset()),
    "tok-member": Principal(subject="member", auth_method="oidc"),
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


# --------------------------------------------------------------------------- #
# A: the three gates are allowed to a team approver who is neither owner nor delegate
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("action", GATED_ACTIONS)
def test_team_approver_is_allowed_the_human_gate(action: Action) -> None:
    assert LocalPolicy().allow(LEAD, action, TEAM_PLAN) is True


# --------------------------------------------------------------------------- #
# C: every other action stays closed to a team approver
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("action", UNWIDENED_ACTIONS)
def test_team_approver_is_denied_actions_outside_the_gate_set(action: Action) -> None:
    assert LocalPolicy().allow(LEAD, action, TEAM_PLAN) is False


# --------------------------------------------------------------------------- #
# D: a team member without approver is denied the three gates
# --------------------------------------------------------------------------- #


def test_team_member_is_denied_story_merge_on_a_teammates_plan() -> None:
    member_plan = _plan_resource(namespace_roles=MEMBER_ROLES)

    assert LocalPolicy().allow(MEMBER, Action.STORY_MERGE, member_plan) is False


def test_team_member_is_denied_decision_answer_on_a_teammates_plan() -> None:
    member_plan = _plan_resource(namespace_roles=MEMBER_ROLES)

    assert LocalPolicy().allow(MEMBER, Action.DECISION_ANSWER, member_plan) is False


def test_team_member_is_denied_plan_pause_on_a_teammates_plan() -> None:
    member_plan = _plan_resource(namespace_roles=MEMBER_ROLES)

    assert LocalPolicy().allow(MEMBER, Action.PLAN_PAUSE, member_plan) is False


# --------------------------------------------------------------------------- #
# E: the default resolver's token roles never grant the gates
# --------------------------------------------------------------------------- #


def test_token_approver_is_denied_story_merge_under_the_default_resolver() -> None:
    token_approver = Principal(
        subject="erin", roles=frozenset({ROLE_APPROVER}), auth_method="oidc"
    )
    unscoped_plan = _plan_resource(namespace_roles=frozenset())

    assert LocalPolicy().allow(token_approver, Action.STORY_MERGE, unscoped_plan) is False


def test_token_approver_is_denied_decision_answer_under_the_default_resolver() -> None:
    token_approver = Principal(
        subject="erin", roles=frozenset({ROLE_APPROVER}), auth_method="oidc"
    )
    unscoped_plan = _plan_resource(namespace_roles=frozenset())

    assert (
        LocalPolicy().allow(token_approver, Action.DECISION_ANSWER, unscoped_plan)
        is False
    )


def test_token_approver_is_denied_plan_pause_under_the_default_resolver() -> None:
    token_approver = Principal(
        subject="erin", roles=frozenset({ROLE_APPROVER}), auth_method="oidc"
    )
    unscoped_plan = _plan_resource(namespace_roles=frozenset())

    assert LocalPolicy().allow(token_approver, Action.PLAN_PAUSE, unscoped_plan) is False


# --------------------------------------------------------------------------- #
# F: an agent is never a team approver, whatever the resolver says
# --------------------------------------------------------------------------- #


def _agent_bot() -> Principal:
    return Principal(
        subject="bot",
        auth_method="oidc",
        principal_type="agent",
        team_scope=NAMESPACE,
    )


def test_agent_is_denied_story_merge_even_when_the_resolver_grants_approver() -> None:
    assert LocalPolicy().allow(_agent_bot(), Action.STORY_MERGE, TEAM_PLAN) is False


def test_agent_is_denied_decision_answer_even_when_the_resolver_grants_approver() -> None:
    assert LocalPolicy().allow(_agent_bot(), Action.DECISION_ANSWER, TEAM_PLAN) is False


def test_agent_is_denied_plan_pause_even_when_the_resolver_grants_approver() -> None:
    assert LocalPolicy().allow(_agent_bot(), Action.PLAN_PAUSE, TEAM_PLAN) is False


# --------------------------------------------------------------------------- #
# B: through the HTTP surface, a team approver may record a decision
# --------------------------------------------------------------------------- #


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
def enforcement_on(monkeypatch):
    from pipeline import authorization

    monkeypatch.setenv(authorization.ENFORCE_ENV, "on")


@pytest.fixture
def client(key_file, oidc_identity, enforcement_on):
    return TestClient(d.app)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _write_plan(plan_dir: Path, name: str) -> None:
    """A plan owned by the local operator with no delegates."""
    manifest = {
        "repo_root": "/repo",
        "owner": "local-operator",
        "delegates": [],
        "stories": {"ship": {"summary": "ship it", "risk": "low"}},
    }
    (plan_dir / f"{name}.manifest.json").write_text(json.dumps(manifest))


def _decision_files(plan_dir: Path, name: str) -> list[str]:
    """Every file the plan directory holds for ``name``, whose text mentions the question."""
    return [
        path.name
        for path in plan_dir.iterdir()
        if path.name.startswith(name) and "Which database?" in path.read_text()
    ]


def test_team_approver_records_a_decision_on_a_teammates_plan(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir, "alpha")

    response = client.post(
        DECISIONS.format("alpha"),
        json={"story_key": "ship", "question": "Which database?", "answer": "postgres"},
        headers=_bearer("tok-lead"),
    )

    assert response.status_code != 403
    assert _decision_files(plan_dir, "alpha") != []


def test_team_member_gets_403_on_a_decision_on_a_teammates_plan(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir, "alpha")

    response = client.post(
        DECISIONS.format("alpha"),
        json={"story_key": "ship", "question": "Which database?", "answer": "postgres"},
        headers=_bearer("tok-member"),
    )

    assert response.status_code == 403
