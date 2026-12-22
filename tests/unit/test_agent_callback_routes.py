"""sigsrc-06: token-authenticated agent completion callback.

``POST /agent-callback/v1/done`` sits outside the tenant-data prefixes, so it
authenticates only by the one-time token. The routing tests stub the token
consume and the bus; the token-semantics tests run the real ``consume`` against
a tmp file-backed plan store (the process store reads ``PLAN_DIR``, so this is
the store the production path uses; an in-memory store would need a patch on
``pipeline.server``).
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import agent_callback_routes as routes
from app import dashboard
from pipeline import agent_callback_token as act
from pipeline import audit, event_wiring, persistence, scan_cadence
from pipeline.actor import current_namespace

PATH = "/agent-callback/v1/done"
PLAN = "plan-a"
STORY = "story-1"
STORY_2 = "story-2"
ATTEMPT = 1
NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
TOO_LARGE = 2049


class RecordingBus:
    """Bus stand-in: records every publish."""

    def __init__(self) -> None:
        self.published: list[dict] = []

    def publish(self, event: dict) -> None:
        self.published.append(event)


class RaisingBus(RecordingBus):
    """A bus whose publish always fails with a message that must not be logged."""

    def publish(self, event: dict) -> None:
        raise RuntimeError("bus down: secret-detail-999")


class ConsumeStub:
    """Stands in for ``agent_callback_token.consume`` and records each call."""

    def __init__(self, outcome: str) -> None:
        self.outcome = outcome
        self.calls: list[tuple[str, str, int, object]] = []
        self.namespaces: list[str] = []

    def __call__(self, plan_name, story_key, attempt, presented, **_kwargs) -> str:
        self.calls.append((plan_name, story_key, attempt, presented))
        self.namespaces.append(current_namespace())
        return self.outcome


@pytest.fixture(autouse=True)
def _fresh_limiter_and_enabled(monkeypatch):
    """Each test starts with an unused limiter and the setting on."""
    monkeypatch.setattr(routes, "_limiter", None)
    monkeypatch.setattr(scan_cadence, "signals_at_source_enabled", lambda *a, **k: True)


@pytest.fixture
def client() -> TestClient:
    """A client with NO API key header: this route authenticates by token only."""
    test_client = TestClient(dashboard.app)
    test_client.headers.pop("X-Pipeline-Api-Key", None)
    return test_client


@pytest.fixture(autouse=True)
def audit_records(monkeypatch) -> list[dict]:
    """Record audit calls in place of the file audit log, which serves the default namespace only."""
    records: list[dict] = []

    def _record(plan_name, *, action, outcome, target=None, detail=None):
        records.append({"plan": plan_name, "action": action, "outcome": outcome, "target": target})

    monkeypatch.setattr(audit, "record_audit", _record)
    return records


@pytest.fixture
def bus(monkeypatch) -> RecordingBus:
    recording = RecordingBus()
    monkeypatch.setattr(event_wiring, "get_bus", lambda: recording)
    return recording


@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    """Tmp file-backed plan store that the real ``consume`` reads and burns."""
    directory = tmp_path / "plans"
    directory.mkdir()
    monkeypatch.setattr("pipeline.store.PLAN_DIR", directory)
    monkeypatch.setattr(persistence, "PLAN_DIR", directory)
    return directory


@pytest.fixture
def stub_consume(monkeypatch):
    """Factory: replace ``consume`` with a stub that returns *outcome*."""

    def _install(outcome: str) -> ConsumeStub:
        stub = ConsumeStub(outcome)
        monkeypatch.setattr(act, "consume", stub)
        return stub

    return _install


def _seed(plan_dir, *, minted_at=None, status="in_progress", story=STORY, plan=PLAN) -> str:
    """Write a plan with one story holding a freshly minted token; return the token."""
    token, record = act.mint(ATTEMPT, minted_at or datetime.now(UTC))
    story_record = {"status": status, act.STORY_FIELD: record}
    (plan_dir / f"{plan}.manifest.json").write_text(json.dumps({"stories": {story: story_record}}))
    return token


def _body(token: str, **overrides) -> dict:
    body = {"namespace": None, "plan": PLAN, "story_key": STORY, "attempt": ATTEMPT, "token": token}
    body.update(overrides)
    return body


def _post(client: TestClient, body: dict):
    return client.post(PATH, json=body)


def _post_raw(client: TestClient, raw: bytes):
    return client.post(PATH, content=raw, headers={"Content-Type": "application/json"})


def _post_n_times(client: TestClient, count: int, body: dict) -> None:
    """Setup helper: send *count* identical requests and discard the answers."""
    for _ in range(count):
        _post(client, body)


# ---------------------------------------------------------------------------
# Routing: consume and bus stubbed
# ---------------------------------------------------------------------------


def test_disabled_setting_answers_404_and_never_consumes(client, stub_consume, monkeypatch):
    stub = stub_consume("accepted")
    monkeypatch.setattr(scan_cadence, "signals_at_source_enabled", lambda *a, **k: False)

    response = _post(client, _body("any-token"))

    assert (response.status_code, response.json(), stub.calls) == (404, {"detail": "Not Found"}, [])


def test_disabled_setting_answers_404_before_the_body_is_read(client, monkeypatch):
    monkeypatch.setattr(scan_cadence, "signals_at_source_enabled", lambda *a, **k: False)

    response = _post_raw(client, b"x" * TOO_LARGE)

    assert response.status_code == 404


def test_valid_token_answers_202(client, stub_consume, bus):
    stub_consume("accepted")

    response = _post(client, _body("tok"))

    assert (response.status_code, response.json()) == (202, {"ok": True})


def test_valid_token_consumes_once_with_the_presented_token(client, stub_consume, bus):
    stub = stub_consume("accepted")

    _post(client, _body("tok"))

    assert stub.calls == [(PLAN, STORY, ATTEMPT, "tok")]


def test_consume_runs_inside_the_body_namespace(client, stub_consume, bus):
    stub = stub_consume("accepted")

    _post(client, _body("tok", namespace="acme"))

    assert stub.namespaces == ["acme"]


def test_accepted_token_publishes_one_agent_done_with_namespace_and_attempt(client, stub_consume, bus):
    stub_consume("accepted")

    _post(client, _body("tok", namespace="acme"))

    event = bus.published[0]
    assert (len(bus.published), event["type"], event["namespace"], event["payload"]) == (
        1,
        "agent_done",
        "acme",
        {"source": "callback", "attempt": ATTEMPT},
    )


def test_null_namespace_publishes_agent_done_on_the_default_namespace(client, stub_consume, bus):
    stub_consume("accepted")

    _post(client, _body("tok", namespace=None))

    assert "namespace" not in bus.published[0]


def test_default_namespace_publishes_agent_done_without_a_namespace_stamp(client, stub_consume, bus):
    stub_consume("accepted")

    _post(client, _body("tok", namespace="default"))

    assert "namespace" not in bus.published[0]


def test_default_and_null_namespace_share_one_event_id(client, stub_consume, bus):
    stub_consume("accepted")

    _post(client, _body("tok", namespace="default"))
    _post(client, _body("tok", namespace=None))

    assert bus.published[0]["event_id"] == bus.published[1]["event_id"]


def test_consume_runs_inside_the_default_namespace_for_a_default_body(client, stub_consume, bus):
    stub = stub_consume("accepted")

    _post(client, _body("tok", namespace="default"))

    assert stub.namespaces == ["default"]


def test_agent_done_event_id_is_the_sha256_of_the_attempt_identity(client, stub_consume, bus):
    stub_consume("accepted")

    _post(client, _body("tok", namespace="acme"))

    expected = hashlib.sha256(f"agent_done:acme:{PLAN}:{STORY}:{ATTEMPT}".encode()).hexdigest()
    assert bus.published[0]["event_id"] == expected


def test_publish_failure_after_burn_still_answers_202(client, stub_consume, monkeypatch):
    stub_consume("accepted")
    monkeypatch.setattr(event_wiring, "get_bus", lambda: RaisingBus())

    response = _post(client, _body("tok"))

    assert response.status_code == 202


def test_publish_failure_logs_the_exception_class_only(client, stub_consume, monkeypatch, caplog):
    stub_consume("accepted")
    monkeypatch.setattr(event_wiring, "get_bus", lambda: RaisingBus())

    _post(client, _body("tok"))

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and r.name == routes.__name__]
    assert (len(warnings), warnings[0].error, "secret-detail-999" in caplog.text) == (1, "RuntimeError", False)


def test_busy_consume_answers_503(client, stub_consume, bus):
    stub_consume("busy")

    response = _post(client, _body("tok"))

    assert (response.status_code, response.json()) == (503, {"detail": "try again"})


def test_busy_consume_publishes_nothing(client, stub_consume, bus):
    stub_consume("busy")

    _post(client, _body("tok"))

    assert bus.published == []


def test_refused_consume_answers_404(client, stub_consume, bus):
    stub_consume("refused")

    response = _post(client, _body("tok"))

    assert (response.status_code, response.json()) == (404, {"detail": "Not Found"})


def test_refused_consume_publishes_nothing(client, stub_consume, bus):
    stub_consume("refused")

    _post(client, _body("tok"))

    assert bus.published == []


def test_fourth_request_in_a_minute_answers_429_when_limit_is_three(client, stub_consume, monkeypatch):
    stub_consume("refused")
    monkeypatch.setattr(routes, "REQUESTS_PER_MINUTE", 3)
    _post_n_times(client, 3, _body("tok"))

    response = _post(client, _body("tok"))

    assert (response.status_code, response.json()) == (429, {"detail": "too many requests"})


def test_eleventh_refused_attempt_in_a_minute_answers_404(client, stub_consume, bus):
    stub_consume("refused")
    _post_n_times(client, routes.FAILED_ATTEMPTS_PER_MINUTE, _body("tok"))

    response = _post(client, _body("tok"))

    assert (response.status_code, response.json()) == (404, {"detail": "Not Found"})


def test_spent_story_bucket_answers_like_an_unknown_story(client, plan_dir, bus, audit_records):
    _seed(plan_dir)
    count = routes.FAILED_ATTEMPTS_PER_MINUTE + 1

    spent = [(r.status_code, r.json()) for r in (_post(client, _body("wrong-token-xyz")) for _ in range(count))]
    unknown = [
        (r.status_code, r.json())
        for r in (_post(client, _body("wrong-token-xyz", plan="no-such-plan")) for _ in range(count))
    ]

    assert spent == unknown


def test_correct_token_after_a_spent_bucket_still_answers_202(client, plan_dir, bus, audit_records):
    token = _seed(plan_dir)
    _post_n_times(client, routes.FAILED_ATTEMPTS_PER_MINUTE + 1, _body("wrong-token-xyz"))

    response = _post(client, _body(token))

    assert (response.status_code, len(bus.published)) == (202, 1)


def test_spent_story_bucket_logs_without_the_story_or_token(client, plan_dir, bus, audit_records, caplog):
    caplog.set_level(logging.WARNING)
    _seed(plan_dir)
    _post_n_times(client, routes.FAILED_ATTEMPTS_PER_MINUTE + 1, _body("wrong-token-xyz"))

    spent_logs = [r for r in caplog.records if r.getMessage() == "agent callback refusal bucket spent"]
    assert (len(spent_logs), STORY in caplog.text, "wrong-token-xyz" in caplog.text) == (1, False, False)


def test_rate_limited_request_logs_a_warning_without_the_token(client, stub_consume, bus, monkeypatch, caplog):
    stub_consume("refused")
    monkeypatch.setattr(routes, "REQUESTS_PER_MINUTE", 1)
    _post(client, _body("tok"))

    _post(client, _body("secret-token-abc"))

    limited = [r for r in caplog.records if r.name == routes.__name__ and r.levelno == logging.WARNING]
    assert (len(limited) == 1, "secret-token-abc" in caplog.text) == (True, False)


def test_foreign_host_header_answers_403(client, stub_consume, bus):
    stub = stub_consume("accepted")

    response = client.post(PATH, json=_body("tok"), headers={"Host": "attacker.example"})

    assert (response.status_code, stub.calls) == (403, [])


def test_route_is_absent_from_the_openapi_document(client):
    assert PATH not in dashboard.app.openapi()["paths"]


def test_route_is_registered_on_the_dashboard_app(client):
    registered = [getattr(route, "path", None) for route in dashboard.app.routes]

    assert PATH in registered


# ---------------------------------------------------------------------------
# Body validation: every malformed body is 400 with one generic answer
# ---------------------------------------------------------------------------


def test_malformed_json_answers_400(client, stub_consume, bus):
    response = _post_raw(client, b"{not json")

    assert (response.status_code, response.json()) == (400, {"detail": "invalid request"})


def test_missing_token_field_answers_400(client, stub_consume, bus):
    body = _body("tok")
    del body["token"]

    response = _post(client, body)

    assert (response.status_code, response.json()) == (400, {"detail": "invalid request"})


def test_extra_field_answers_400(client, stub_consume, bus):
    response = _post(client, _body("tok", extra="x"))

    assert response.status_code == 400


def test_boolean_attempt_answers_400(client, stub_consume, bus):
    response = _post(client, _body("tok", attempt=True))

    assert response.status_code == 400


def test_negative_attempt_answers_400(client, stub_consume, bus):
    response = _post(client, _body("tok", attempt=-1))

    assert response.status_code == 400


def test_path_traversal_plan_name_answers_400(client, stub_consume, bus):
    response = _post(client, _body("tok", plan="../x"))

    assert response.status_code == 400


def test_invalid_namespace_answers_400(client, stub_consume, bus):
    response = _post(client, _body("tok", namespace="../x"))

    assert response.status_code == 400


def test_empty_token_answers_400(client, stub_consume, bus):
    response = _post(client, _body(""))

    assert response.status_code == 400


def test_token_longer_than_128_characters_answers_400(client, stub_consume, bus):
    response = _post(client, _body("t" * 129))

    assert response.status_code == 400


def test_body_of_2048_bytes_is_parsed_not_refused_as_too_large(client, stub_consume, bus):
    response = _post_raw(client, b" " * 2048)

    assert response.status_code == 400


def test_body_of_2049_bytes_answers_413(client, stub_consume, bus):
    response = _post_raw(client, b" " * TOO_LARGE)

    assert response.status_code == 413


@pytest.mark.parametrize("plan", ["host", "a..b", "_x", "p" * 200, "plan-a\n"])
def test_plan_name_the_store_refuses_answers_400_and_never_consumes(client, stub_consume, bus, plan):
    stub = stub_consume("accepted")

    response = _post(client, _body("tok", plan=plan))

    assert (response.status_code, response.json(), stub.calls) == (400, {"detail": "invalid request"}, [])


@pytest.mark.parametrize("story_key", ["a..b", "_x", "p" * 200, "story-1\n"])
def test_story_key_the_store_refuses_answers_400_and_never_consumes(client, stub_consume, bus, story_key):
    stub = stub_consume("accepted")

    response = _post(client, _body("tok", story_key=story_key))

    assert (response.status_code, response.json(), stub.calls) == (400, {"detail": "invalid request"}, [])


def test_story_key_host_is_accepted(client, stub_consume, bus):
    stub_consume("accepted")

    response = _post(client, _body("tok", story_key="host"))

    assert (response.status_code, response.json()) == (202, {"ok": True})


def test_deeply_nested_json_answers_400(client, stub_consume, bus):
    response = _post_raw(client, b"[" * 2048)

    assert (response.status_code, response.json()) == (400, {"detail": "invalid request"})


def test_attempt_at_the_maximum_answers_202(client, stub_consume, bus):
    stub_consume("accepted")

    response = _post(client, _body("tok", attempt=routes.MAX_ATTEMPT))

    assert (response.status_code, response.json()) == (202, {"ok": True})


def test_attempt_above_the_maximum_answers_400_and_never_consumes(client, stub_consume, bus):
    stub = stub_consume("accepted")

    response = _post(client, _body("tok", attempt=routes.MAX_ATTEMPT + 1))

    assert (response.status_code, stub.calls) == (400, [])


# ---------------------------------------------------------------------------
# Request shape: refused before the body is read or the store is touched
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("content_type", ["text/plain", "application/x-www-form-urlencoded"])
def test_non_json_content_type_answers_400_and_never_consumes(client, stub_consume, bus, content_type):
    stub = stub_consume("accepted")

    response = client.post(PATH, content=json.dumps(_body("tok")), headers={"Content-Type": content_type})

    assert (response.status_code, stub.calls) == (400, [])


def test_missing_content_type_answers_400_and_never_consumes(client, stub_consume, bus):
    stub = stub_consume("accepted")

    response = client.post(PATH, content=json.dumps(_body("tok")))

    assert (response.status_code, stub.calls) == (400, [])


def test_json_content_type_with_charset_answers_202(client, stub_consume, bus):
    stub_consume("accepted")

    response = client.post(
        PATH, content=json.dumps(_body("tok")), headers={"Content-Type": "application/json; charset=utf-8"}
    )

    assert response.status_code == 202


def test_upper_case_json_content_type_answers_202(client, stub_consume, bus):
    stub_consume("accepted")

    response = client.post(PATH, content=json.dumps(_body("tok")), headers={"Content-Type": "APPLICATION/JSON"})

    assert response.status_code == 202


def test_origin_header_answers_400_and_never_consumes(client, stub_consume, bus):
    stub = stub_consume("accepted")

    response = client.post(PATH, json=_body("tok"), headers={"Origin": "https://evil.example"})

    assert (response.status_code, stub.calls) == (400, [])


def test_forwarded_for_header_answers_400_and_never_consumes(client, stub_consume, bus):
    stub = stub_consume("accepted")

    response = client.post(PATH, json=_body("tok"), headers={"X-Forwarded-For": "203.0.113.7"})

    assert (response.status_code, stub.calls) == (400, [])


def test_forwarded_header_answers_400_and_never_consumes(client, stub_consume, bus):
    stub = stub_consume("accepted")

    response = client.post(PATH, json=_body("tok"), headers={"Forwarded": "for=203.0.113.7"})

    assert (response.status_code, stub.calls) == (400, [])


def test_origin_header_with_setting_off_answers_404(client, stub_consume, bus, monkeypatch):
    stub = stub_consume("accepted")
    monkeypatch.setattr(scan_cadence, "signals_at_source_enabled", lambda *a, **k: False)

    response = client.post(PATH, json=_body("tok"), headers={"Origin": "https://evil.example"})

    assert (response.status_code, stub.calls) == (404, [])


def test_request_shaped_like_the_exit_wrapper_answers_202(client, stub_consume, bus):
    stub_consume("accepted")

    response = _post_raw(client, json.dumps(_body("tok")).encode())

    assert response.status_code == 202


def test_request_shape_rejection_logs_reason_without_the_header_value(client, stub_consume, bus, caplog):
    stub_consume("accepted")

    client.post(PATH, json=_body("tok"), headers={"Origin": "https://origin-marker-7f3a.invalid"})

    rejected = [r for r in caplog.records if r.name == routes.__name__ and r.levelno == logging.WARNING]
    assert (len(rejected), rejected[0].reason, "origin-marker-7f3a" in caplog.text) == (1, "origin", False)


# ---------------------------------------------------------------------------
# Real consume against the tmp plan store
# ---------------------------------------------------------------------------


def test_valid_token_on_the_real_app_publishes_agent_done(client, plan_dir, bus, audit_records):
    token = _seed(plan_dir)

    response = _post(client, _body(token))

    assert (response.status_code, len(bus.published), bus.published[0]["story_key"]) == (202, 1, STORY)


def test_replayed_token_answers_404_and_publishes_once(client, plan_dir, bus, audit_records):
    token = _seed(plan_dir)
    _post(client, _body(token))

    response = _post(client, _body(token))

    assert (response.status_code, len(bus.published)) == (404, 1)


def test_expired_token_answers_404(client, plan_dir, bus, audit_records):
    token = _seed(plan_dir, minted_at=datetime.now(UTC) - timedelta(seconds=act.TOKEN_TTL_SECONDS + 60))

    response = _post(client, _body(token))

    assert (response.status_code, response.json()) == (404, {"detail": "Not Found"})


def test_token_minted_for_another_story_answers_404(client, plan_dir, bus, audit_records):
    _, own_record = act.mint(ATTEMPT, datetime.now(UTC))
    other_token, other_record = act.mint(ATTEMPT, datetime.now(UTC))
    stories = {
        STORY: {"status": "in_progress", act.STORY_FIELD: own_record},
        "story-2": {"status": "in_progress", act.STORY_FIELD: other_record},
    }
    (plan_dir / f"{PLAN}.manifest.json").write_text(json.dumps({"stories": stories}))

    response = _post(client, _body(other_token))

    assert response.status_code == 404


def test_story_not_in_progress_answers_404(client, plan_dir, bus, audit_records):
    token = _seed(plan_dir, status="done")

    response = _post(client, _body(token))

    assert response.status_code == 404


def test_wrong_token_answers_404(client, plan_dir, bus, audit_records):
    _seed(plan_dir)

    response = _post(client, _body("not-the-token"))

    assert response.status_code == 404


def test_unknown_plan_answers_404_with_the_same_body_as_a_wrong_token(client, plan_dir, bus, audit_records):
    _seed(plan_dir)
    wrong_token = _post(client, _body("not-the-token"))

    unknown_plan = _post(client, _body("not-the-token", plan="no-such-plan"))

    assert (unknown_plan.status_code, unknown_plan.json()) == (wrong_token.status_code, wrong_token.json())


def test_accepted_token_audits_outcome_accepted(client, plan_dir, bus, audit_records):
    token = _seed(plan_dir)

    _post(client, _body(token))

    assert audit_records == [
        {"plan": PLAN, "action": "agent_callback", "outcome": "accepted", "target": {"story": STORY, "attempt": ATTEMPT}}
    ]


def test_refused_token_audits_outcome_refused(client, plan_dir, bus, audit_records):
    _seed(plan_dir)

    _post(client, _body("not-the-token"))

    assert [record["outcome"] for record in audit_records] == ["refused"]


def test_logs_and_audit_never_contain_the_token_or_its_digest(client, plan_dir, bus, audit_records, caplog):
    caplog.set_level(logging.DEBUG)
    token = _seed(plan_dir)
    digest = hashlib.sha256(token.encode()).hexdigest()

    _post(client, _body(token))

    audit_text = json.dumps(audit_records)
    assert (token in caplog.text, digest in caplog.text, token in audit_text, digest in audit_text) == (
        False,
        False,
        False,
        False,
    )


# ---------------------------------------------------------------------------
# Unknown namespace or plan: an unauthenticated caller must leave no trace
# ---------------------------------------------------------------------------


def test_unknown_namespace_and_plan_write_no_audit_and_no_files(client, plan_dir, bus, audit_records, tmp_path):
    _seed(plan_dir)
    before = sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*"))

    response = _post(client, _body("not-the-token", namespace="tenant-a", plan="no-such-plan"))

    after = sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*"))
    assert (response.status_code, audit_records, bus.published, after) == (404, [], [], before)


def test_unknown_target_outcome_answers_404_with_the_not_found_body(client, stub_consume, bus):
    stub_consume("unknown")

    response = _post(client, _body("not-the-token"))

    assert (response.status_code, response.json()) == (404, {"detail": "Not Found"})


def test_unknown_target_outcome_audits_nothing(client, stub_consume, bus, audit_records):
    stub_consume("unknown")

    _post(client, _body("not-the-token"))

    assert audit_records == []


# ---------------------------------------------------------------------------
# Refusals are charged to the named story, never to the shared client address
# ---------------------------------------------------------------------------


def _seed_two_stories(plan_dir) -> str:
    """Write a plan with two in-progress stories; return the token for ``STORY_2``."""
    now = datetime.now(UTC)
    _, own_record = act.mint(ATTEMPT, now)
    token_2, record_2 = act.mint(ATTEMPT, now)
    stories = {
        STORY: {"status": "in_progress", act.STORY_FIELD: own_record},
        STORY_2: {"status": "in_progress", act.STORY_FIELD: record_2},
    }
    (plan_dir / f"{PLAN}.manifest.json").write_text(json.dumps({"stories": stories}))
    return token_2


def test_ten_wrong_tokens_then_the_correct_token_answers_202(client, plan_dir, bus, audit_records):
    token = _seed(plan_dir)
    _post_n_times(client, routes.FAILED_ATTEMPTS_PER_MINUTE, _body("not-the-token"))

    response = _post(client, _body(token))

    assert (response.status_code, len(bus.published)) == (202, 1)


def test_ten_wrong_tokens_for_one_story_do_not_block_a_second_story(client, plan_dir, bus, audit_records):
    token_2 = _seed_two_stories(plan_dir)
    _post_n_times(client, routes.FAILED_ATTEMPTS_PER_MINUTE, _body("not-the-token"))

    response = _post(client, _body(token_2, story_key=STORY_2))

    assert (response.status_code, [event["story_key"] for event in bus.published]) == (202, [STORY_2])


def test_eleventh_wrong_token_for_one_story_answers_404_and_audits_only_the_first_ten(
    client, plan_dir, bus, audit_records
):
    _seed(plan_dir)
    _post_n_times(client, routes.FAILED_ATTEMPTS_PER_MINUTE, _body("not-the-token"))

    response = _post(client, _body("not-the-token"))

    assert (response.status_code, response.json(), len(audit_records), {r["outcome"] for r in audit_records}) == (
        404,
        {"detail": "Not Found"},
        routes.FAILED_ATTEMPTS_PER_MINUTE,
        {"refused"},
    )


def test_eleven_posts_naming_an_unknown_plan_all_answer_404_and_audit_nothing(client, plan_dir, bus, audit_records):
    _seed(plan_dir)
    statuses = [
        _post(client, _body("not-the-token", plan="no-such-plan")).status_code
        for _ in range(routes.FAILED_ATTEMPTS_PER_MINUTE + 1)
    ]

    assert (set(statuses), audit_records) == ({404}, [])


def test_eleven_malformed_bodies_all_answer_400_and_never_consume(client, stub_consume, bus):
    stub = stub_consume("refused")
    statuses = {_post_raw(client, b"{not json").status_code for _ in range(routes.FAILED_ATTEMPTS_PER_MINUTE + 1)}

    assert (statuses, stub.calls) == ({400}, [])


def test_null_and_default_namespace_refusals_share_one_story_bucket(client, plan_dir, bus, audit_records):
    _seed(plan_dir)
    namespaces = [None] * 5 + ["default"] * 5 + [None]

    statuses = [
        _post(client, _body("not-the-token", namespace=namespace)).status_code for namespace in namespaces
    ]

    assert (statuses, len(audit_records)) == ([404] * 11, routes.FAILED_ATTEMPTS_PER_MINUTE)


def test_story_key_for_refusal_bucket_joins_namespace_plan_and_story():
    key = routes._target_key(routes._Callback(None, PLAN, STORY, ATTEMPT, "tok"))

    assert key == f"target:default|{PLAN}|{STORY}"
