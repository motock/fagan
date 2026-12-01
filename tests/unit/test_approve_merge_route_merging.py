"""approve_merge answers 202 while the scheduler lands the story.

``POST .../approve_merge`` records the approval and returns at once. The route
answers 202 with ``status: merging``. A story already done answers 200. The 409
refusals are covered by ``test_approve_merge_route_reasons``; this file pins the
success side and that a refusal still answers 409 through the same route.
"""

import pytest
from fastapi.testclient import TestClient

from app import dashboard as d


class _FakeService:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def approve_merge(self, plan_name, story_key):
        self.calls.append((plan_name, story_key))
        return dict(self.result)


@pytest.fixture
def client():
    return TestClient(d.app)


def _use_service(monkeypatch, result):
    fake = _FakeService(result)
    monkeypatch.setattr(d, "_service", fake)
    return fake


def test_merging_answer_is_202_with_the_approval_body(client, monkeypatch):
    body = {"ok": True, "status": "merging", "story_key": "S1", "approved_sha": "abc"}
    fake = _use_service(monkeypatch, body)

    res = client.post("/api/plans/demo/stories/S1/approve_merge")

    assert res.status_code == 202
    assert res.json() == body
    assert fake.calls == [("demo", "S1")]


def test_paused_merging_answer_is_202_and_says_paused(client, monkeypatch):
    body = {
        "ok": True,
        "status": "merging",
        "story_key": "S1",
        "approved_sha": "abc",
        "paused": True,
    }
    _use_service(monkeypatch, body)

    res = client.post("/api/plans/demo/stories/S1/approve_merge")

    assert res.status_code == 202
    assert res.json()["paused"] is True


def test_done_answer_is_200(client, monkeypatch):
    body = {"ok": True, "status": "done", "story_key": "S1"}
    _use_service(monkeypatch, body)

    res = client.post("/api/plans/demo/stories/S1/approve_merge")

    assert res.status_code == 200
    assert res.json() == body


def test_refused_approval_stays_409_with_its_reason(client, monkeypatch):
    _use_service(monkeypatch, {"ok": False, "error": "Story was never reviewer-approved"})

    res = client.post("/api/plans/demo/stories/S1/approve_merge")

    assert res.status_code == 409
    assert res.json()["detail"]["reason"] == "not_reviewed"


def test_chat_origin_is_still_refused_before_any_approval(client, monkeypatch):
    fake = _use_service(monkeypatch, {"ok": True, "status": "merging"})

    res = client.post(
        "/api/plans/demo/stories/S1/approve_merge",
        headers={"X-Pipeline-Origin": "chat"},
    )

    assert res.status_code in (403, 409)
    assert fake.calls == []
