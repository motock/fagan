"""Masking forge text must take linear time, and must still mask the same text.

``redact`` runs on comment bodies from anyone who can comment on a pull
request, before they are truncated. A long unbroken run of name characters,
or a secret name followed by a long run of spaces, once took quadratic time,
so one comment could hold a scheduler tick. These tests bound the time on
those inputs, pin the masking results that must not change, and compare the
pattern against a copy of the old one on random texts.
"""

import random
import re
import time

import pytest

from pipeline import story_evidence
from pipeline.forge import sanitize_untrusted
from pipeline.story_evidence import REDACTED, redact

LENGTH = 65_536
TIME_BOUND_SECONDS = 5.0


def _run(unit: str) -> str:
    """*unit* repeated until the text is exactly ``LENGTH`` characters long."""
    return (unit * (LENGTH // len(unit) + 1))[:LENGTH]


def _timed(call, text):
    started = time.perf_counter()
    result = call(text)
    return result, time.perf_counter() - started


@pytest.mark.parametrize("unit", ["1", "key_", "key.", "-", "token."])
def test_redact_finishes_quickly_on_a_long_run(unit):
    _, elapsed = _timed(redact, _run(unit))

    assert elapsed < TIME_BOUND_SECONDS


def test_redact_finishes_quickly_on_a_name_followed_by_many_spaces():
    _, elapsed = _timed(redact, "key" + " " * (LENGTH - 3))

    assert elapsed < TIME_BOUND_SECONDS


def test_sanitize_untrusted_finishes_quickly_on_a_long_run():
    _, elapsed = _timed(lambda text: sanitize_untrusted(text, 100), _run("key_"))

    assert elapsed < TIME_BOUND_SECONDS


def test_sanitize_untrusted_respects_its_limit_on_a_long_run():
    result = sanitize_untrusted(_run("key_"), 100)

    assert len(result) == 100


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a.b-c_api_key=hunter2", "a.b-c_api_key=" + REDACTED),
        ("x-token.key: hunter2", "x-token.key: " + REDACTED),
        ("(password=hunter2", "(password=" + REDACTED),
        ('"api_key" : "hunter2"', '"api_key" : "' + REDACTED + '"'),
        ("'secret' = 'hunter2'", "'secret' = '" + REDACTED + "'"),
    ],
)
def test_redact_still_masks_named_values(text, expected):
    assert redact(text) == expected


def test_redact_masks_a_secret_after_a_long_run_and_a_space():
    result = redact("a" * 60_000 + " password=hunter2")

    assert "hunter2" not in result
    assert result.endswith("password=" + REDACTED)


@pytest.mark.parametrize("text", ["monkey=1", "keyboard: x"])
def test_redact_leaves_words_that_only_contain_a_secret_word(text):
    assert redact(text) == text


#: The pattern before the change, copied verbatim so the comparison stays
#: fixed even if the production pattern changes again.
OLD_NAMED = re.compile(
    r"""([A-Za-z0-9_.\-]*?(?<![A-Za-z0-9])(?:TOKEN|SECRET|PASSWORD|API_KEY|KEY)(?![A-Za-z0-9_]))(\s*["']?\s*[=:]\s*["']?)("[^"]*"|'[^']*'|[^\s"',}]+)""",
    re.IGNORECASE,
)

PIECES = [
    "token",
    "key",
    "KEY",
    "api_key",
    "password",
    "secret",
    "monkey",
    "x-",
    "_",
    ".",
    "-",
    "=",
    ":",
    "'",
    '"',
    " ",
    "\t",
    "\n",
    ",",
    "}",
]


def _mask(match):
    return match.group(1) + match.group(2) + REDACTED


def test_new_named_pattern_masks_the_same_text_as_the_old_one():
    rng = random.Random(20261217)
    texts = [
        "".join(rng.choice(PIECES) for _ in range(rng.randint(1, 14)))
        for _ in range(5_000)
    ]

    old_results = [OLD_NAMED.sub(_mask, text) for text in texts]
    new_results = [story_evidence._NAMED.sub(_mask, text) for text in texts]

    assert new_results == old_results
