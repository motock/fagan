"""OpenAI 429 handling: bounded retry for rate limits, no retry for an empty account.

Every test stubs the HTTP boundary (``httpx.post``) and the sleep seam
(``openai_provider._sleep``), so no test waits in real time or reaches the
network. The credential seam is stubbed the same way the provider's own test
module does it.
"""

from __future__ import annotations

import json
import logging

import pytest

from app import openai_provider
from app.credentials import CredentialRef
from app.inference_providers import QuotaExhaustedError, RateLimitedError
from app.openai_provider import OpenAIProvider

API_KEY = "sk-test-SECRET-8a7c"
MODEL = "gpt-6.1-terra"
URL = "https://api.openai.com/v1/responses"

_OK_PAYLOAD = {
    "status": "completed",
    "output": [
        {
            "type": "message",
            "content": [{"type": "output_text", "text": "retried and answered"}],
        },
    ],
    "usage": {"input_tokens": 3, "output_tokens": 5},
}


class _Response:
    def __init__(self, status_code, payload=None, headers=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = text

    def json(self):
        if self._payload is None:
            raise json.JSONDecodeError("not json", self.text, 0)
        return self._payload


def _rate_limited(headers=None, code=None, error_type=None, message=""):
    error = {"message": message}
    if code is not None:
        error["code"] = code
    if error_type is not None:
        error["type"] = error_type
    return _Response(429, payload={"error": error}, headers=headers)


@pytest.fixture
def wire(monkeypatch):
    """Scripted responses for successive httpx.post calls; records every call and sleep."""
    state = {"responses": [], "posts": [], "sleeps": []}

    def fake_resolve_for_injection(ref: CredentialRef, **kwargs):
        return API_KEY

    def fake_post(url, **kwargs):
        state["posts"].append({"url": url, **kwargs})
        return state["responses"].pop(0)

    def fake_sleep(seconds):
        state["sleeps"].append(seconds)

    monkeypatch.setattr(
        openai_provider, "resolve_for_injection", fake_resolve_for_injection
    )
    monkeypatch.setattr(openai_provider.httpx, "post", fake_post)
    monkeypatch.setattr(openai_provider, "_sleep", fake_sleep)
    return state


def _chat(**overrides):
    kwargs = {"model": MODEL, "num_ctx": 4096, "temperature": 0.25}
    kwargs.update(overrides)
    return OpenAIProvider().chat([{"role": "user", "content": "hello"}], **kwargs)


# ---- retry on a real rate limit ---------------------------------------------


def test_a_429_then_200_returns_the_200_envelope(wire) -> None:
    wire["responses"] = [_rate_limited(), _Response(200, payload=_OK_PAYLOAD)]

    envelope = _chat()

    assert envelope["message"]["content"] == "retried and answered"


def test_a_429_then_200_sleeps_exactly_once(wire) -> None:
    wire["responses"] = [_rate_limited(), _Response(200, payload=_OK_PAYLOAD)]

    _chat()

    assert wire["sleeps"] == [2]


def test_retry_after_seven_seconds_sets_the_wait_to_seven(wire) -> None:
    wire["responses"] = [
        _rate_limited(headers={"Retry-After": "7"}),
        _Response(200, payload=_OK_PAYLOAD),
    ]

    _chat()

    assert wire["sleeps"] == [7]


def test_retry_after_above_thirty_is_capped_at_thirty(wire) -> None:
    wire["responses"] = [
        _rate_limited(headers={"Retry-After": "120"}),
        _Response(200, payload=_OK_PAYLOAD),
    ]

    _chat()

    assert wire["sleeps"] == [30]


def test_a_non_numeric_retry_after_falls_back_to_two_seconds(wire) -> None:
    wire["responses"] = [
        _rate_limited(headers={"Retry-After": "abc"}),
        _Response(200, payload=_OK_PAYLOAD),
    ]

    _chat()

    assert wire["sleeps"] == [2]


def test_a_negative_retry_after_falls_back_to_two_seconds(wire) -> None:
    wire["responses"] = [
        _rate_limited(headers={"Retry-After": "-5"}),
        _Response(200, payload=_OK_PAYLOAD),
    ]

    _chat()

    assert wire["sleeps"] == [2]


def test_four_429s_raise_today_s_rate_limited_text_after_three_sleeps(wire) -> None:
    wire["responses"] = [_rate_limited() for _ in range(4)]

    with pytest.raises(RateLimitedError) as info:
        _chat()

    assert str(info.value) == f"OpenAI (model={MODEL}) returned 429 (rate limited)"
    assert wire["sleeps"] == [2, 4, 8]
    assert len(wire["posts"]) == 4


def test_a_retry_that_would_pass_the_wire_timeout_budget_is_not_made(wire) -> None:
    wire["responses"] = [
        _rate_limited(),
        _rate_limited(),
        _Response(200, payload=_OK_PAYLOAD),
    ]

    with pytest.raises(RateLimitedError):
        _chat(timeout=3)

    assert wire["sleeps"] == [2]
    assert len(wire["posts"]) == 2


def test_a_429_with_a_non_json_body_is_retried_as_a_rate_limit(wire) -> None:
    wire["responses"] = [
        _Response(429, text="<html>slow down</html>"),
        _Response(200, payload=_OK_PAYLOAD),
    ]

    envelope = _chat()

    assert envelope["message"]["content"] == "retried and answered"
    assert len(wire["posts"]) == 2


def test_the_retried_request_is_byte_identical_to_the_first(wire) -> None:
    wire["responses"] = [_rate_limited(), _Response(200, payload=_OK_PAYLOAD)]

    _chat()

    first, second = wire["posts"]
    assert second["url"] == first["url"] == URL
    assert second["json"] == first["json"]
    assert second["headers"] == first["headers"]


# ---- no retry for an account with no credit ---------------------------------


def test_insufficient_quota_type_raises_quota_exhausted_without_sleeping(wire) -> None:
    wire["responses"] = [_rate_limited(error_type="insufficient_quota")]

    with pytest.raises(QuotaExhaustedError) as info:
        _chat()

    assert wire["sleeps"] == []
    assert len(wire["posts"]) == 1
    assert "429" in str(info.value)
    assert "insufficient_quota" in str(info.value)


def test_credit_balance_exhausted_code_with_insufficient_quota_type_is_quota_exhausted(
    wire,
) -> None:
    wire["responses"] = [
        _rate_limited(code="credit_balance_exhausted", error_type="insufficient_quota")
    ]

    with pytest.raises(QuotaExhaustedError):
        _chat()

    assert wire["sleeps"] == []
    assert len(wire["posts"]) == 1


def test_quota_exhausted_error_names_the_model_and_the_empty_account(wire) -> None:
    wire["responses"] = [_rate_limited(error_type="insufficient_quota")]

    with pytest.raises(QuotaExhaustedError) as info:
        _chat()

    assert str(info.value) == (
        f"OpenAI (model={MODEL}) returned 429 (insufficient_quota): "
        "the account has no credit"
    )


def test_quota_exhausted_error_is_caught_as_a_rate_limited_error(wire) -> None:
    wire["responses"] = [_rate_limited(error_type="insufficient_quota")]

    with pytest.raises(RateLimitedError):
        _chat()


# ---- other statuses are not retried ------------------------------------------


def test_a_500_is_not_retried_and_raises_today_s_runtime_error(wire) -> None:
    wire["responses"] = [_Response(500, payload={"error": {"code": "server_error"}})]

    with pytest.raises(RuntimeError) as info:
        _chat()

    assert str(info.value) == (
        f"OpenAI returned HTTP 500 (model={MODEL}, error=server_error)"
    )
    assert wire["sleeps"] == []
    assert len(wire["posts"]) == 1


def test_a_401_is_not_retried_and_raises_today_s_runtime_error(wire) -> None:
    wire["responses"] = [_Response(401, payload={"error": {"code": "invalid_api_key"}})]

    with pytest.raises(RuntimeError) as info:
        _chat()

    assert str(info.value) == (
        f"OpenAI returned HTTP 401 (model={MODEL}, error=invalid_api_key)"
    )
    assert wire["sleeps"] == []
    assert len(wire["posts"]) == 1


# ---- what the exception and the log may carry ---------------------------------

_ECHOED_KEY = "sk-proj-ECHOED-KEY-9f3e"


def test_a_429_message_echoing_a_key_never_reaches_the_exception(wire) -> None:
    wire["responses"] = [
        _rate_limited(message=f"Rate limit reached for key {_ECHOED_KEY}")
        for _ in range(4)
    ]

    with pytest.raises(RateLimitedError) as info:
        _chat()

    assert _ECHOED_KEY not in str(info.value)


def test_a_429_message_echoing_a_key_never_reaches_a_log_record(wire, caplog) -> None:
    wire["responses"] = [
        _rate_limited(message=f"Rate limit reached for key {_ECHOED_KEY}"),
        _Response(200, payload=_OK_PAYLOAD),
    ]

    with caplog.at_level(logging.DEBUG):
        _chat()

    assert _ECHOED_KEY not in caplog.text
    assert API_KEY not in caplog.text


def test_a_retried_call_logs_one_warning_with_model_attempts_and_error_code(
    wire, caplog
) -> None:
    wire["responses"] = [
        _rate_limited(code="rate_limit_exceeded"),
        _rate_limited(code="rate_limit_exceeded"),
        _Response(200, payload=_OK_PAYLOAD),
    ]

    with caplog.at_level(logging.WARNING, logger="app.openai_provider"):
        _chat()

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].model == MODEL
    assert warnings[0].error_code == "rate_limit_exceeded"
