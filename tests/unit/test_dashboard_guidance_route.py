"""The guidance settle route answers the held-guidance decision (ftc-08).

``POST /api/plans/{plan}/stories/{story}/guidance/{guidance_id}`` takes
``{"action": "approve" | "dismiss"}``. Requests run through a real
``TestClient`` so the authentication middleware is exercised. The chat origin
is refused before any change, and no answer carries the guidance text.
"""

import json

import pytest
from fastapi.testclient import TestClient

from app import auth
from app import dashboard as d
from app import dashboard_routes_guidance as routes
from pipeline import authorization, plan_approval
from pipeline.plan_approval import canonical_digest
from pipeline.story_guidance import HOLD_PARK_REASON, QUEUED_CAP

_HEADER = "X-Pipeline-Api-Key"
_PLAN = "gp"
_STORY = "S1"
_PR_ID = "github.com:owner/repo:1001"
_TEXT = "please rename foo to bar"
_URL = f"/api/plans/{_PLAN}/stories/{_STORY}/guidance/{_PR_ID}"


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    path = tmp_path / ".dashboard_api_key"
    monkeypatch.setattr(auth, "API_KEY_PATH", path)
    return path


class _AllowAll:
    """The policy boundary: every action is allowed for the dashboard caller."""

    def allow(self, principal, action, resource=None):
        return True


@pytest.fixture
def guidance_dir(plan_dir, monkeypatch):
    """The shared guidance_dir with one approved, parked story holding one guidance entry."""
    monkeypatch.delenv(authorization.ENFORCE_ENV, raising=False)
    monkeypatch.setattr(authorization, "default_authorizer", lambda: _AllowAll())
    monkeypatch.setenv(plan_approval.APPROVAL_ENV, "on")
    story = {
        "summary": "do it",
        "risk": "low",
        "status": "parked",
        "parked_reason": HOLD_PARK_REASON,
        "guidance_ids": [_PR_ID],
        "held_guidance": [
            {
                "guidance_id": _PR_ID,
                "text": _TEXT,
                "author_label": "alice",
                "source": "pr_comment",
                "held_at": "2026-12-16T00:00:00+00:00",
            }
        ],
    }
    manifest = {"repo_root": "/tmp/repo", "stories": {_STORY: story}}
    manifest["approval"] = {
        "status": "approved",
        "digest": canonical_digest(manifest),
        "digest_version": plan_approval.APPROVAL_DIGEST_VERSION,
        "warnings_seen": [],
    }
    (plan_dir / f"{_PLAN}.manifest.json").write_text(json.dumps(manifest))
    return plan_dir


def _client(key_file, origin=None):
    headers = {_HEADER: auth.get_or_create_api_key()}
    if origin is not None:
        headers["X-Pipeline-Origin"] = origin
    return TestClient(d.app, headers=headers)


def _manifest(guidance_dir):
    return json.loads((guidance_dir / f"{_PLAN}.manifest.json").read_text())


def _manifest_text(guidance_dir):
    return (guidance_dir / f"{_PLAN}.manifest.json").read_text()


def _audit_text(guidance_dir):
    path = guidance_dir / f"{_PLAN}.audit.jsonl"
    return path.read_text() if path.exists() else ""


# --------------------------------------------------------------------------- #
# Success and body
# --------------------------------------------------------------------------- #
def test_should_answer_200_with_the_outcome_when_approved(key_file, guidance_dir):
    response = _client(key_file).post(_URL, json={"action": "approve"})

    assert response.status_code == 200
    assert response.json() == {"ok": True, "outcome": "applied"}


def test_should_answer_200_when_dismissed(key_file, guidance_dir):
    response = _client(key_file).post(_URL, json={"action": "dismiss"})

    assert response.status_code == 200
    assert response.json() == {"ok": True, "outcome": "dismissed"}
    assert _manifest(guidance_dir)["stories"][_STORY]["held_guidance"] == []


def test_should_accept_a_guidance_id_containing_slashes_and_colons(key_file, guidance_dir):
    response = _client(key_file).post(_URL, json={"action": "dismiss"})

    assert response.status_code == 200


def test_should_never_return_the_guidance_text(key_file, guidance_dir):
    response = _client(key_file).post(_URL, json={"action": "approve"})

    assert _TEXT not in response.text


def test_should_never_write_the_guidance_text_to_the_audit_log(key_file, guidance_dir):
    _client(key_file).post(_URL, json={"action": "approve"})

    assert _TEXT not in _audit_text(guidance_dir)


# --------------------------------------------------------------------------- #
# Negative cases
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("action", ["apply", "", "ALL", None])
def test_should_answer_400_for_an_unknown_action(key_file, guidance_dir, action):
    before = _manifest_text(guidance_dir)

    response = _client(key_file).post(_URL, json={"action": action})

    assert response.status_code == 400
    assert _manifest_text(guidance_dir) == before


def test_should_answer_404_for_an_unknown_guidance_id(key_file, guidance_dir):
    response = _client(key_file).post(
        f"/api/plans/{_PLAN}/stories/{_STORY}/guidance/github.com:owner/repo:9", json={"action": "approve"}
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Not found"


def test_should_answer_404_for_an_unknown_story(key_file, guidance_dir):
    response = _client(key_file).post(
        f"/api/plans/{_PLAN}/stories/NOPE/guidance/{_PR_ID}", json={"action": "approve"}
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Not found"


def test_should_answer_404_for_an_unknown_plan(key_file, guidance_dir):
    response = _client(key_file).post(
        f"/api/plans/missing/stories/{_STORY}/guidance/{_PR_ID}", json={"action": "approve"}
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Not found"


def test_should_answer_409_with_the_reason_for_a_done_story(key_file, guidance_dir):
    manifest = _manifest(guidance_dir)
    manifest["stories"][_STORY]["status"] = "done"
    (guidance_dir / f"{_PLAN}.manifest.json").write_text(json.dumps(manifest))

    response = _client(key_file).post(_URL, json={"action": "approve"})

    assert response.status_code == 409
    assert response.json()["detail"] == {"reason": "story_closed"}


def test_should_refuse_the_chat_origin_before_any_change(key_file, guidance_dir):
    before = _manifest_text(guidance_dir)

    response = _client(key_file, origin="chat").post(_URL, json={"action": "approve"})

    assert response.status_code == 403
    assert _manifest_text(guidance_dir) == before
    assert _audit_text(guidance_dir) == ""


def test_should_answer_403_when_the_service_refuses_authorization(key_file, monkeypatch):
    monkeypatch.setattr(
        routes, "settle_held_guidance", lambda *a, **kw: {"ok": False, "reason": "not_authorized"}
    )

    response = _client(key_file).post(_URL, json={"action": "approve"})

    assert response.status_code == 403
    assert response.json()["detail"] == "not authorized: plan:approve"


# --------------------------------------------------------------------------- #
# Result mapping (service stubbed at the route boundary)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "reason,status,detail",
    [
        ("not_found", 404, "Not found"),
        ("no_such_story", 404, "Not found"),
        ("no_such_plan", 404, "Not found"),
        ("bad_argument", 400, "invalid guidance decision"),
        ("story_closed", 409, {"reason": "story_closed"}),
        ("locked", 409, {"reason": "locked"}),
    ],
)
def test_should_map_each_refusal_reason_to_its_status(key_file, monkeypatch, reason, status, detail):
    monkeypatch.setattr(
        routes, "settle_held_guidance", lambda *a, **kw: {"ok": False, "reason": reason}
    )

    response = _client(key_file).post(_URL, json={"action": "approve"})

    assert response.status_code == status
    assert response.json()["detail"] == detail


def test_should_not_expose_an_unrecognised_refusal_reason_text(key_file, monkeypatch):
    monkeypatch.setattr(
        routes, "settle_held_guidance", lambda *a, **kw: {"ok": False, "reason": "boom /secret/path"}
    )

    response = _client(key_file).post(_URL, json={"action": "approve"})

    assert "/secret/path" not in response.text


def test_should_answer_409_with_the_reason_for_a_full_queue(key_file, guidance_dir):
    manifest = _manifest(guidance_dir)
    story = manifest["stories"][_STORY]
    story["status"] = "in_progress"
    story.pop("parked_reason")
    story["queued_guidance"] = [
        {
            "guidance_id": f"github.com:owner/repo:{2000 + index}",
            "text": "queued text",
            "author_label": "alice",
            "source": "pr_comment",
            "queued_at": "2026-12-16T00:00:00+00:00",
        }
        for index in range(QUEUED_CAP)
    ]
    (guidance_dir / f"{_PLAN}.manifest.json").write_text(json.dumps(manifest))

    response = _client(key_file).post(_URL, json={"action": "approve"})

    assert response.status_code == 409
    assert response.json()["detail"] == {"reason": "queue_full"}
