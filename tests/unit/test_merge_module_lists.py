"""Module-list completeness check for the overlord's diff evidence (ome-03)."""

from __future__ import annotations

from pipeline import merge_diff_evidence as evidence
from pipeline.merge_module_lists import (
    ListSources,
    missing_entries,
    module_lists_report,
)

PROTECTED = "PROTECTED_MODULES"
VERDICT = "_VERDICT_FORMING_MODULES"

OLD_LISTED = "def a():\n    return 1\n\n\ndef b():\n    return 2\n"
NEW_LISTED = "def a():\n    return 1\n"


def _protected(*paths: str) -> str:
    return "PROTECTED_MODULES = frozenset({" + ", ".join(repr(p) for p in paths) + "})\n"


def _verdict(*names: str) -> str:
    return "_VERDICT_FORMING_MODULES = (" + "".join(repr(n) + ", " for n in names) + ")\n"


def _sources(protected_head: str, verdict_head: str | None = None) -> ListSources:
    return {
        PROTECTED: (_protected("pipeline/old.py"), protected_head),
        VERDICT: (_verdict("old.py"), verdict_head if verdict_head is not None else _verdict("old.py")),
    }


def _split(sources: ListSources, new: str = "pipeline/new.py") -> list[str]:
    return module_lists_report(
        added=[new],
        changed=[("pipeline/old.py", OLD_LISTED, NEW_LISTED)],
        sources=sources,
    )


def test_split_with_new_module_listed_is_complete():
    sources = _sources(_protected("pipeline/old.py", "pipeline/new.py"), _verdict("old.py", "new.py"))
    assert _split(sources) == ["module lists: complete"]


def test_split_with_new_module_unlisted_is_named():
    report = _split(_sources(_protected("pipeline/old.py")))
    assert (
        "pipeline/new.py: new module, MISSING from PROTECTED_MODULES "
        "(listed modules that lost code: pipeline/old.py)"
    ) in report
    assert "module lists: complete" not in report


def test_new_file_without_listed_file_losing_code_is_not_flagged():
    report = module_lists_report(
        added=["pipeline/new.py"],
        changed=[("pipeline/old.py", OLD_LISTED, OLD_LISTED + "\n\ndef c():\n    return 3\n")],
        sources=_sources(_protected("pipeline/old.py")),
    )
    assert report == ["module lists: complete"]


def _lines(count: int) -> str:
    return "".join(f"x{i} = {i}\n" for i in range(count))


def test_nineteen_removed_lines_without_a_function_is_not_flagged():
    report = module_lists_report(
        added=["pipeline/new.py"],
        changed=[("pipeline/old.py", _lines(30), _lines(11))],
        sources=_sources(_protected("pipeline/old.py")),
    )
    assert report == ["module lists: complete"]


def test_twenty_removed_lines_is_flagged():
    report = module_lists_report(
        added=["pipeline/new.py"],
        changed=[("pipeline/old.py", _lines(30), _lines(10))],
        sources=_sources(_protected("pipeline/old.py")),
    )
    assert any("MISSING from PROTECTED_MODULES" in line for line in report)


def test_missing_from_one_list_is_reported_once_for_that_list():
    sources = _sources(_protected("pipeline/old.py", "pipeline/new.py"), _verdict("old.py"))
    report = _split(sources)
    assert len(report) == 1
    assert "MISSING from _VERDICT_FORMING_MODULES (" in report[0]


def test_verdict_list_names_are_matched_under_pipeline_directory():
    sources = _sources(_protected("pipeline/old.py", "pipeline/new.py"), _verdict("old.py", "new.py"))
    assert _split(sources) == ["module lists: complete"]


def test_file_listed_only_at_base_still_counts_as_listed():
    sources = {
        PROTECTED: (_protected("pipeline/old.py"), _protected("pipeline/new.py")),
        VERDICT: (_verdict(), _verdict()),
    }
    assert _split(sources) == ["module lists: complete"]


def test_unparseable_list_is_unavailable_for_that_list_only():
    sources = _sources("PROTECTED_MODULES = (", _verdict("old.py"))
    report = _split(sources)
    assert "module lists: unavailable (PROTECTED_MODULES)" in report
    assert any("MISSING from _VERDICT_FORMING_MODULES" in line for line in report)


def test_missing_source_is_unavailable():
    sources = {PROTECTED: (None, None), VERDICT: (_verdict("old.py"), _verdict("old.py", "new.py"))}
    report = _split(sources)
    assert report == ["module lists: unavailable (PROTECTED_MODULES)"]


def test_assignment_absent_from_source_is_unavailable():
    sources = _sources("OTHER = 1\n", _verdict("old.py", "new.py"))
    assert "module lists: unavailable (PROTECTED_MODULES)" in _split(sources)


def test_new_test_file_is_ignored():
    report = module_lists_report(
        added=["tests/unit/test_new.py", "pipeline/test_helpers.py"],
        changed=[("pipeline/old.py", OLD_LISTED, NEW_LISTED)],
        sources=_sources(_protected("pipeline/old.py")),
    )
    assert report == ["module lists: complete"]


def test_new_file_outside_scanned_directories_is_ignored():
    report = module_lists_report(
        added=["docs/new.py"],
        changed=[("pipeline/old.py", OLD_LISTED, NEW_LISTED)],
        sources=_sources(_protected("pipeline/old.py")),
    )
    assert report == ["module lists: complete"]


def test_garbage_input_never_raises():
    report = module_lists_report(
        added=["pipeline/new.py"],
        changed=[("pipeline/old.py", "def (:", None)],
        sources=_sources(_protected("pipeline/old.py")),
    )
    assert isinstance(report, list)


def test_render_diff_evidence_reports_missing_module(monkeypatch):
    shown = {
        "base:pipeline/old.py": OLD_LISTED,
        "HEAD:pipeline/old.py": NEW_LISTED,
        "base:pipeline/triage_scope_actions.py": _protected("pipeline/old.py"),
        "HEAD:pipeline/triage_scope_actions.py": _protected("pipeline/old.py"),
        "base:pipeline/review_logic.py": _verdict("old.py"),
        "HEAD:pipeline/review_logic.py": _verdict("old.py", "new.py"),
    }

    def fake_git(story, *command):
        if command[0] == "merge-base":
            return "base\n"
        if command[0] == "show":
            return shown.get(command[1])
        if command[:2] == ("diff", "--no-ext-diff") and "--diff-filter=A" in command:
            return "pipeline/new.py\n"
        if "--name-only" in command:
            return "pipeline/new.py\npipeline/old.py\n"
        return ""

    monkeypatch.setattr(evidence, "_git_output", fake_git)
    block = evidence.render_diff_evidence({"key": "k", "worktree": "/w", "files": []})
    assert (
        "pipeline/new.py: new module, MISSING from PROTECTED_MODULES "
        "(listed modules that lost code: pipeline/old.py)"
    ) in block
    assert "MISSING from _VERDICT_FORMING_MODULES" not in block


def test_missing_line_no_longer_guesses_the_source():
    report = _split(_sources(_protected("pipeline/old.py")))
    assert not any("split from listed" in line for line in report)


def test_missing_line_names_three_modules_then_counts_the_rest():
    changed = [(f"pipeline/old{i}.py", OLD_LISTED, NEW_LISTED) for i in range(5)]
    listed = _protected(*(f"pipeline/old{i}.py" for i in range(5)))
    report = module_lists_report(
        added=["pipeline/new.py"],
        changed=changed,
        sources={PROTECTED: (listed, listed), VERDICT: (_verdict("old.py"), _verdict("old.py"))},
    )
    assert report == [
        (
            "pipeline/new.py: new module, MISSING from PROTECTED_MODULES "
            "(listed modules that lost code: pipeline/old0.py, pipeline/old1.py, "
            "pipeline/old2.py, and 2 more)"
        )
    ]


def test_missing_entries_returns_only_the_missing_lines():
    report = _split(_sources(_protected("pipeline/old.py")))
    assert missing_entries(report + ["module lists: unavailable"]) == report


def test_missing_entries_is_empty_for_complete_and_unavailable():
    assert missing_entries(["module lists: complete"]) == []
    assert missing_entries(["module lists: unavailable (PROTECTED_MODULES)"]) == []
    assert missing_entries([]) == []


def test_missing_entries_ignores_near_miss_wording():
    lines = [
        "pipeline/new.py: new module, missing from PROTECTED_MODULES",
        "pipeline/new.py: MISSING from PROTECTED_MODULES",
        "module lists: complete (nothing MISSING from any list)",
    ]
    assert missing_entries(lines) == []
