"""Behaviour tests for the ``<tool_call>TOOL_CALL]`` opener variant.

Story ctv-01: on the hosted chat a model wrote its own ``<tool_call>`` token in
place of the opening ``[`` -- ``<tool_call>TOOL_CALL]{...}[/TOOL_CALL]``.
``_parse_tool_calls`` matches only the literal ``[TOOL_CALL]`` opener, so it
returned [], ``_looks_like_unparsed_tool_call`` found no ``[TOOL_CALL`` either,
no nudge fired, and the raw markup was yielded as the final reply.

``app/chat_tool_markup.py`` rewrites the variant opener and closer to the
canonical tags before the parser and the stall guard run, and strips call
blocks for the turn-cap reply.

House style follows ``tests/unit/test_chat_tool_call_syntax_stall.py``: a
scripted fake driver drives the REAL ``stream_turn`` / ``execute_turn`` loop,
only the model boundary is faked -- no live LLM, no live HTTP.
"""
from __future__ import annotations

import pytest

import app.chat as chat_module
from app.chat import ChatService
from app.chat_tool_markup import normalize_tool_call_markup, strip_tool_call_markup

# --------------------------------------------------------------------------- #
# Fixtures under test
# --------------------------------------------------------------------------- #
_HEALTH_CALL = '{"name": "health", "args": {}}'
_LIST_PLANS_CALL = '{"name": "list_plans", "args": {}}'
# The reported live reply: two variant calls with prose in front.
_DIAGNOSIS_REPLY = (
    "Retrying now."
    + "<tool_call>TOOL_CALL]" + _HEALTH_CALL + "[/TOOL_CALL]"
    + "<tool_call>TOOL_CALL]" + _LIST_PLANS_CALL + "[/TOOL_CALL]"
)
_VARIANT_INVALID_JSON = "<tool_call>TOOL_CALL]{not json}[/TOOL_CALL]"
_VARIANT_NO_CLOSER = "<tool_call>TOOL_CALL]" + _HEALTH_CALL
_VARIANT_VALID = "<tool_call>TOOL_CALL]" + _HEALTH_CALL + "[/TOOL_CALL]"
_CANONICAL_CALL = "[TOOL_CALL]" + _HEALTH_CALL + "[/TOOL_CALL]"
_PLAIN_REPLY = "Sure, here is some info about plans."
_BARE_OPENER_PROSE = "<tool_call> then some prose, no call here."
_RESULT_BLOCK = '[TOOL_RESULT name=x]{}[/TOOL_RESULT]'
_ATTRIBUTE_STYLE = "[TOOL_CALL name=health]\n[/TOOL_CALL]"

_TOOL_RESULT_PAYLOAD = {"plans": ["alpha", "beta"]}


# --------------------------------------------------------------------------- #
# Fakes (same patterns as tests/unit/test_chat_tool_call_syntax_stall.py)
# --------------------------------------------------------------------------- #
class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    def __init__(self, payload: dict | None = None) -> None:
        self.base_url = "http://x.test"
        self._payload = _TOOL_RESULT_PAYLOAD if payload is None else payload
        self.get_calls: list[str] = []
        self.post_calls: list[str] = []

    def get(self, url, *args, **kwargs) -> _FakeResponse:
        self.get_calls.append(url)
        return _FakeResponse(self._payload)

    def post(self, url, *args, **kwargs) -> _FakeResponse:
        self.post_calls.append(url)
        return _FakeResponse(self._payload)


class _ScriptedDriver:
    """Returns the next reply in ``replies`` on each ``complete`` call."""

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.calls: list[dict] = []

    def complete(self, prompt: str, *, system=None, model=None, cwd=None, **kwargs) -> str:
        self.calls.append({"prompt": prompt, "system": system, "model": model, "cwd": cwd})
        if self.replies:
            return self.replies.pop(0)
        return ""


class _RepeatingDriver:
    """Returns the SAME reply on every ``complete`` call, forever."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[dict] = []

    def complete(self, prompt: str, *, system=None, model=None, cwd=None, **kwargs) -> str:
        self.calls.append({"prompt": prompt, "system": system, "model": model, "cwd": cwd})
        return self.reply


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _service(driver, max_turns: int = 10, client: _FakeClient | None = None) -> ChatService:
    return ChatService(
        driver=driver,
        http_client=client if client is not None else _FakeClient(),
        api_base_url="http://x.test",
        max_turns=max_turns,
    )


@pytest.fixture(autouse=True)
def _stub_tool_url_resolver(monkeypatch):
    """Pin the tool-URL resolver so the fake client's ``get`` is deterministic."""
    monkeypatch.setattr(
        chat_module,
        "_resolve_tool_url",
        lambda http_client, api_base_url, path, *args, **kwargs: f"{api_base_url}{path}",
    )


# --------------------------------------------------------------------------- #
# 1-7: normalize_tool_call_markup
# --------------------------------------------------------------------------- #
class TestNormalizeToolCallMarkup:
    def test_variant_opener_becomes_canonical_opener(self) -> None:
        text = "<tool_call>TOOL_CALL]" + _HEALTH_CALL + "[/TOOL_CALL]"
        assert normalize_tool_call_markup(text) == "[TOOL_CALL]" + _HEALTH_CALL + "[/TOOL_CALL]"

    def test_variant_wrapper_around_canonical_block_is_dropped(self) -> None:
        text = "<tool_call>[TOOL_CALL]" + _HEALTH_CALL + "[/TOOL_CALL]</tool_call>"
        assert normalize_tool_call_markup(text) == "[TOOL_CALL]" + _HEALTH_CALL + "[/TOOL_CALL]"

    def test_upper_case_wrapper_opener_is_rewritten(self) -> None:
        text = "<TOOL_CALL>TOOL_CALL]" + _HEALTH_CALL + "[/TOOL_CALL]"
        assert normalize_tool_call_markup(text) == "[TOOL_CALL]" + _HEALTH_CALL + "[/TOOL_CALL]"

    def test_plain_prose_is_unchanged(self) -> None:
        assert normalize_tool_call_markup(_PLAIN_REPLY) == _PLAIN_REPLY

    def test_empty_string_is_unchanged(self) -> None:
        assert normalize_tool_call_markup("") == ""

    def test_canonical_call_is_unchanged(self) -> None:
        assert normalize_tool_call_markup(_CANONICAL_CALL) == _CANONICAL_CALL

    def test_bare_wrapper_tag_followed_by_prose_is_unchanged(self) -> None:
        assert normalize_tool_call_markup(_BARE_OPENER_PROSE) == _BARE_OPENER_PROSE

    def test_tool_result_block_is_unchanged(self) -> None:
        assert normalize_tool_call_markup(_RESULT_BLOCK) == _RESULT_BLOCK

    def test_attribute_style_block_is_unchanged(self) -> None:
        assert normalize_tool_call_markup(_ATTRIBUTE_STYLE) == _ATTRIBUTE_STYLE


# --------------------------------------------------------------------------- #
# 8-9: strip_tool_call_markup
# --------------------------------------------------------------------------- #
class TestStripToolCallMarkup:
    def test_variant_call_is_removed_and_prose_kept(self) -> None:
        text = "Checking.<tool_call>TOOL_CALL]" + _HEALTH_CALL + "[/TOOL_CALL]"
        assert strip_tool_call_markup(text) == "Checking."

    def test_text_that_is_only_a_variant_call_strips_to_empty(self) -> None:
        assert strip_tool_call_markup(_VARIANT_VALID) == ""


# --------------------------------------------------------------------------- #
# 10-13: the parser and the stall guard
# --------------------------------------------------------------------------- #
class TestParserAndDetectorAcceptTheVariant:
    def test_parse_returns_both_calls_in_order_with_their_args(self) -> None:
        calls = chat_module._parse_tool_calls(_DIAGNOSIS_REPLY)
        assert calls == [
            {"name": "health", "args": {}},
            {"name": "list_plans", "args": {}},
        ]

    def test_parse_skips_a_variant_call_with_invalid_json(self) -> None:
        assert chat_module._parse_tool_calls(_VARIANT_INVALID_JSON) == []

    def test_detector_flags_a_variant_call_with_invalid_json_as_a_stall(self) -> None:
        assert chat_module._looks_like_unparsed_tool_call(_VARIANT_INVALID_JSON) is True

    def test_detector_flags_a_variant_opener_with_no_closer_as_a_stall(self) -> None:
        assert chat_module._looks_like_unparsed_tool_call(_VARIANT_NO_CLOSER) is True

    def test_detector_does_not_flag_a_variant_call_that_parses(self) -> None:
        assert chat_module._looks_like_unparsed_tool_call(_VARIANT_VALID) is False


# --------------------------------------------------------------------------- #
# 14-18: the loop, observed through execute_turn
# --------------------------------------------------------------------------- #
class TestLoopRunsTheVariantCall:
    def test_variant_calls_both_execute_and_the_reply_is_prose(self) -> None:
        client = _FakeClient()
        driver = _ScriptedDriver([_DIAGNOSIS_REPLY, _PLAIN_REPLY])
        result = _service(driver, client=client).execute_turn("hi")

        # The tool-execution boundary saw both calls, in order.
        assert [call["name"] for call in result["tool_calls"]] == ["health", "list_plans"]
        assert len(client.get_calls) == 2
        assert result["reply"] == _PLAIN_REPLY

    def test_final_reply_after_variant_calls_has_no_call_markup(self) -> None:
        driver = _ScriptedDriver([_DIAGNOSIS_REPLY, _PLAIN_REPLY])
        result = _service(driver).execute_turn("hi")

        assert "TOOL_CALL]" not in result["reply"]
        assert "<tool_call>" not in result["reply"]

    def test_invalid_variant_call_gets_the_could_not_be_parsed_nudge(self) -> None:
        driver = _ScriptedDriver([_VARIANT_INVALID_JSON, _PLAIN_REPLY])
        result = _service(driver).execute_turn("hi")

        assert len(driver.calls) > 1
        assert "could not be parsed as a tool call" in driver.calls[1]["prompt"]
        assert result["reply"] == _PLAIN_REPLY

    def test_final_reply_after_invalid_variant_nudge_has_no_call_markup(self) -> None:
        driver = _ScriptedDriver([_VARIANT_INVALID_JSON, _PLAIN_REPLY])
        result = _service(driver).execute_turn("hi")

        assert "TOOL_CALL]" not in result["reply"]
        assert "<tool_call>" not in result["reply"]

    def test_variant_only_driver_terminates_at_turn_cap_without_call_markup(self) -> None:
        driver = _RepeatingDriver(_VARIANT_VALID)
        result = _service(driver, max_turns=3).execute_turn("hi")

        assert result["turns"] == 3
        assert result["reply"].endswith("(turn cap reached)")
        assert "TOOL_CALL]" not in result["reply"]
        assert "<tool_call>" not in result["reply"]
