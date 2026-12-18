"""TDD tests: a story's ``files`` entry that names a directory is refused.

``files`` holds exact repo-relative file paths. An entry ending in ``/`` never
matches a changed path, so the scope gate reported the files the brief asked
for as out of scope. The refusal happens where the entry is declared:

1. ``pipeline.ingest._files_field_error`` refuses an entry ending in ``/``,
   naming the story summary and the entry and saying to list each file.
2. ``pipeline.unpark._validate_added_files`` refuses it the same way as its
   other refusals: a ValueError naming the entry's position, never its value.
3. ``pipeline.scope_gate.scope_violations`` still reports the path as a
   violation, and its line says the declared entry is a directory entry.
"""

from __future__ import annotations

import json

import pytest

# pipeline.server is imported explicitly; import order is not required for
# cold-importability (every pipeline module imports cold).
import pipeline.server  # noqa: F401
from pipeline import ingest as ingest_mod
from pipeline import scope_gate
from pipeline import server as p
from pipeline import ticketing as pt
from pipeline import unpark as unpark_mod

# A non-Claude dispatch provider is gated on a real `Preflight:` line; keep the
# whole-ingest test about `files`, not the preflight gate.
_PREFLIGHT = "Preflight: test fixture — not a real plan"


def _explode_plane(*a, **kw):
    raise AssertionError("Plane should not be called - PLANE_* env is unset in tests")


@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    d = tmp_path / "plans"
    d.mkdir()
    monkeypatch.setattr(p, "PLAN_DIR", d)
    return d


def _plan(tmp_path, files):
    story = {
        "summary": "Do the thing",
        "key": "S1",
        "agent_instructions": _PREFLIGHT + "\nImplement it.",
        "files": files,
    }
    return {
        "repo_root": str(tmp_path),
        "epics": [{"summary": "E1", "stories": [story]}],
    }


def _manifest_path(plan_dir, plan_name):
    return plan_dir / f"{plan_name}.manifest.json"


# ---------------------------------------------------------------------------
# 1. Ingest: _files_field_error
# ---------------------------------------------------------------------------
def test_directory_entry_is_refused_and_error_names_entry_and_fix():
    err = ingest_mod._files_field_error(
        {"summary": "Do the thing", "files": ["web/src/environments/"]}
    )
    assert isinstance(err, str) and err
    assert "Do the thing" in err
    assert "web/src/environments/" in err
    assert "names a directory" in err
    assert "list each file" in err


def test_directory_entry_after_a_valid_file_is_refused():
    err = ingest_mod._files_field_error(
        {"summary": "Do the thing", "files": ["a/b.py", "docs/"]}
    )
    assert isinstance(err, str) and err
    assert "docs/" in err
    assert "a/b.py" not in err


def test_file_entry_inside_a_directory_is_accepted():
    assert (
        ingest_mod._files_field_error(
            {
                "summary": "Do the thing",
                "files": ["web/src/environments/environment.ts"],
            }
        )
        is None
    )


def test_whole_ingest_with_directory_entry_is_refused_and_writes_no_manifest(
    plan_dir, monkeypatch, tmp_path
):
    monkeypatch.setattr(pt, "plane_request", _explode_plane)
    (plan_dir / "dirs.json").write_text(
        json.dumps(_plan(tmp_path, ["web/src/environments/"]))
    )

    result = p.ingest_plan("dirs")

    assert result["ok"] is False
    assert "web/src/environments/" in result["error"]
    assert "list each file" in result["error"]
    assert not _manifest_path(plan_dir, "dirs").exists()


# ---------------------------------------------------------------------------
# 2. add_files: _validate_added_files
# ---------------------------------------------------------------------------
def test_add_files_directory_entry_raises_naming_position_not_value():
    with pytest.raises(ValueError) as excinfo:
        unpark_mod._validate_added_files(["pipeline/"])
    message = str(excinfo.value)
    assert "entry #1" in message
    assert "pipeline/" not in message


def test_add_files_directory_entry_in_second_position_names_that_position():
    with pytest.raises(ValueError) as excinfo:
        unpark_mod._validate_added_files(["pipeline/foo.py", "docs/"])
    assert "entry #2" in str(excinfo.value)


def test_add_files_file_entry_is_accepted():
    assert unpark_mod._validate_added_files(["pipeline/foo.py"]) == ["pipeline/foo.py"]


# ---------------------------------------------------------------------------
# 3. Scope gate: the violation line names the directory entry
# ---------------------------------------------------------------------------
def test_scope_gate_names_directory_entry_on_a_path_under_it():
    lines = scope_gate.scope_violations(
        ["web/src/environments/environment.ts"],
        ["web/src/environments/"],
        set(),
    )
    assert len(lines) == 1
    assert lines[0] == (
        "web/src/environments/environment.ts: outside this story's `files` scope "
        "(`web/src/environments/` is a directory entry; `files` matches exact paths only)"
    )


def test_scope_gate_line_for_a_path_without_a_directory_entry_is_unchanged():
    lines = scope_gate.scope_violations(["web/y.ts"], ["web/x.ts"], set())
    assert lines == ["web/y.ts: outside this story's `files` scope"]
