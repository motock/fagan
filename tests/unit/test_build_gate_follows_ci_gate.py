"""The merge build gate follows the CI gate while nobody has set it.

When ``merge_build_gate`` is not stored at any layer, the build is left to the
project's CI as long as ``merge_ci_gate`` is on; storing it on restores the
local build, and storing it off skips it. The default-on build caused an
approved, green story to fail its merge on a host image missing a system
library, so the default is what changed here, not an explicit operator choice.
"""
import subprocess

import pipeline.ci as _pipeline_ci
from pipeline import ci as pci
from pipeline import server as p
from pipeline.ci import context_from_manifest as _context


def _record_build_command(monkeypatch):
    """Patch the build detector and subprocess; return the list of run commands."""
    ran = []
    monkeypatch.setattr(pci, "detect_build_command", lambda wt, **kw: (wt, ["npm", "run", "build"]))

    def _run(cmd, **k):
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(p.subprocess, "run", _run)
    return ran


def _repo_with_ci(monkeypatch):
    """Declare that the repo has CI workflows, so the CI gate is what builds."""
    monkeypatch.setattr(pci, "_repo_has_ci_configured", lambda: True)


def _repo_without_ci(monkeypatch):
    """Declare that the repo has no CI workflows, so nothing else builds it."""
    monkeypatch.setattr(pci, "_repo_has_ci_configured", lambda: False)


def test_reverify_build_skips_when_nothing_stored_and_ci_gate_on(monkeypatch, tmp_path):
    _repo_with_ci(monkeypatch)
    ran = _record_build_command(monkeypatch)

    result = _pipeline_ci._reverify_build(str(tmp_path), settings=_context({}))

    assert ran == []
    assert result == {"state": "none", "error": "build gate disabled"}


def test_reverify_build_runs_when_nothing_stored_and_repo_has_no_ci(monkeypatch, tmp_path):
    _repo_without_ci(monkeypatch)
    ran = _record_build_command(monkeypatch)

    result = _pipeline_ci._reverify_build(str(tmp_path), settings=_context({}))

    assert ran == [["npm", "run", "build"]]
    assert result["state"] == "pass"


def test_reverify_build_runs_when_nothing_stored_and_ci_gate_off(monkeypatch, tmp_path, seed_merge_gate):
    ran = _record_build_command(monkeypatch)
    seed_merge_gate(merge_ci_gate=False)

    result = _pipeline_ci._reverify_build(str(tmp_path), settings=_context({}))

    assert ran == [["npm", "run", "build"]]
    assert result["state"] == "pass"


def test_reverify_build_runs_when_build_gate_stored_on_and_ci_gate_on(monkeypatch, tmp_path, seed_merge_gate):
    ran = _record_build_command(monkeypatch)
    seed_merge_gate(merge_build_gate=True)

    result = _pipeline_ci._reverify_build(str(tmp_path), settings=_context({}))

    assert ran == [["npm", "run", "build"]]
    assert result["state"] == "pass"


def test_reverify_build_skips_when_build_gate_stored_off_and_ci_gate_off(monkeypatch, tmp_path, seed_merge_gate):
    ran = _record_build_command(monkeypatch)
    seed_merge_gate(merge_ci_gate=False, merge_build_gate=False)

    result = _pipeline_ci._reverify_build(str(tmp_path), settings=_context({}))

    assert ran == []
    assert result == {"state": "none", "error": "build gate disabled"}


def test_value_of_merge_ci_gate_is_unchanged_when_nothing_stored():
    settings = _context({})

    assert settings.value("merge_ci_gate") == settings.resolve("merge_ci_gate")["value"]
    assert settings.value("merge_ci_gate") is True


def test_value_of_reverify_full_suite_is_unchanged_when_nothing_stored():
    settings = _context({})

    assert settings.value("reverify_full_suite") == settings.resolve("reverify_full_suite")["value"]
    assert settings.value("reverify_full_suite") is False


def test_gate_record_shows_build_gate_off_when_nothing_stored_and_ci_gate_on(monkeypatch):
    _repo_with_ci(monkeypatch)

    record = _pipeline_ci.gate_record(_context({}))

    assert record["merge_build_gate"]["value"] is False
    assert record["merge_build_gate"]["source"] == "safe_default"
