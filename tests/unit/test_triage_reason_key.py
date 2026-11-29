"""``reason_key`` normalises a park reason into a short, safe grouping key."""

from __future__ import annotations

import pytest

from pipeline.triage_park_classes import reason_key


@pytest.mark.parametrize(
    ("view", "expected"),
    [
        ({"parked_reason": "triage attempts (2) at or above cap (2)"}, "triage attempts (N) at or above cap (N)"),
        (
            {"parked_reason": "amend_scope refused by guardrail (unnamed_path); parked for a human"},
            "amend_scope refused by guardrail (unnamed_path); parked for a human",
        ),
        ({"parked_reason": "rework budget exhausted after 3 review cycles"}, "rework budget exhausted after N review cycles"),
        (
            {"parked_reason": "approved but the pull request could not be opened after 3 attempts"},
            "approved but the pull request could not be opened after N attempts",
        ),
        (
            {"failure_reason": "tests passed but agent branch has no new commits vs master; agent likely parked without writing code."},
            "tests passed but agent branch has no new commits vs master; agent likely parked",
        ),
    ],
)
def test_the_quoted_reasons_give_stable_keys(view: dict, expected: str) -> None:
    assert reason_key(view) == expected


def test_park_reason_is_used_when_parked_reason_is_empty() -> None:
    assert reason_key({"parked_reason": "", "park_reason": "Gave up after 4"}) == "gave up after N"


def test_failure_reason_is_used_only_when_no_park_reason() -> None:
    assert reason_key({"parked_reason": "a", "failure_reason": "b"}) == "a"


def test_secret_looking_token_is_redacted() -> None:
    key = reason_key({"parked_reason": "push failed with ghp_abcdefghijklmnopqrstuvwxyz0123456789"})
    assert "ghp_" not in key
    assert "abcdefghijkl" not in key


def test_text_after_the_first_colon_never_appears() -> None:
    key = reason_key({"parked_reason": "rebase conflict: pipeline/secret_path.py story-123"})
    assert key == "rebase conflict"


def test_text_after_the_first_newline_never_appears() -> None:
    assert reason_key({"parked_reason": "first line\nsecond line"}) == "first line"


def test_a_colon_beyond_80_characters_does_not_cut() -> None:
    key = reason_key({"parked_reason": "x" * 100 + ": tail"})
    assert key == "x" * 80


def test_hex_runs_and_digit_runs_are_collapsed() -> None:
    assert reason_key({"parked_reason": "stuck at deadbeef12 after 1234567 ms"}) == "stuck at H after N ms"


@pytest.mark.parametrize("view", [{}, {"parked_reason": "  "}, {"parked_reason": None}, None])
def test_empty_input_gives_none_marker(view) -> None:
    assert reason_key(view) == "(none)"
