"""Units behind the missing-test-tool stop: detection, naming and the log line."""
import pytest

from pipeline.failure_reasons import (
    MISSING_TEST_TOOL_LOG_PREFIX,
    missing_test_tool_reason,
)
from pipeline.missing_test_tool import (
    MissingTestTool,
    ends_run_on_missing_tool,
    naming_missing_tool,
    require_tool,
)


def test_require_tool_accepts_a_bare_name_on_path(tmp_path):
    require_tool(["python3", "-V"], tmp_path)


def test_require_tool_rejects_an_absent_bare_name(tmp_path):
    with pytest.raises(MissingTestTool) as err:
        require_tool(["no-such-test-tool", "test"], tmp_path)
    assert err.value.tool == "no-such-test-tool"


def test_require_tool_resolves_a_relative_path_against_the_test_directory(tmp_path):
    (tmp_path / "mvnw").write_text("#!/bin/sh\n")
    require_tool(["./mvnw", "test"], tmp_path)


def test_require_tool_rejects_an_absent_relative_path(tmp_path):
    with pytest.raises(MissingTestTool) as err:
        require_tool(["./mvnw", "test"], tmp_path)
    assert err.value.tool == "./mvnw"


def test_naming_missing_tool_converts_a_failed_launch_of_the_program():
    with pytest.raises(MissingTestTool) as err, naming_missing_tool(["cargo", "test"]):
        raise FileNotFoundError(2, "No such file", "cargo")
    assert err.value.tool == "cargo"


def test_naming_missing_tool_reraises_a_missing_cwd():
    with pytest.raises(FileNotFoundError), naming_missing_tool(["cargo", "test"]):
        raise FileNotFoundError(2, "No such file", "/gone/dir")


def test_run_ends_with_exit_1_and_the_marker_as_last_line(capsys):
    @ends_run_on_missing_tool
    def run():
        raise MissingTestTool("cargo")

    assert run() == 1
    assert capsys.readouterr().out.splitlines()[-1] == f"{MISSING_TEST_TOOL_LOG_PREFIX}cargo"


def test_run_passes_through_a_normal_exit_code():
    assert ends_run_on_missing_tool(lambda: 2)() == 2


def test_reason_for_the_marker_line():
    reason = missing_test_tool_reason(f"{MISSING_TEST_TOOL_LOG_PREFIX}cargo")
    assert reason == "environment problem: test tool 'cargo' is not installed where the agent runs"


@pytest.mark.parametrize(
    "line",
    [
        "",
        f"echo {MISSING_TEST_TOOL_LOG_PREFIX}cargo",
        f"{MISSING_TEST_TOOL_LOG_PREFIX}car go",
        f"{MISSING_TEST_TOOL_LOG_PREFIX}car'go",
        f"{MISSING_TEST_TOOL_LOG_PREFIX}",
    ],
)
def test_reason_is_none_for_anything_else(line):
    assert missing_test_tool_reason(line) is None
