"""Failure-reason wording for a story grade that ends `failed`.

The grade path decides when a reason applies; this module owns the text.
Nothing here copies agent or test output into a reason: the auth hint is a
fixed sentence, added only when a fixed marker shows up in the tail of the
agent log. The one thing copied from output is the fixed-format reason code a
command wrap writes when its job runner did not complete a test run
(`tenant_exec.incomplete_run_reason`).
"""

import os
import re

from .tenant_exec import incomplete_run_reason, runner_line_reason

TEST_NOT_FOUND_RETURNCODE = 127
AUTH_FAILURE_MARKERS = (
    "not logged in",
    "401 unauthorized",
    "invalid api key",
    "authentication_error",
)
AUTH_FAILURE_SENTENCE = " The agent could not authenticate to its model provider."
LOG_TAIL_BYTES = 4000
MISSING_TEST_TOOL_LOG_PREFIX = "[env] acceptance test tool not installed: "
MISSING_TEST_TOOL_REASON_PREFIX = "environment problem: test tool "
_MISSING_TEST_TOOL_LINE = re.compile(re.escape(MISSING_TEST_TOOL_LOG_PREFIX) + r"([A-Za-z0-9_./+-]{1,64})")
LINT_FAILED_REASON = "lint failed after passing tests"
UNUSED_CODE_NAMES_SHOWN = 3
UNUSED_CODE_REASON_MAX = 300


def tests_failed_reason(returncode: int, stderr: str = "") -> str:
    runner_reason = incomplete_run_reason(returncode, stderr)
    if runner_reason is not None:
        return f"the job runner did not complete the test run ({runner_reason})"
    if returncode == TEST_NOT_FOUND_RETURNCODE:
        return "test command not found on the pipeline host (exit 127)"
    return f"tests failed (exit {returncode})"


def missing_test_tool_reason(last_log_line: str) -> str | None:
    """The reason for an agent that stopped because its test tool is absent, else None."""
    match = _MISSING_TEST_TOOL_LINE.fullmatch(last_log_line.strip())
    if match is None:
        return None
    return (
        f"{MISSING_TEST_TOOL_REASON_PREFIX}'{match.group(1)}' is not installed "
        "where the agent runs"
    )


def agent_run_incomplete_reason(last_log_line: str) -> str | None:
    """The reason for an agent run the job runner did not bring back, else None."""
    runner_reason = runner_line_reason(last_log_line)
    if runner_reason is None:
        return None
    return (
        "the agent's work was not brought back: the job runner did not "
        f"complete the run ({runner_reason})"
    )


def unused_code_reason(dead: list[str]) -> str:
    """Name the new functions nothing calls. `dead` holds `path:name` strings."""
    shown = ", ".join(dead[:UNUSED_CODE_NAMES_SHOWN])
    more = len(dead) - UNUSED_CODE_NAMES_SHOWN
    tail = f" and {more} more" if more > 0 else ""
    text = f"unused code: nothing calls {shown}{tail}"
    if len(text) > UNUSED_CODE_REASON_MAX:
        text = text[:UNUSED_CODE_REASON_MAX - 3] + "..."
    return text


def auth_failure_hint(log_path) -> str:
    """Return the auth sentence when the log's tail shows an auth failure."""
    if not log_path:
        return ""
    try:
        with open(log_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - LOG_TAIL_BYTES))
            tail = fh.read(LOG_TAIL_BYTES)
    except OSError:
        return ""
    text = tail.decode("utf-8", errors="replace").lower()
    if any(marker in text for marker in AUTH_FAILURE_MARKERS):
        return AUTH_FAILURE_SENTENCE
    return ""
