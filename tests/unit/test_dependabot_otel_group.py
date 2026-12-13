"""Mechanical guards for the opentelemetry group under the pip entry in .github/dependabot.yml (DOTG-1).

`opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http` pin each other
with `~=`, so a Dependabot bump of one alone cannot install. When they arrive as
separate pull requests, neither can pass CI. The pip entry therefore groups every
`opentelemetry-*` package into one pull request.

PyYAML is not a dependency of this repo (requirements-dev.txt does not list it),
so the file is checked as text with an indentation-aware scan, the same approach
as tests/unit/test_dependabot_codeql_group.py.
"""

from __future__ import annotations

import pathlib

DEPENDABOT = pathlib.Path(__file__).resolve().parents[2] / ".github" / "dependabot.yml"

ENTRY_PREFIX = "  - package-ecosystem: "

#: The opentelemetry group that sits under the pip entry. The mutation tests
#: below derive from GOOD.
GROUP_BLOCK = """\
    # opentelemetry-sdk and opentelemetry-exporter-otlp-proto-http pin each
    # other with ~=, so a bump of one alone cannot install; update them in one
    # pull request.
    groups:
      opentelemetry:
        patterns:
          - "opentelemetry-*"
"""

GOOD = (
    "version: 2\n"
    "updates:\n"
    "  - package-ecosystem: github-actions\n"
    "    directory: /\n"
    "    schedule:\n"
    "      interval: weekly\n"
    "\n"
    "  - package-ecosystem: pip\n"
    "    directory: /\n"
    "    schedule:\n"
    "      interval: weekly\n" + GROUP_BLOCK + "\n"
    "  - package-ecosystem: docker\n"
    "    directory: /\n"
    "    schedule:\n"
    "      interval: weekly\n"
)


def _entry_lines(text, ecosystem):
    """Return the lines of the update entry for `ecosystem`, up to the next entry."""
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith(ENTRY_PREFIX)]
    for n, start in enumerate(starts):
        if lines[start][len(ENTRY_PREFIX) :].strip() == ecosystem:
            end = starts[n + 1] if n + 1 < len(starts) else len(lines)
            return lines[start:end]
    raise AssertionError(f"no '{ecosystem}' entry in dependabot.yml")


def _group_body(entry):
    """Return the lines under the entry's `groups:` key, or None if absent."""
    for i, line in enumerate(entry):
        if line == "    groups:":
            body = []
            for following in entry[i + 1 :]:
                if following.strip() and not following.startswith("      "):
                    break
                body.append(following)
            return body
    return None


def assert_otel_group(text):
    """Raise AssertionError unless the pip entry groups opentelemetry-*."""
    entry = _entry_lines(text, "pip")
    body = _group_body(entry)
    if body is None:
        raise AssertionError(
            "pip entry has no 'groups:' key; opentelemetry-sdk and "
            "opentelemetry-exporter-otlp-proto-http would open separate pull requests"
        )
    stripped = [line.strip() for line in body]
    if "opentelemetry:" not in stripped:
        raise AssertionError("pip groups lack an 'opentelemetry:' group")
    key_at = stripped.index("opentelemetry:")
    if '- "opentelemetry-*"' not in stripped[key_at + 1 :]:
        raise AssertionError(
            'opentelemetry group does not list the pattern "opentelemetry-*"'
        )


def test_checked_in_file_groups_opentelemetry_under_pip():
    assert_otel_group(DEPENDABOT.read_text(encoding="utf-8"))


def test_accepts_otel_group_under_pip_entry():
    assert_otel_group(GOOD)


def test_rejects_text_with_otel_groups_block_removed():
    text = GOOD.replace(GROUP_BLOCK, "")
    assert text != GOOD
    try:
        assert_otel_group(text)
    except AssertionError:
        return
    raise AssertionError("otel groups block removed, but the check accepted the text")


def test_rejects_otel_group_placed_under_github_actions_entry():
    text = GOOD.replace(GROUP_BLOCK, "")
    text = text.replace(
        "  - package-ecosystem: github-actions\n    directory: /\n    schedule:\n      interval: weekly\n",
        "  - package-ecosystem: github-actions\n    directory: /\n    schedule:\n      interval: weekly\n"
        + GROUP_BLOCK,
    )
    assert GROUP_BLOCK in text
    try:
        assert_otel_group(text)
    except AssertionError:
        return
    raise AssertionError("otel group under the github-actions entry, but the check accepted it")


def test_rejects_otel_group_with_wrong_pattern():
    text = GOOD.replace('          - "opentelemetry-*"', '          - "opentelemetry-sdk"')
    assert text != GOOD
    try:
        assert_otel_group(text)
    except AssertionError:
        return
    raise AssertionError("otel group lists a wrong pattern, but the check accepted it")
