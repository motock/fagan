"""Plan-level field validators for ``ingest_plan``.

Pure checks on the plan dict, kept out of ``pipeline/ingest.py`` so that
module stays within the 1000-line limit.
"""

import re

from .test_scope import TEST_SCOPE_VALUES

_VERIFY_COMMANDS_MAX = 10
_VERIFY_COMMAND_MAX_CHARS = 500
_TEAM_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


def _team_error(plan: dict) -> str | None:
    """Return an error string when the plan's optional ``team`` is malformed."""
    team = plan.get("team")
    if team is None:
        return None
    if not isinstance(team, str) or not _TEAM_RE.match(team):
        return (
            "plan field 'team' must be a lowercase slug matching "
            "^[a-z0-9][a-z0-9-]{0,31}$"
        )
    return None


def _test_scope_error(obj: dict, label: str = "plan") -> str | None:
    value = obj.get("test_scope")
    if value is None or (isinstance(value, str) and value in TEST_SCOPE_VALUES):
        return None
    return f"{label} field 'test_scope' must be one of 'full', 'scoped', got {value!r}"


def _verify_command_problem(command: object) -> str | None:
    if not isinstance(command, str):
        return "must be a string"
    if not command.strip():
        return "must not be blank"
    if len(command) > _VERIFY_COMMAND_MAX_CHARS:
        return f"must be at most {_VERIFY_COMMAND_MAX_CHARS} characters"
    if any(char in command for char in "\n\r\x00"):
        return "must not contain a line break or NUL"
    return None


def _verify_commands_error(obj: dict, label: str = "story") -> str | None:
    """Error for a malformed optional ``verify_commands``; names the entry's
    position, never its text (a command may carry a secret)."""
    value = obj.get("verify_commands")
    if value is None:
        return None
    field = f"{label} field 'verify_commands'"
    if not isinstance(value, list) or not 1 <= len(value) <= _VERIFY_COMMANDS_MAX:
        return f"{field} must be a list of 1 to {_VERIFY_COMMANDS_MAX} commands"
    for position, command in enumerate(value):
        problem = _verify_command_problem(command)
        if problem:
            return f"{field} entry {position} {problem}"
    return None
