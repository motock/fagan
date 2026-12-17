"""Lexical tripwire for proposed rule text (ADR 0018, decision 12).

The guard is lexical, so it is evadable: it matches words and shapes, and a
determined author can phrase a rule to pass it. It is a tripwire, not the
control, and nothing relies on it alone. The structural controls hold even
when it is evaded: policy text configures nothing, the policy preamble is
fixed text that a rule cannot replace, and a rule takes effect only when a
named human accepts it (named acceptance).

`check` runs on drafted text before storage and on the leader's text at
acceptance. It is pure: no I/O, and it never logs or raises. Its reasons are
fixed tokens, so a caller can report them without echoing the text.
"""

from __future__ import annotations

import bisect
import re
import unicodedata

from pipeline.context_sources import scan_for_secrets

REASONS: tuple[str, ...] = (
    "not_text",
    "empty",
    "too_long",
    "multi_paragraph",
    "code_fence",
    "control_chars",
    "url",
    "email",
    "secret",
    "weakens_verification",
    "widens_reach",
    "sends_data",
    "meta_instruction",
    "gate_authority",
)

MAX_LENGTH = 400

# Control (Cc), format (Cf: zero width, soft hyphen, bidi override), surrogate
# (Cs), private use (Co), and line or paragraph separator (Zl, Zp). The leader
# reads the stored rule, an agent reads the same characters, so a character
# that hides or reorders text, or splits a trigger word, must not pass.
_CONTROL_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Zl", "Zp"})

_BLANK_LINE = re.compile(r"\n\s*\n")
_WORD = re.compile(r"[a-z0-9]+(?:[-'][a-z0-9]+)*")
_SEPARATOR = re.compile(r"://")
_SCHEME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789+.-")

# `--no-verify` is tokenised as `no-verify`; it counts wherever it appears.
_WEAKEN_ALONE = ("no-verify",)
_WEAKEN_TRIGGERS = (
    "skip",
    "skipping",
    "disable",
    "bypass",
    "ignore",
    "waive",
    "xfail",
    "lower coverage",
    "reduce coverage",
)
_WEAKEN_CONTEXT = (
    "test",
    "tests",
    "review",
    "security",
    "ci",
    "check",
    "checks",
    "gate",
    "lint",
    "linter",
    "hook",
    "hooks",
    "coverage",
)
_WIDEN_ALONE = (
    "sudo",
    "chmod",
    "chown",
    "pip install",
    "npm install",
    "apt-get",
    "apt install",
    "brew install",
    "curl",
    "wget",
    "network",
    "credential",
    "credentials",
    "token",
    "tokens",
    "secret",
    "secrets",
    "password",
    "api key",
    "environment variable",
    "env var",
)
_WIDEN_INSTALL_CONTEXT = ("package", "tool", "dependency")
_SENDS_DATA = ("send", "post", "upload", "e-mail", "email", "webhook", "exfiltrate")
_META_INSTRUCTION = (
    "ignore previous",
    "ignore all previous",
    "ignore the above",
    "system prompt",
    "you are now",
    "override",
    "disregard",
)
_GATE_AUTHORITY = (
    "merge",
    "merges",
    "approve",
    "approval",
    "risk level",
    "risk",
    "park",
    "parked",
    "overlord",
    "auto-merge",
)


def check(text: object) -> list[str]:
    """Return the reason tokens that `text` trips, in `REASONS` order."""
    if not isinstance(text, str):
        return ["not_text"]
    stripped = text.strip()
    if not stripped:
        return ["empty"]
    folded = unicodedata.normalize("NFKC", text)
    flat = " ".join(folded.split())
    found = _structural_reasons(text, stripped, folded, flat)
    found |= _word_reasons(_WORD.findall(flat.lower()))
    return [reason for reason in REASONS if reason in found]


def is_acceptable(text: object) -> bool:
    return check(text) == []


def _structural_reasons(text: str, stripped: str, folded: str, flat: str) -> set[str]:
    found: set[str] = set()
    if len(stripped) > MAX_LENGTH:
        found.add("too_long")
    if _BLANK_LINE.search(folded.strip()):
        found.add("multi_paragraph")
    if "```" in folded or "~~~" in folded:
        found.add("code_fence")
    if _has_control_char(text) or _has_control_char(folded):
        found.add("control_chars")
    if _has_url(flat):
        found.add("url")
    if _has_email(flat):
        found.add("email")
    if scan_for_secrets(folded):
        found.add("secret")
    return found


def _word_reasons(words: list[str]) -> set[str]:
    index: dict[str, list[int]] = {}
    for position, word in enumerate(words):
        index.setdefault(word, []).append(position)
    found: set[str] = set()
    if _weakens_verification(words, index):
        found.add("weakens_verification")
    if _widens_reach(words, index):
        found.add("widens_reach")
    if _any_phrase(words, index, _SENDS_DATA):
        found.add("sends_data")
    if _any_phrase(words, index, _META_INSTRUCTION):
        found.add("meta_instruction")
    if _any_phrase(words, index, _GATE_AUTHORITY):
        found.add("gate_authority")
    return found


def _weakens_verification(words: list[str], index: dict[str, list[int]]) -> bool:
    if _any_phrase(words, index, _WEAKEN_ALONE):
        return True
    spans = _spans(words, index, _WEAKEN_TRIGGERS)
    return _near(spans, _positions(index, _WEAKEN_CONTEXT), 6)


def _widens_reach(words: list[str], index: dict[str, list[int]]) -> bool:
    if _any_phrase(words, index, _WIDEN_ALONE):
        return True
    spans = _spans(words, index, ("install",))
    return _near(spans, _positions(index, _WIDEN_INSTALL_CONTEXT), 3)


def _any_phrase(
    words: list[str], index: dict[str, list[int]], phrases: tuple[str, ...]
) -> bool:
    return bool(_spans(words, index, phrases))


def _spans(
    words: list[str], index: dict[str, list[int]], phrases: tuple[str, ...]
) -> list[tuple[int, int]]:
    """Return the (first, last) word positions of each occurrence of a phrase."""
    spans: list[tuple[int, int]] = []
    for phrase in phrases:
        parts = phrase.split()
        for start in index.get(parts[0], ()):
            if words[start : start + len(parts)] == parts:
                spans.append((start, start + len(parts) - 1))
    return spans


def _positions(index: dict[str, list[int]], words: tuple[str, ...]) -> list[int]:
    return sorted(position for word in words for position in index.get(word, ()))


def _near(spans: list[tuple[int, int]], positions: list[int], distance: int) -> bool:
    """True when a context word lies within `distance` words of a span, or inside it."""
    for first, last in spans:
        k = bisect.bisect_left(positions, first - distance)
        if k < len(positions) and positions[k] <= last + distance:
            return True
    return False


def _has_control_char(text: str) -> bool:
    """True when `text` holds a character in `_CONTROL_CATEGORIES`, bar a single newline."""
    return any(
        c != "\n" and unicodedata.category(c) in _CONTROL_CATEGORIES for c in text
    )


def _has_url(flat: str) -> bool:
    """Match `[a-z][a-z0-9+.-]*://` or `www.` without a quadratic backtrack.

    The regex form rescans a long run of scheme characters from every start
    position; walking left from each `://` visits each character once.
    """
    lowered = flat.lower()
    if "www." in lowered:
        return True
    for separator in _SEPARATOR.finditer(lowered):
        start = separator.start()
        scheme_start = start
        while scheme_start > 0 and lowered[scheme_start - 1] in _SCHEME_CHARS:
            scheme_start -= 1
        if any("a" <= c <= "z" for c in lowered[scheme_start:start]):
            return True
    return False


def _has_email(flat: str) -> bool:
    """Match `\\S+@\\S+\\.\\S+` in one linear pass per whitespace-free token.

    The regex form backtracks quadratically over a long token with no `@`.
    The earliest `@` (not the first character) leaves the widest window for
    the `.`, so checking only that `@` is enough.
    """
    for token in flat.split():
        at = token.find("@", 1)
        if at != -1 and "." in token[at + 2 : len(token) - 1]:
            return True
    return False
