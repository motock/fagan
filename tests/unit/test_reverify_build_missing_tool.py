"""Merge build re-verify when the build command's program is not installed.

A repository whose build program is missing from the pipeline host (for
example ``cargo`` on a host without Rust) must not raise out of the merge
gate. With the CI gate on the build is left to remote CI; with it off the
re-verify fails closed, because nothing else would verify the build.
"""

import sys

from pipeline import build_detect, merge_reverify
from pipeline import ci as pci

MISSING_TOOL = "definitely-not-a-real-build-tool"


class _Settings:
    """Stands in for the merge-gate settings; only ``value`` is read."""

    def __init__(self, **values):
        self._values = values

    def value(self, key):
        return self._values.get(key)


def _reverify_with_build_command(monkeypatch, tmp_path, build_cmd, **settings):
    monkeypatch.setattr(pci, "detect_build_command", lambda wt: (tmp_path, build_cmd))
    values = {"merge_build_gate": True, **settings}
    return pci._reverify_build(str(tmp_path), settings=_Settings(**values))


def test_should_skip_the_build_when_the_tool_is_missing_and_the_ci_gate_is_on(monkeypatch, tmp_path):
    answer = _reverify_with_build_command(
        monkeypatch, tmp_path, [MISSING_TOOL, "build"], merge_ci_gate=True
    )

    assert answer["state"] == "none"
    assert MISSING_TOOL in answer["error"]
    assert "left to remote CI" in answer["error"]


def test_should_fail_the_build_when_the_tool_is_missing_and_the_ci_gate_is_off(monkeypatch, tmp_path):
    answer = _reverify_with_build_command(
        monkeypatch, tmp_path, [MISSING_TOOL, "build"], merge_ci_gate=False
    )

    assert answer["state"] == "fail"
    assert MISSING_TOOL in answer["error"]
    assert "CI gate is off" in answer["error"]


def test_should_record_a_missing_tool_as_a_skipped_build_check(monkeypatch, tmp_path):
    answer = _reverify_with_build_command(
        monkeypatch, tmp_path, [MISSING_TOOL, "build"], merge_ci_gate=True
    )

    assert merge_reverify.build_check(answer) == "skipped"


def test_should_pass_when_the_build_program_exists_and_exits_zero(monkeypatch, tmp_path):
    answer = _reverify_with_build_command(
        monkeypatch, tmp_path, [sys.executable, "-c", "pass"], merge_ci_gate=True
    )

    assert answer["state"] == "pass"


def test_should_fail_when_the_build_program_exists_and_exits_nonzero(monkeypatch, tmp_path):
    answer = _reverify_with_build_command(
        monkeypatch, tmp_path, [sys.executable, "-c", "raise SystemExit(3)"], merge_ci_gate=True
    )

    assert answer["state"] == "fail"


def test_should_name_the_tool_in_both_missing_tool_answers():
    assert build_detect.missing_build_tool_answer("cargo", ci_gate_on=True) == {
        "state": "none",
        "error": "build tool 'cargo' is not installed on the pipeline host; the build is left to remote CI",
    }
    assert build_detect.missing_build_tool_answer("cargo", ci_gate_on=False) == {
        "state": "fail",
        "error": (
            "build tool 'cargo' is not installed on the pipeline host and the CI gate is off, "
            "so nothing would verify the build"
        ),
    }
