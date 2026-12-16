"""Companion-file rules: a predictable companion file missing from ``files`` is reported.

``missing_companions`` is pure: it grades one story against the repository's
``companion_files`` rules. ``companion_text`` renders the gaps for a person.
"""

import logging

import pytest

from pipeline import companion_rules
from pipeline.companion_rules import companion_gaps, companion_text, missing_companions


def _rule(**extra) -> dict:
    return {"needs": ["docs/RUNBOOK.md"], **extra}


def _story(files=None, brief="Add the audit action.", **extra) -> dict:
    story = {"summary": "s", "agent_instructions": brief, **extra}
    if files is not None:
        story["files"] = files
    return story


def test_files_only_rule_reports_missing_companion():
    rules = [_rule(when_files=["pipeline/audit_*.py"], why="every audit action is listed")]

    gaps = missing_companions(_story(files=["pipeline/audit_log.py"]), rules)

    assert gaps == [{"needs": ["docs/RUNBOOK.md"], "why": "every audit action is listed"}]


def test_brief_only_rule_reports_missing_companion():
    rules = [_rule(when_brief=["audit action"])]

    gaps = missing_companions(_story(files=["pipeline/x.py"]), rules)

    assert gaps == [{"needs": ["docs/RUNBOOK.md"], "why": ""}]


def test_rule_with_both_conditions_needs_both_to_match():
    rules = [_rule(when_files=["pipeline/*.py"], when_brief=["audit action"])]

    assert missing_companions(_story(files=["pipeline/x.py"], brief="no match"), rules) == []
    assert missing_companions(_story(files=["docs/x.md"]), rules) == []
    assert missing_companions(_story(files=["pipeline/x.py"]), rules) != []


def test_rule_with_both_conditions_present_but_one_unmatched_stays_silent():
    rules = [_rule(when_files=["pipeline/*.py"], when_brief=["never written"])]

    assert missing_companions(_story(files=["pipeline/x.py"]), rules) == []


def test_no_gap_when_every_needed_path_is_declared():
    rules = [_rule(when_brief=["audit action"])]

    gaps = missing_companions(_story(files=["pipeline/x.py", "docs/RUNBOOK.md"]), rules)

    assert gaps == []


def test_only_undeclared_needed_paths_are_reported():
    rules = [
        {
            "needs": ["docs/RUNBOOK.md", "docs/AUDIT.md", "docs/INDEX.md"],
            "when_brief": ["audit action"],
        }
    ]

    gaps = missing_companions(_story(files=["x.py", "docs/AUDIT.md"]), rules)

    assert gaps == [{"needs": ["docs/RUNBOOK.md", "docs/INDEX.md"], "why": ""}]


def test_double_star_glob_matches_nested_declared_file():
    rules = [_rule(when_files=["pipeline/**/*.py"])]

    gaps = missing_companions(_story(files=["pipeline/a/b/c.py"]), rules)

    assert gaps == [{"needs": ["docs/RUNBOOK.md"], "why": ""}]


def test_non_matching_glob_is_silent():
    rules = [_rule(when_files=["app/**/*.py"])]

    assert missing_companions(_story(files=["pipeline/a.py"]), rules) == []


def test_story_without_files_is_ungated():
    rules = [_rule(when_brief=["audit action"])]

    assert missing_companions(_story(files=None), rules) == []


def test_story_with_empty_files_is_ungated():
    rules = [_rule(when_brief=["audit action"])]

    assert missing_companions(_story(files=[]), rules) == []


def test_missing_brief_does_not_match_or_raise():
    rules = [_rule(when_brief=["audit action"])]
    story = {"summary": "s", "files": ["pipeline/x.py"]}

    assert missing_companions(story, rules) == []


@pytest.mark.parametrize("brief", [None, 42, ["audit action"]])
def test_non_string_brief_does_not_match_or_raise(brief):
    rules = [_rule(when_brief=["audit action"])]
    story = _story(files=["pipeline/x.py"], brief=brief)

    assert missing_companions(story, rules) == []


def test_brief_match_is_case_sensitive():
    rules = [_rule(when_brief=["Audit Action"])]

    assert missing_companions(_story(files=["x.py"], brief="audit action"), rules) == []


def test_two_rules_needing_one_path_report_it_once():
    rules = [
        {"needs": ["docs/RUNBOOK.md"], "when_brief": ["audit action"], "why": "first"},
        {"needs": ["docs/RUNBOOK.md"], "when_files": ["pipeline/*.py"], "why": "second"},
    ]

    gaps = missing_companions(_story(files=["pipeline/x.py"]), rules)

    assert gaps == [{"needs": ["docs/RUNBOOK.md"], "why": "first"}]


def test_rule_without_why_reports_empty_why():
    gaps = missing_companions(_story(files=["x.py"]), [_rule(when_brief=["audit action"])])

    assert gaps[0]["why"] == ""


def test_rule_with_no_condition_never_applies():
    gaps = missing_companions(_story(files=["x.py"]), [{"needs": ["docs/RUNBOOK.md"]}])

    assert gaps == []


def test_companion_gaps_reads_repo_config(tmp_path):
    (tmp_path / ".fagan.json").write_text(
        '{"companion_files": [{"when_brief": ["audit action"], "needs": ["docs/RUNBOOK.md"]}]}'
    )

    gaps = companion_gaps(_story(files=["x.py"]), str(tmp_path))

    assert gaps == [{"needs": ["docs/RUNBOOK.md"], "why": ""}]


def test_companion_gaps_empty_without_config(tmp_path):
    assert companion_gaps(_story(files=["x.py"]), str(tmp_path)) == []


def test_companion_gaps_empty_for_blank_repo_root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".fagan.json").write_text(
        '{"companion_files": [{"when_brief": ["audit action"], "needs": ["docs/RUNBOOK.md"]}]}'
    )

    assert companion_gaps(_story(files=["x.py"]), "") == []


def test_companion_gaps_logs_error_type_only_for_invalid_config(tmp_path, caplog):
    (tmp_path / ".fagan.json").write_text(
        '{"companion_files": [{"when_brief": ["secret audit text"], "needs": ["/abs"]}]}'
    )

    with caplog.at_level(logging.WARNING):
        gaps = companion_gaps(_story(files=["x.py"]), str(tmp_path))

    assert gaps == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "RepoConfigError" in warnings[0].getMessage()
    assert "secret audit text" not in warnings[0].getMessage()


def test_companion_text_names_each_path_with_its_why():
    gaps = [{"needs": ["docs/RUNBOOK.md"], "why": "every audit action is listed there"}]

    text = companion_text(gaps)

    assert text == (
        "declare these files too, or the scope gate will send the story back: "
        "docs/RUNBOOK.md (every audit action is listed there)"
    )


def test_companion_text_caps_at_ten_paths_then_counts_the_rest():
    paths = [f"docs/p{i}.md" for i in range(12)]

    text = companion_text([{"needs": paths, "why": ""}])

    assert "docs/p9.md" in text
    assert "docs/p10.md" not in text
    assert text.endswith("and 2 more")


def test_companion_text_has_no_count_suffix_at_exactly_ten_paths():
    paths = [f"docs/p{i}.md" for i in range(10)]

    text = companion_text([{"needs": paths, "why": ""}])

    assert "more" not in text


def test_module_exposes_no_test_prefixed_production_names():
    assert not [n for n in dir(companion_rules) if n.startswith("test_")]
