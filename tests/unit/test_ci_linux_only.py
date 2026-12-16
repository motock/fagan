"""Acceptance oracle: CI runs the suite on Linux only, and the README says so.

macOS is no longer supported or tested (decided 2026-12-16). The CI matrix
runs ubuntu-latest only, the nats-server install pins no Darwin checksum, and
the README's platform section states that macOS is not supported.

Parsed as text on purpose: PyYAML is not a dependency of this repo, and an
importorskip would turn this whole oracle into a silent skip.
"""
import json
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yml"
_README = _ROOT / "README.md"

_CRON = '- cron: "17 4 * * *"'
_JOB_NAME = "name: Test (Python ${{ matrix.python-version }}, ${{ matrix.os }})"
_TESTPATHS_OVERRIDE = "--override-ini=testpaths="
_NATS_STEP_START = "- name: Install nats-server"
_NATS_STEP_END = "- name: Start nats-server"


def _workflow_text():
    return re.sub("#.*", "", _WORKFLOW.read_text())


def _top_level_block(text, key):
    """Lines belonging to a top-level `key:` mapping, up to the next one."""
    block = []
    inside = False
    for line in text.splitlines():
        if line.rstrip() == f"{key}:":
            inside = True
            continue
        if inside:
            if line and not line.startswith(" "):
                break
            block.append(line)
    return "\n".join(block)


def _os_matrix_value(text):
    """The matrix `os:` value as a list when it is JSON, else the raw text."""
    matches = [
        line.strip()[len("os:"):].strip()
        for line in text.splitlines()
        if re.match(r"^\s*os:", line)
    ]
    assert len(matches) == 1, f"expected exactly one matrix os: line, found {matches}"
    try:
        return json.loads(matches[0])
    except ValueError:
        return matches[0]


def _nats_step():
    text = _workflow_text()
    start = text.index(_NATS_STEP_START)
    return text[start:text.index(_NATS_STEP_END)]


def _readme_platform_section():
    text = _README.read_text()
    start = text.index("## Platform support")
    return text[start:text.index("\n## ", start + 1)]


def test_on_block_has_daily_schedule_cron():
    on_block = _top_level_block(_workflow_text(), "on")
    assert "schedule:" in on_block, f"top-level on: block has no schedule: key: {on_block!r}"
    assert _CRON in on_block, f"on: block has no nightly cron entry: {on_block!r}"


def test_matrix_os_is_exactly_ubuntu_latest():
    assert _os_matrix_value(_workflow_text()) == ["ubuntu-latest"]


def test_job_name_template_keeps_python_and_os_for_required_checks():
    assert _JOB_NAME in _workflow_text()


def test_job_runs_on_the_matrix_os():
    assert "runs-on: ${{ matrix.os }}" in _workflow_text()


def test_matrix_has_no_exclude_block():
    assert not re.search(r"^\s*exclude:", _workflow_text(), re.MULTILINE)


def test_workflow_names_no_macos_runner():
    assert "macos" not in _workflow_text().lower()


def test_workflow_pins_no_darwin_checksum():
    assert "NATS_SHA256_DARWIN" not in _workflow_text()


def test_workflow_has_no_darwin_case_arm():
    assert "Darwin)" not in _workflow_text()


def test_workflow_has_no_shasum_fallback():
    assert "shasum" not in _workflow_text()


def test_linux_amd64_nats_pin_is_kept():
    assert "NATS_SHA256_LINUX_AMD64" in _nats_step()


def test_nats_tarball_is_verified_with_sha256sum_before_unpacking():
    step = _nats_step()
    assert "sha256sum -c -" in step
    assert step.index("sha256sum -c -") < step.index("tar xzf")


def test_nats_install_still_exits_nonzero_when_a_pin_is_missing():
    step = _nats_step()
    refusal = step.index("no pinned checksum")
    assert "exit 1" in step[refusal:refusal + 150]


def test_linux_coverage_is_retained():
    assert "ubuntu-latest" in _os_matrix_value(_workflow_text())


def test_the_full_suite_override_is_still_used():
    assert _TESTPATHS_OVERRIDE in _workflow_text()


def test_platform_support_says_macos_is_no_longer_supported():
    assert "macOS is no longer supported" in _readme_platform_section()


def test_no_readme_paragraph_claims_ci_runs_on_macos():
    # Judged per blank-line paragraph, not per line: the README wraps sentences,
    # so "CI" and "macOS" often sit on different lines of the same claim.
    paragraphs = re.split(r"\n\s*\n", _README.read_text())
    offenders = [
        " ".join(paragraph.split())
        for paragraph in paragraphs
        if "macos" in paragraph.lower()
        and re.search(r"\bCI\b", paragraph)
        and "no longer" not in paragraph
    ]
    assert offenders == [], f"README paragraphs claim CI runs on macOS: {offenders!r}"
