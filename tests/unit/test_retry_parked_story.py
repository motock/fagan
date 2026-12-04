"""Re-run a parked story: ``POST /api/plans/{plan}/stories/{story}/retry``.

A team leader who corrects a parked brief with ``patch_story`` still needs the
story sent back to the scheduler. The route asks ``story:patch`` (not
``plan:dispatch``) and does what the park option ``retry`` does: it clears the
park, retry and review records and sets the story ``interrupted``. The brief
and the plan's approval are left alone.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import pipeline.namespace_access as access_module
import pipeline.namespace_resolver as resolver_module
from app import auth, oidc_login
from app import chat as chat_module
from app import dashboard as d
from app.chat_actions import ACTION_TOOLS, PROPOSAL_ONLY_TOOLS
from app.identity import ROLE_APPROVER, IdentityError, Principal
from app.oidc import OidcProvider
from pipeline import audit_file, authorization, plan_approval
from pipeline import server_tools_lifecycle as lifecycle
from pipeline.namespace_resolver import NAMESPACE_RESOLVER_PLUGIN_ENV, NamespaceAccess
from pipeline.plan_approval import canonical_digest
from pipeline.store import FileRecords

NAMESPACE = "acme/beta"
RETRY = "/api/plans/{}/stories/{}/retry"
HEADER = "X-Pipeline-Api-Key"
LEAD_ROLES = frozenset({ROLE_APPROVER})
MEMBER_ROLES = frozenset({"author", "owner"})
PR_URL = "https://github.com/acme/beta/pull/9"

_TOKENS = {
    "tok-lead": Principal(subject="lead", auth_method="oidc", roles=frozenset()),
    "tok-member": Principal(subject="member", auth_method="oidc"),
    "tok-alice": Principal(subject="alice", auth_method="oidc"),
    "tok-stranger": Principal(subject="stranger", auth_method="oidc"),
}

#: What the stub plugin resolver answers per subject. Anyone else reaches nothing.
_PLUGIN_ACCESSES = {
    "lead": (NamespaceAccess(NAMESPACE, LEAD_ROLES),),
    "member": (NamespaceAccess(NAMESPACE, MEMBER_ROLES),),
}


class _StubOidcProvider(OidcProvider):
    """Maps tokens to principals with no network I/O (mirrors the team approver tests)."""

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
    """Register the stub plugin resolver for one test (see test_team_approver_story_patch)."""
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
            redirect_uri="https://dashboard.example/auth/callback",
            issuer="https://issuer.example",
        ),
    )


@pytest.fixture
def enforcement_on(monkeypatch):
    monkeypatch.setenv(authorization.ENFORCE_ENV, "on")


@pytest.fixture
def operator_client(key_file, enforcement_on, monkeypatch):
    """The local operator: the dashboard shared key, no OIDC identity."""
    monkeypatch.setenv(plan_approval.APPROVAL_ENV, "on")
    return TestClient(d.app, headers={HEADER: auth.get_or_create_api_key()})


@pytest.fixture
def client(key_file, oidc_identity, enforcement_on, monkeypatch):
    monkeypatch.setenv(plan_approval.APPROVAL_ENV, "on")
    return TestClient(d.app)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _base_manifest(**overrides) -> dict:
    """A plan owned by the local operator with no delegates and one story."""
    manifest = {
        "repo_root": "/repo",
        "context": {},
        "role_config": {"reviewer": "local-operator"},
        "owner": "local-operator",
        "delegates": [],
        "ingested_by": "local-operator",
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


def _parked_manifest(**overrides) -> dict:
    """``_base_manifest`` with the story parked, carrying its park and retry records."""
    manifest = _base_manifest(**overrides)
    manifest["stories"]["ship"].update(
        status="parked",
        parked_reason="gate failed twice",
        rework_attempts=2,
        pr_url=PR_URL,
    )
    return manifest


def _write_plan(plan_dir: Path, name: str, manifest: dict) -> None:
    (plan_dir / f"{name}.manifest.json").write_text(json.dumps(manifest))


def _write_approved(plan_dir: Path, name: str, manifest: dict) -> None:
    """Store ``manifest`` with an approval whose digest matches its content."""
    manifest["approval"] = {
        "status": "approved",
        "digest": canonical_digest(manifest),
        "digest_version": plan_approval.APPROVAL_DIGEST_VERSION,
        "warnings_seen": [],
    }
    _write_plan(plan_dir, name, manifest)


def _stored(plan_dir: Path, name: str = "alpha") -> dict:
    return json.loads((plan_dir / f"{name}.manifest.json").read_text())


def _story(plan_dir: Path, name: str = "alpha") -> dict:
    return _stored(plan_dir, name)["stories"]["ship"]


def _records(plan_dir: Path, name: str = "alpha") -> list[dict]:
    path = plan_dir / f"{name}.notifications.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# --------------------------------------------------------------------------- #
# A: a team approver re-runs a parked story on a teammate's plan
# --------------------------------------------------------------------------- #


def test_team_approver_gets_200_re_running_a_parked_story(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())

    response = client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-lead"))

    assert response.status_code == 200


def test_team_approver_re_run_sets_the_story_interrupted(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())

    client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-lead"))

    assert _story(plan_dir)["status"] == "interrupted"


# --------------------------------------------------------------------------- #
# B: the re-run clears the park and retry records and keeps the rest
# --------------------------------------------------------------------------- #


def test_re_run_deletes_the_parked_reason(client, plan_dir, team_resolver) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())

    client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-lead"))

    assert "parked_reason" not in _story(plan_dir)


def test_re_run_deletes_the_rework_attempts(client, plan_dir, team_resolver) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())

    client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-lead"))

    assert "rework_attempts" not in _story(plan_dir)


def test_re_run_keeps_the_pull_request_url(client, plan_dir, team_resolver) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())

    client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-lead"))

    assert _story(plan_dir)["pr_url"] == PR_URL


# --------------------------------------------------------------------------- #
# C: the brief is untouched, so the plan's approval is kept
# --------------------------------------------------------------------------- #


def test_re_run_keeps_an_approved_plan_approved(
    client, plan_dir, team_resolver
) -> None:
    _write_approved(plan_dir, "alpha", _parked_manifest())

    client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-lead"))

    assert _stored(plan_dir)["approval"]["status"] == "approved"


def test_re_run_reports_that_it_did_not_reset_the_approval(
    client, plan_dir, team_resolver
) -> None:
    _write_approved(plan_dir, "alpha", _parked_manifest())

    response = client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-lead"))

    assert response.json()["approval_reset"] is False


# --------------------------------------------------------------------------- #
# D: negative, authorization
# --------------------------------------------------------------------------- #


def test_team_member_gets_403_re_running_a_parked_story(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())

    response = client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-member"))

    assert response.status_code == 403


def test_team_member_re_run_leaves_the_story_parked(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())

    client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-member"))

    assert _story(plan_dir)["status"] == "parked"


def test_caller_with_no_access_to_the_namespace_gets_403(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())

    response = client.post(
        RETRY.format("alpha", "ship"), headers=_bearer("tok-stranger")
    )

    assert response.status_code == 403


def test_caller_with_no_access_to_the_namespace_leaves_the_story_parked(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())

    client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-stranger"))

    assert _story(plan_dir)["status"] == "parked"


def test_403_body_does_not_reveal_whether_the_story_is_parked(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())
    parked = client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-member"))
    _write_plan(
        plan_dir,
        "alpha",
        _base_manifest(stories={"ship": {"summary": "s", "status": "todo"}}),
    )
    not_parked = client.post(
        RETRY.format("alpha", "ship"), headers=_bearer("tok-member")
    )

    assert parked.json() == not_parked.json()


# --------------------------------------------------------------------------- #
# E: negative, state and lookup
# --------------------------------------------------------------------------- #


def test_todo_story_answers_409_not_parked(operator_client, plan_dir) -> None:
    _write_plan(
        plan_dir,
        "alpha",
        _base_manifest(stories={"ship": {"summary": "s", "status": "todo"}}),
    )

    response = operator_client.post(RETRY.format("alpha", "ship"))

    assert response.status_code == 409


def test_todo_story_409_body_is_exactly_not_parked(operator_client, plan_dir) -> None:
    _write_plan(
        plan_dir,
        "alpha",
        _base_manifest(stories={"ship": {"summary": "s", "status": "todo"}}),
    )

    response = operator_client.post(RETRY.format("alpha", "ship"))

    assert response.json() == {"ok": False, "error": "not_parked"}


def test_todo_story_is_unchanged_by_a_refused_re_run(operator_client, plan_dir) -> None:
    before = _base_manifest(stories={"ship": {"summary": "s", "status": "todo"}})
    _write_plan(plan_dir, "alpha", before)

    operator_client.post(RETRY.format("alpha", "ship"))

    assert _story(plan_dir) == before["stories"]["ship"]


def test_done_story_answers_409_not_parked(operator_client, plan_dir) -> None:
    _write_plan(
        plan_dir,
        "alpha",
        _base_manifest(stories={"ship": {"summary": "s", "status": "done"}}),
    )

    response = operator_client.post(RETRY.format("alpha", "ship"))

    assert response.json() == {"ok": False, "error": "not_parked"}


def test_unknown_story_answers_404(operator_client, plan_dir) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())

    response = operator_client.post(RETRY.format("alpha", "ghost"))

    assert response.status_code == 404


def test_unknown_plan_answers_404(operator_client, plan_dir) -> None:
    response = operator_client.post(RETRY.format("nope", "ship"))

    assert response.status_code == 404


def test_malformed_story_key_answers_404(operator_client, plan_dir) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())

    response = operator_client.post(RETRY.format("alpha", "bad%20key!"))

    assert response.status_code == 404


def test_malformed_story_key_writes_nothing(operator_client, plan_dir) -> None:
    before = _parked_manifest()
    _write_plan(plan_dir, "alpha", before)

    operator_client.post(RETRY.format("alpha", "bad%20key!"))

    assert _stored(plan_dir) == before


# --------------------------------------------------------------------------- #
# F: positive, every caller the widening covers
# --------------------------------------------------------------------------- #


def test_plan_owner_gets_200_re_running_a_parked_story(client, plan_dir) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest(owner="alice"))

    response = client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-alice"))

    assert response.status_code == 200


def test_delegate_gets_200_re_running_a_parked_story(client, plan_dir) -> None:
    _write_plan(
        plan_dir, "alpha", _parked_manifest(owner="alice", delegates=["member"])
    )

    response = client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-member"))

    assert response.status_code == 200


def test_local_operator_gets_200_re_running_a_parked_story(
    operator_client, plan_dir
) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())

    response = operator_client.post(RETRY.format("alpha", "ship"))

    assert response.status_code == 200


# --------------------------------------------------------------------------- #
# G: audit and notice
# --------------------------------------------------------------------------- #


def test_allowed_re_run_appends_one_manual_unblock_notice(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())

    client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-lead"))

    notices = [
        r for r in _records(plan_dir) if r.get("event") == "story_unparked_manually"
    ]
    assert len(notices) == 1


def test_allowed_re_run_notice_names_the_story(client, plan_dir, team_resolver) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())

    client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-lead"))

    notice = next(
        r for r in _records(plan_dir) if r.get("event") == "story_unparked_manually"
    )
    assert notice["story_key"] == "ship"


def test_refused_re_run_appends_one_denial_naming_story_patch(
    client, plan_dir, team_resolver
) -> None:
    _write_plan(plan_dir, "alpha", _parked_manifest())

    client.post(RETRY.format("alpha", "ship"), headers=_bearer("tok-member"))

    denials = [
        r for r in _records(plan_dir) if r.get("event") == "authorization_denied"
    ]
    assert len(denials) == 1 and "story:patch" in json.dumps(denials[0])


# --------------------------------------------------------------------------- #
# H: the chat proposes it and can never send it itself
# --------------------------------------------------------------------------- #


def test_retry_parked_story_is_an_action_tool() -> None:
    assert "retry_parked_story" in ACTION_TOOLS


def test_retry_parked_story_is_proposed_with_plan_and_story_params() -> None:
    assert PROPOSAL_ONLY_TOOLS["retry_parked_story"]["params"] == {
        "plan_name": "str",
        "story_key": "str",
    }


def test_retry_parked_story_is_named_in_the_system_prompt_tool_list() -> None:
    assert "retry_parked_story (" in chat_module._available_tools_sentence()


def test_chat_cannot_send_retry_parked_story_itself() -> None:
    assert "retry_parked_story" not in chat_module.TOOLS


# --------------------------------------------------------------------------- #
# I: the function is an HTTP-only operation, not an MCP tool
# --------------------------------------------------------------------------- #


def test_retry_parked_story_is_not_an_mcp_tool() -> None:
    assert lifecycle.retry_parked_story not in lifecycle.TOOLS
