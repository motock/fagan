"""Mechanical guards for the github-actions group in .github/dependabot.yml (dcg-01).

`github/codeql-action/init` and `github/codeql-action/analyze` run in one job of
.github/workflows/codeql.yml, and CodeQL refuses a workflow whose
github/codeql-action steps mix versions. When Dependabot opens them as separate
pull requests, neither can pass alone. The github-actions entry therefore groups
every `github/codeql-action*` step into one pull request.

PyYAML is not a dependency of this repo (requirements-dev.txt does not list it),
so the file is checked as text with an indentation-aware scan, the same approach
as tests/unit/test_smoke_workflow.py.
"""

from __future__ import annotations

import pathlib

DEPENDABOT = pathlib.Path(__file__).resolve().parents[2] / ".github" / "dependabot.yml"

ENTRY_PREFIX = "  - package-ecosystem: "

#: A minimal dependabot.yml with the required shape: the codeql group sits under
#: the github-actions entry. The mutation tests below derive from this text.
GROUP_BLOCK = """\
    # CodeQL refuses mixed github/codeql-action versions in one workflow, so
    # init, analyze and upload-sarif must be updated in one pull request.
    groups:
      codeql-action:
        patterns:
          - "github/codeql-action*"
"""

GOOD = (
    "version: 2\n"
    "updates:\n"
    "  - package-ecosystem: github-actions\n"
    "    directory: /\n"
    "    schedule:\n"
    "      interval: weekly\n" + GROUP_BLOCK + "\n"
    "  - package-ecosystem: pip\n"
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


def assert_codeql_group(text):
    """Raise AssertionError unless the github-actions entry groups github/codeql-action*."""
    entry = _entry_lines(text, "github-actions")
    body = _group_body(entry)
    if body is None:
        raise AssertionError(
            "github-actions entry has no 'groups:' key; github/codeql-action "
            "init and analyze would open separate pull requests"
        )
    stripped = [line.strip() for line in body]
    if "codeql-action:" not in stripped:
        raise AssertionError("github-actions groups lack a 'codeql-action:' group")
    key_at = stripped.index("codeql-action:")
    if '- "github/codeql-action*"' not in stripped[key_at + 1 :]:
        raise AssertionError(
            'codeql-action group does not list the pattern "github/codeql-action*"'
        )


def assert_github_actions_weekly(text):
    """Raise AssertionError unless the github-actions entry keeps `interval: weekly`."""
    entry = _entry_lines(text, "github-actions")
    if "      interval: weekly" not in entry:
        raise AssertionError("github-actions entry no longer has 'interval: weekly'")


def test_checked_in_file_groups_codeql_action_under_github_actions():
    assert_codeql_group(DEPENDABOT.read_text(encoding="utf-8"))


def test_accepts_codeql_group_under_github_actions_entry():
    assert_codeql_group(GOOD)


def test_rejects_text_with_groups_block_removed():
    text = GOOD.replace(GROUP_BLOCK, "")
    assert text != GOOD
    try:
        assert_codeql_group(text)
    except AssertionError:
        return
    raise AssertionError("groups block removed, but the check accepted the text")


def test_rejects_codeql_group_placed_under_pip_entry():
    text = GOOD.replace(GROUP_BLOCK, "")
    text = text.replace(
        "  - package-ecosystem: pip\n    directory: /\n    schedule:\n      interval: weekly\n",
        "  - package-ecosystem: pip\n    directory: /\n    schedule:\n      interval: weekly\n"
        + GROUP_BLOCK,
    )
    assert GROUP_BLOCK in text
    try:
        assert_codeql_group(text)
    except AssertionError:
        return
    raise AssertionError("codeql group under the pip entry, but the check accepted it")


def test_github_actions_entry_keeps_weekly_interval():
    assert_github_actions_weekly(DEPENDABOT.read_text(encoding="utf-8"))
