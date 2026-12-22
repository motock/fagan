"""One-time agent completion token: mint, hashed record, verify, consume.

``consume`` runs against the real file-backed store (a tmp plan dir) and the
real plan flock; only the lock acquisition is stubbed, to force contention.
"""

import hashlib
import hmac
import json
import logging
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from pipeline import agent_callback_token as act
from pipeline import persistence as ppers
from pipeline import story_commit
from pipeline.manifest_revision import StaleManifestError

NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
ATTEMPT = 1


@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    """Isolate the file store to a tmp plan dir.

    The store's own ``PLAN_DIR`` global is patched (not the server module's),
    so this fixture adds no ``pipeline.server`` patch site to the seam baseline.
    """
    d = tmp_path / "plans"
    d.mkdir()
    monkeypatch.setattr("pipeline.store.PLAN_DIR", d)
    monkeypatch.setattr(ppers, "PLAN_DIR", d)
    return d


def _write_manifest(plan_dir, plan_name, stories):
    (plan_dir / f"{plan_name}.manifest.json").write_text(json.dumps({"stories": stories}))


def _read_stories(plan_dir, plan_name):
    return json.loads((plan_dir / f"{plan_name}.manifest.json").read_text())["stories"]


def _story(status, record):
    story = {"status": status}
    if record is not None:
        story[act.STORY_FIELD] = record
    return story


def _lock_stub(acquired):
    @contextmanager
    def _plan_lock(plan_name, wait_seconds=0.0):
        yield acquired

    return _plan_lock


# ---------------------------------------------------------------------------
# mint
# ---------------------------------------------------------------------------


def test_mint_token_is_at_least_43_chars():
    token, _ = act.mint(ATTEMPT, NOW)

    assert len(token) >= 43


def test_mint_record_sha256_matches_token():
    token, record = act.mint(ATTEMPT, NOW)

    assert record["sha256"] == hashlib.sha256(token.encode()).hexdigest()


def test_mint_record_expires_one_ttl_after_now():
    _, record = act.mint(ATTEMPT, NOW)

    assert record["expires_at"] == (NOW + timedelta(seconds=act.TOKEN_TTL_SECONDS)).isoformat()


def test_mint_record_carries_attempt():
    _, record = act.mint(ATTEMPT, NOW)

    assert record["attempt"] == ATTEMPT


def test_two_mints_return_different_tokens():
    first, _ = act.mint(ATTEMPT, NOW)
    second, _ = act.mint(ATTEMPT, NOW)

    assert first != second


def test_mint_naive_now_raises_value_error():
    with pytest.raises(ValueError):
        act.mint(ATTEMPT, datetime(2026, 12, 21, 12, 0, 0))


@pytest.mark.parametrize("attempt", [-1, True, "1"])
def test_mint_rejects_invalid_attempt(attempt):
    with pytest.raises(ValueError, match="attempt"):
        act.mint(attempt, NOW)


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------


def test_verify_accepts_right_token_and_attempt_before_expiry():
    token, record = act.mint(ATTEMPT, NOW)

    assert act.verify(record, token, ATTEMPT, NOW + timedelta(seconds=1)) is True


def test_verify_false_at_exact_expiry():
    token, record = act.mint(ATTEMPT, NOW)
    expiry = NOW + timedelta(seconds=act.TOKEN_TTL_SECONDS)

    assert act.verify(record, token, ATTEMPT, expiry) is False


def test_verify_false_after_expiry():
    token, record = act.mint(ATTEMPT, NOW)
    after = NOW + timedelta(seconds=act.TOKEN_TTL_SECONDS + 1)

    assert act.verify(record, token, ATTEMPT, after) is False


def test_verify_false_for_wrong_token():
    _, record = act.mint(ATTEMPT, NOW)
    other, _ = act.mint(ATTEMPT, NOW)

    assert act.verify(record, other, ATTEMPT, NOW) is False


def test_verify_false_for_wrong_attempt():
    token, record = act.mint(ATTEMPT, NOW)

    assert act.verify(record, token, ATTEMPT + 1, NOW) is False


def test_verify_false_for_empty_token():
    _, record = act.mint(ATTEMPT, NOW)

    assert act.verify(record, "", ATTEMPT, NOW) is False


def test_verify_false_for_token_longer_than_max_length():
    _, record = act.mint(ATTEMPT, NOW)
    too_long = "a" * (act.MAX_PRESENTED_LENGTH + 1)

    assert act.verify(record, too_long, ATTEMPT, NOW) is False


def test_verify_false_for_non_str_presented():
    _, record = act.mint(ATTEMPT, NOW)

    assert act.verify(record, 12345, ATTEMPT, NOW) is False


def test_verify_false_for_none_record():
    token, _ = act.mint(ATTEMPT, NOW)

    assert act.verify(None, token, ATTEMPT, NOW) is False


def test_verify_false_when_record_is_missing_a_field():
    token, record = act.mint(ATTEMPT, NOW)
    del record["sha256"]

    assert act.verify(record, token, ATTEMPT, NOW) is False


def test_verify_false_for_unparseable_expires_at():
    token, record = act.mint(ATTEMPT, NOW)
    record["expires_at"] = "not-a-timestamp"

    assert act.verify(record, token, ATTEMPT, NOW) is False


def test_verify_compares_digest_with_hmac_compare_digest(monkeypatch):
    token, record = act.mint(ATTEMPT, NOW)
    calls = []
    real = hmac.compare_digest

    def _spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr("pipeline.agent_callback_token.hmac.compare_digest", _spy)

    act.verify(record, token, ATTEMPT, NOW)

    assert len(calls) == 1


# ---------------------------------------------------------------------------
# consume
# ---------------------------------------------------------------------------


def test_consume_accepts_valid_token(plan_dir):
    token, record = act.mint(ATTEMPT, NOW)
    _write_manifest(plan_dir, "p1", {"S1": _story("in_progress", record)})

    outcome = act.consume("p1", "S1", ATTEMPT, token, now=NOW)

    assert outcome == "accepted"


def test_consume_burns_the_record_field(plan_dir):
    token, record = act.mint(ATTEMPT, NOW)
    _write_manifest(plan_dir, "p1", {"S1": _story("in_progress", record)})

    act.consume("p1", "S1", ATTEMPT, token, now=NOW)

    assert act.STORY_FIELD not in _read_stories(plan_dir, "p1")["S1"]


def test_consume_replay_is_refused(plan_dir):
    token, record = act.mint(ATTEMPT, NOW)
    _write_manifest(plan_dir, "p1", {"S1": _story("in_progress", record)})
    act.consume("p1", "S1", ATTEMPT, token, now=NOW)

    outcome = act.consume("p1", "S1", ATTEMPT, token, now=NOW)

    assert outcome == "refused"


def test_consume_refuses_token_presented_for_another_story(plan_dir):
    token, record = act.mint(ATTEMPT, NOW)
    _write_manifest(
        plan_dir,
        "p1",
        {"S1": _story("in_progress", record), "S2": _story("in_progress", None)},
    )

    outcome = act.consume("p1", "S2", ATTEMPT, token, now=NOW)

    assert outcome == "refused"


def test_consume_refuses_wrong_attempt(plan_dir):
    token, record = act.mint(ATTEMPT, NOW)
    _write_manifest(plan_dir, "p1", {"S1": _story("in_progress", record)})

    outcome = act.consume("p1", "S1", ATTEMPT + 1, token, now=NOW)

    assert outcome == "refused"


def test_consume_refuses_story_not_in_progress(plan_dir):
    token, record = act.mint(ATTEMPT, NOW)
    _write_manifest(plan_dir, "p1", {"S1": _story("done", record)})

    outcome = act.consume("p1", "S1", ATTEMPT, token, now=NOW)

    assert outcome == "refused"


def test_consume_keeps_the_field_when_story_not_in_progress(plan_dir):
    token, record = act.mint(ATTEMPT, NOW)
    _write_manifest(plan_dir, "p1", {"S1": _story("done", record)})

    act.consume("p1", "S1", ATTEMPT, token, now=NOW)

    assert _read_stories(plan_dir, "p1")["S1"][act.STORY_FIELD] == record


def test_consume_reports_unknown_for_unknown_plan(plan_dir):
    token, _ = act.mint(ATTEMPT, NOW)

    outcome = act.consume("no-such-plan", "S1", ATTEMPT, token, now=NOW)

    assert outcome == "unknown"


def test_consume_reports_unknown_for_unknown_story(plan_dir):
    token, record = act.mint(ATTEMPT, NOW)
    _write_manifest(plan_dir, "p1", {"S1": _story("in_progress", record)})

    outcome = act.consume("p1", "no-such-story", ATTEMPT, token, now=NOW)

    assert outcome == "unknown"


def test_consume_never_requests_the_plan_lock_for_an_unknown_plan(plan_dir, monkeypatch):
    requested: list[str] = []

    @contextmanager
    def _spy(plan_name, wait_seconds=0.0):
        requested.append(plan_name)
        yield True

    monkeypatch.setattr("pipeline.concurrency._plan_lock", _spy)
    token, _ = act.mint(ATTEMPT, NOW)

    act.consume("no-such-plan", "S1", ATTEMPT, token, now=NOW)

    assert requested == []


def _spy_plan_lock(monkeypatch) -> list[str]:
    """Replace the plan lock with a spy that records each plan it is asked to lock."""
    requested: list[str] = []

    @contextmanager
    def _spy(plan_name, wait_seconds=0.0):
        requested.append(plan_name)
        yield True

    monkeypatch.setattr("pipeline.concurrency._plan_lock", _spy)
    return requested


def test_consume_never_requests_the_plan_lock_for_a_wrong_token(plan_dir, monkeypatch):
    requested = _spy_plan_lock(monkeypatch)
    _, record = act.mint(ATTEMPT, NOW)
    _write_manifest(plan_dir, "p1", {"S1": _story("in_progress", record)})

    outcome = act.consume("p1", "S1", ATTEMPT, "not-the-token", now=NOW)

    assert (outcome, requested) == ("refused", [])


def test_consume_never_requests_the_plan_lock_for_a_story_not_in_progress(plan_dir, monkeypatch):
    requested = _spy_plan_lock(monkeypatch)
    token, record = act.mint(ATTEMPT, NOW)
    _write_manifest(plan_dir, "p1", {"S1": _story("done", record)})

    outcome = act.consume("p1", "S1", ATTEMPT, token, now=NOW)

    assert (outcome, requested) == ("refused", [])


def test_consume_never_requests_the_plan_lock_for_a_wrong_attempt(plan_dir, monkeypatch):
    requested = _spy_plan_lock(monkeypatch)
    token, record = act.mint(ATTEMPT, NOW)
    _write_manifest(plan_dir, "p1", {"S1": _story("in_progress", record)})

    outcome = act.consume("p1", "S1", ATTEMPT + 1, token, now=NOW)

    assert (outcome, requested) == ("refused", [])


def test_two_concurrent_consumes_of_one_valid_token_accept_exactly_once(plan_dir):
    token, record = act.mint(ATTEMPT, NOW)
    _write_manifest(plan_dir, "p1", {"S1": _story("in_progress", record)})
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def _consume_once() -> None:
        barrier.wait(timeout=10)
        outcomes.append(act.consume("p1", "S1", ATTEMPT, token, now=NOW))

    threads = [threading.Thread(target=_consume_once) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert (len(outcomes), outcomes.count("accepted"), set(outcomes) <= {"accepted", "refused", "busy"}) == (
        2,
        1,
        True,
    )
    assert act.STORY_FIELD not in _read_stories(plan_dir, "p1")["S1"]


def test_unknown_target_log_carries_only_the_outcome(plan_dir, caplog):
    caplog.set_level(logging.INFO)
    token, _ = act.mint(ATTEMPT, NOW)

    act.consume("no-such-plan", "S1", ATTEMPT, token, now=NOW)

    records = [record for record in caplog.records if record.name == act.logger.name]
    assert [(getattr(record, "outcome", None), hasattr(record, "plan")) for record in records] == [("unknown", False)]


def test_consume_busy_when_plan_lock_is_held(plan_dir, monkeypatch):
    token, record = act.mint(ATTEMPT, NOW)
    _write_manifest(plan_dir, "p1", {"S1": _story("in_progress", record)})
    monkeypatch.setattr("pipeline.concurrency._plan_lock", _lock_stub(False))

    outcome = act.consume("p1", "S1", ATTEMPT, token, now=NOW, lock_attempts=2, retry_s=0)

    assert outcome == "busy"


def test_consume_busy_leaves_the_field_in_place(plan_dir, monkeypatch):
    token, record = act.mint(ATTEMPT, NOW)
    _write_manifest(plan_dir, "p1", {"S1": _story("in_progress", record)})
    monkeypatch.setattr("pipeline.concurrency._plan_lock", _lock_stub(False))

    act.consume("p1", "S1", ATTEMPT, token, now=NOW, lock_attempts=2, retry_s=0)

    assert _read_stories(plan_dir, "p1")["S1"][act.STORY_FIELD] == record


def test_consume_busy_when_commit_is_stale(plan_dir, monkeypatch):
    token, record = act.mint(ATTEMPT, NOW)
    _write_manifest(plan_dir, "p1", {"S1": _story("in_progress", record)})

    def _stale(plan_name, story_key, story):
        raise StaleManifestError("p1", 1, 2)

    monkeypatch.setattr(story_commit, "commit_story", _stale)

    outcome = act.consume("p1", "S1", ATTEMPT, token, now=NOW)

    assert outcome == "busy"


def test_consume_logs_neither_token_nor_digest(plan_dir, caplog):
    token, record = act.mint(ATTEMPT, NOW)
    digest = record["sha256"]
    _write_manifest(plan_dir, "p1", {"S1": _story("in_progress", record)})

    with caplog.at_level(logging.DEBUG):
        act.consume("p1", "S1", ATTEMPT, token, now=NOW)
        act.consume("p1", "S1", ATTEMPT, token, now=NOW)

    dumped = caplog.text + repr([vars(r) for r in caplog.records])
    assert token not in dumped
    assert digest not in dumped
