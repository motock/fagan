"""Setting a story's status to ``done`` also needs ``story:mark_done``.

``set_story_status`` asked only ``story:patch``, and ``done`` is one of the
statuses it accepts. Marking a story done is its own action, ``story:mark_done``
(``mark_story_done``), which a team approver does not hold. So a team approver
who neither owns nor delegates a plan could write ``done`` through
``set_story_status`` while ``mark_story_done`` refused it. The same held for the
reserved ``system:worker`` principal.

The fix narrows one status only: ``done`` additionally asks ``story:mark_done``.
Every other status still needs ``story:patch`` alone. The owner, the delegates
and the local operator are unaffected.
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
from app.identity import ROLE_APPROVER, SYSTEM_WORKER, IdentityError, Principal
from app.oidc import OidcProvider
from pipeline import audit_file, authorization, plan_approval
from pipeline import server as pserver
from pipeline.actor import bind_namespace_roles, bind_principal
from pipeline.namespace_resolver import NAMESPACE_RESOLVER_PLUGIN_ENV, NamespaceAccess
from pipeline.store import FileRecords

REDIRECT_URI = "https://dashboard.example/auth/callback"
ISSUER = "https://issuer.example"
NAMESPACE = "acme/beta"
STATUS = "/api/plans/{}/stories/{}/status"
PLAN = "alpha"
STORY = "ship"
ACTION_MARK_DONE = "story:mark_done"
ACTION_PATCH = "story:patch"

LEAD = Principal(subject="lead", auth_method="oidc")
LEAD_ROLES = frozenset({ROLE_APPROVER})
ALICE = Principal(subject="alice", auth_method="oidc")
DANA = Principal(subject="dana", auth_method="oidc")

_TOKENS = {
    "tok-lead": Principal(subject="lead", auth_method="oidc", roles=frozenset()),
    "tok-alice": Principal(subject="alice", auth_method="oidc"),
}

#: What the stub plugin resolver answers per subject. Anyone else reaches nothing.
_PLUGIN_ACCESSES = {
    "lead": (NamespaceAccess(NAMESPACE, LEAD_ROLES),),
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
    monkeypatch.delenv(authorization.ENFORCE_ENV, raising=False)
    resolver_module._PLUGIN_RESOLVERS.clear()
    monkeypatch.setattr(access_module, "append_host_audit", lambda **kwargs: kwargs)
    yield
    oidc_login.reset_state()
    resolver_module._PLUGIN_RESOLVERS.clear()


@pytest.fixture
def team_resolver(monkeypatch):
    """Register the stub plugin resolver for one test."""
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
        "stories": {
            STORY: {
                "summary": "ship it",
                "risk": "low",
                "backend": "claude",
                "agent_instructions": "Do the thing.\n",
                "status": "in_progress",
            }
        },
    }
    manifest.update(overrides)
    return manifest


def _write_plan(plan_dir: Path, manifest: dict | None = None) -> None:
    (plan_dir / f"{PLAN}.manifest.json").write_text(
        json.dumps(_base_manifest() if manifest is None else manifest)
    )


def _status(plan_dir: Path) -> str:
    stored = json.loads((plan_dir / f"{PLAN}.manifest.json").read_text())
    return stored["stories"][STORY]["status"]


def _audit_records(plan_dir: Path) -> list[dict]:
    path = plan_dir / f"{PLAN}.audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _denials(plan_dir: Path) -> list[dict]:
    path = plan_dir / f"{PLAN}.notifications.jsonl"
    if not path.exists():
        return []
    records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return [r for r in records if r.get("event") == "authorization_denied"]


def _set_as(principal: Principal, status: str, roles: frozenset[str] = frozenset()):
    """Call the service as *principal*, holding *roles* in the plan's namespace."""
    with bind_principal(principal), bind_namespace_roles(roles):
        return pserver.PipelineService().set_story_status(PLAN, STORY, status)


# --------------------------------------------------------------------------- #
# A: over HTTP, a team approver cannot write done (reproducing test)
# --------------------------------------------------------------------------- #


def test_team_approver_gets_403_writing_done_over_http(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir)

    response = client.post(
        STATUS.format(PLAN, STORY),
        json={"status": "done"},
        headers=_bearer("tok-lead"),
    )

    assert response.status_code == 403
    assert _status(plan_dir) == "in_progress"


# --------------------------------------------------------------------------- #
# B: the service refuses a team approver's done with the mark-done action
# --------------------------------------------------------------------------- #


def test_team_approver_is_refused_done_naming_story_mark_done(plan_dir) -> None:
    _write_plan(plan_dir)

    result = _set_as(LEAD, "done", LEAD_ROLES)

    assert result["forbidden"] is True
    assert result["action"] == ACTION_MARK_DONE


# --------------------------------------------------------------------------- #
# C: only done is narrowed: a team approver still sets the other statuses
# --------------------------------------------------------------------------- #


def test_team_approver_sets_parked_over_http(client, plan_dir, team_resolver) -> None:
    _write_plan(plan_dir)

    response = client.post(
        STATUS.format(PLAN, STORY),
        json={"status": "parked"},
        headers=_bearer("tok-lead"),
    )

    assert response.status_code == 200
    assert _status(plan_dir) == "parked"


def test_team_approver_sets_interrupted_over_http(client, plan_dir, team_resolver) -> None:
    _write_plan(plan_dir)

    response = client.post(
        STATUS.format(PLAN, STORY),
        json={"status": "interrupted"},
        headers=_bearer("tok-lead"),
    )

    assert response.status_code == 200
    assert _status(plan_dir) == "interrupted"


# --------------------------------------------------------------------------- #
# D: the owner and a delegate may write done
# --------------------------------------------------------------------------- #


def test_owner_sets_done_and_it_is_stored(plan_dir) -> None:
    _write_plan(plan_dir, _base_manifest(owner="alice"))

    result = _set_as(ALICE, "done")

    assert result == {"ok": True, "story_key": STORY, "status": "done"}
    assert _status(plan_dir) == "done"


def test_delegate_sets_done_and_it_is_stored(plan_dir) -> None:
    _write_plan(plan_dir, _base_manifest(delegates=["dana"]))

    result = _set_as(DANA, "done")

    assert result == {"ok": True, "story_key": STORY, "status": "done"}
    assert _status(plan_dir) == "done"


# --------------------------------------------------------------------------- #
# E: the local operator may write done
# --------------------------------------------------------------------------- #


def test_local_operator_sets_done_and_it_is_stored(plan_dir) -> None:
    _write_plan(plan_dir)

    with bind_principal(None):
        result = pserver.PipelineService().set_story_status(PLAN, STORY, "done")

    assert result == {"ok": True, "story_key": STORY, "status": "done"}
    assert _status(plan_dir) == "done"


# --------------------------------------------------------------------------- #
# F: the reserved worker principal is refused done but keeps parked
# --------------------------------------------------------------------------- #


def test_system_worker_is_refused_done(plan_dir) -> None:
    _write_plan(plan_dir)

    result = _set_as(SYSTEM_WORKER, "done")

    assert result["forbidden"] is True
    assert _status(plan_dir) == "in_progress"


def test_system_worker_still_sets_parked(plan_dir) -> None:
    _write_plan(plan_dir)

    result = _set_as(SYSTEM_WORKER, "parked")

    assert result == {"ok": True, "story_key": STORY, "status": "parked"}
    assert _status(plan_dir) == "parked"


# --------------------------------------------------------------------------- #
# G: an invalid status is still rejected first, with no mark-done denial
# --------------------------------------------------------------------------- #


def test_invalid_status_is_rejected_before_the_mark_done_check(plan_dir) -> None:
    _write_plan(plan_dir)

    result = _set_as(LEAD, "finished", LEAD_ROLES)

    assert result["ok"] is False
    assert "invalid status" in result["error"]
    assert ACTION_MARK_DONE not in json.dumps(_audit_records(plan_dir))
    assert _denials(plan_dir) == []


# --------------------------------------------------------------------------- #
# H: a refused done appends one mark-done denial to the sidecar and audit
# --------------------------------------------------------------------------- #


def test_refused_done_appends_one_mark_done_denial_record(plan_dir) -> None:
    _write_plan(plan_dir)

    _set_as(LEAD, "done", LEAD_ROLES)

    denials = _denials(plan_dir)
    assert len(denials) == 1 and ACTION_MARK_DONE in json.dumps(denials[0])
    outcomes = [(r["action"], r["outcome"]) for r in _audit_records(plan_dir)]
    assert outcomes == [(ACTION_PATCH, "allowed"), (ACTION_MARK_DONE, "denied")]
