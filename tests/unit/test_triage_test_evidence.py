"""tfd-02: failing-test evidence, diagnosis cap and rebrief guards for own_test_failure."""

import subprocess

import pytest

import pipeline.triage_rebrief as rb
from pipeline.triage_test_evidence import (
    MAX_TEST_IDS,
    OWN_TEST_DIAGNOSIS_MAX_CHARS,
    diagnosis_cap,
)
from pipeline.triage_test_evidence import (
    test_failure_evidence as build_evidence,
)


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "pipeline").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pipeline" / "widget.py").write_text("X = 1\n")
    (tmp_path / "pipeline" / "other.py").write_text("Y = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "checkout", "-qb", "agent/x")
    (tmp_path / "pipeline" / "widget.py").write_text('X = 2\nTOKEN = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"\n')
    (tmp_path / "pipeline" / "other.py").write_text("Y = 2\n")
    (tmp_path / "tests" / "test_w.py").write_text(
        "from pipeline import widget\n\n\ndef test_a():\n    assert widget.X == 1\n\n\n"
        "class TestC:\n    def test_b(self):\n        assert False\n"
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "work")
    return tmp_path


def _commit_test(repo, name, content):
    (repo / "tests" / name).write_text(content)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", name)


def _story(repo):
    return {"worktree": str(repo), "base_ref": "main"}


OUT = (
    "____ test_a ____\n\n    def test_a():\n>       assert widget.X == 1\nE       assert 2 == 1\n\n"
    "tests/test_w.py:5: AssertionError\n=== short test summary info ===\n"
    "FAILED tests/test_w.py::test_a - assert 2 == 1\n"
)


def test_evidence_contains_source_and_error_excerpt(repo):
    text = build_evidence(_story(repo), ["tests/test_w.py::test_a"], OUT, base="main")
    assert "def test_a():" in text
    assert "assert 2 == 1" in text


def test_class_method_resolves(repo):
    text = build_evidence(_story(repo), ["tests/test_w.py::TestC::test_b"], "", base="main")
    assert "def test_b(self):" in text


def test_diff_limited_to_production_files_named_by_test(repo):
    text = build_evidence(_story(repo), ["tests/test_w.py::test_a"], OUT, base="main")
    assert "pipeline/widget.py" in text
    assert "Y = 2" not in text


def test_secret_in_diff_is_redacted(repo):
    text = build_evidence(_story(repo), ["tests/test_w.py::test_a"], OUT, base="main")
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in text


def test_six_ids_include_five(repo):
    ids = [f"tests/test_w.py::test_n{i}" for i in range(6)]
    text = build_evidence(_story(repo), ids, "", base="main")
    assert MAX_TEST_IDS == 5
    assert text.count("source not found") == 5


def test_long_test_cut_at_60_lines(repo):
    body = "".join(f"    x{i} = {i}\n" for i in range(70))
    _commit_test(repo, "test_long.py", "def test_long():\n" + body)
    text = build_evidence(_story(repo), ["tests/test_long.py::test_long"], "", base="main")
    assert "x58 = 58" in text and "x59 = 59" not in text
    assert "[truncated]" in text


def test_61_line_test_is_cut(repo):
    body = "".join(f"    x{i} = {i}\n" for i in range(60))
    _commit_test(repo, "test_l61.py", "def test_l():\n" + body)
    text = build_evidence(_story(repo), ["tests/test_l61.py::test_l"], "", base="main")
    assert "x58 = 58" in text and "x59 = 59" not in text
    assert "[truncated]" in text


def test_exactly_60_lines_not_truncated(repo):
    body = "".join(f"    x{i} = {i}\n" for i in range(59))
    _commit_test(repo, "test_l60.py", "def test_l():\n" + body)
    text = build_evidence(_story(repo), ["tests/test_l60.py::test_l"], "", base="main")
    assert "x58 = 58" in text
    assert "[truncated]" not in text.split("production diff")[0]


@pytest.mark.parametrize("node", ["../etc/x.py::test_a", "tests/../x.py::test_a", "/abs/x.py::test_a"])
def test_unsafe_ids_skipped(repo, node):
    text = build_evidence(_story(repo), [node], "", base="main")
    assert node not in text


def test_missing_file_gives_source_not_found(repo):
    text = build_evidence(_story(repo), ["tests/test_gone.py::test_a"], "", base="main")
    assert "tests/test_gone.py::test_a: source not found" in text


def test_no_matching_file_gives_diff_stat_only(repo):
    _commit_test(repo, "test_z.py", "def test_z():\n    assert False\n")
    text = build_evidence(_story(repo), ["tests/test_z.py::test_z"], "", base="main")
    assert "pipeline/widget.py |" in text
    assert "X = 2" not in text


def test_error_excerpt_capped_at_30_lines(repo):
    out = "____ test_a ____\n" + "".join(f"E   line{i}\n" for i in range(50)) + "==== end ====\n"
    text = build_evidence(_story(repo), ["tests/test_w.py::test_a"], out, base="main")
    assert "line28" in text and "line31" not in text


def test_cap_is_2000_for_own_test_failure():
    assert OWN_TEST_DIAGNOSIS_MAX_CHARS == 2000
    assert diagnosis_cap("own_test_failure") == 2000
    assert diagnosis_cap("own_lint_failure") == rb.DIAGNOSIS_MAX_CHARS == 600


# --- execute_rebrief -------------------------------------------------------

IDS = ["tests/test_w.py::test_a"]


def _setup(monkeypatch, name="own_test_failure", ids=IDS):
    parks = []
    notes = []
    monkeypatch.setattr(rb, "_park", lambda p, k, s, reason: parks.append(reason) or "park")
    monkeypatch.setattr(rb, "_notify_user", lambda *a, **k: notes.append(a))
    from pipeline.triage_park_classes import ParkClass

    monkeypatch.setattr(rb, "_park_class", lambda story: ParkClass(name, {"failing_ids": ids}))
    return parks, notes


def _run(diag, story=None):
    story = story if story is not None else {"status": "parked"}
    return rb.execute_rebrief("p", "k", story, {"diagnosis": diag}, {}), story


def test_2000_chars_kept_and_2001_cut(monkeypatch):
    _setup(monkeypatch)
    base = "test_a fails. "
    result, story = _run(base + "x" * (2000 - len(base)))
    assert result == "rebrief" and len(story["triage_diagnosis"][-1]["text"]) == 2000
    story2 = {"status": "parked"}
    _run(base + "y" * (2001 - len(base)), story2)
    assert len(story2["triage_diagnosis"][-1]["text"]) == 2000


def test_lint_class_still_cut_at_600(monkeypatch):
    _setup(monkeypatch, name="own_lint_failure")
    _, story = _run("z" * 700)
    assert len(story["triage_diagnosis"][-1]["text"]) == 600


def test_diagnosis_naming_test_accepted_by_id_or_function(monkeypatch):
    _setup(monkeypatch)
    assert _run("tests/test_w.py::test_a trips on the change")[0] == "rebrief"
    assert _run("test_a trips on the change")[0] == "rebrief"


def test_diagnosis_not_naming_test_refused(monkeypatch):
    parks, _ = _setup(monkeypatch)
    result, story = _run("The change is wrong somewhere.")
    assert result == "park"
    assert parks == ["rebrief refused: diagnosis does not name a failing test; parked for a human"]
    assert "triage_diagnosis" not in story


def test_other_class_not_required_to_name_test(monkeypatch):
    _setup(monkeypatch, name="own_lint_failure")
    assert _run("no test named")[0] == "rebrief"


def test_repeat_on_same_failing_set_refused(monkeypatch):
    parks, _ = _setup(monkeypatch)
    story = {"status": "parked"}
    assert _run("test_a again", story)[0] == "rebrief"
    story["status"] = "parked"
    assert _run("test_a once more", story)[0] == "park"
    assert parks == ["rebrief refused: same failing tests as the previous rebrief; parked for a human"]


def test_different_failing_set_accepted(monkeypatch):
    _setup(monkeypatch)
    story = {"status": "parked"}
    _run("test_a first", story)
    _setup(monkeypatch, ids=["tests/test_w.py::test_a", "tests/test_w.py::test_c"])
    assert _run("test_c second", story)[0] == "rebrief"
    assert story["triage_diagnosis"][-1]["failing_ids"] == sorted(["tests/test_w.py::test_a", "tests/test_w.py::test_c"])


# --- triage.py wiring ------------------------------------------------------


def _wire(monkeypatch, name="own_test_failure"):
    import pipeline.triage as tr
    from pipeline.triage_park_classes import ParkClass

    monkeypatch.setattr(tr, "classify_park", lambda story, evidence: ParkClass(name, {"failing_ids": IDS}))
    monkeypatch.setattr(tr, "_resolve_base_branch", lambda *_a, **_k: "main")
    monkeypatch.setattr(tr, "test_failure_evidence", lambda *a, **k: "FAILING TEST EVIDENCE")
    return tr


def test_evidence_section_and_prior_rebrief_no(monkeypatch):
    tr = _wire(monkeypatch)
    section = tr._own_test_failure_section("/wt", {"last_test_check": {"stdout_tail": "x"}})
    assert "FAILING TEST EVIDENCE" in section
    assert section.endswith("PRIOR REBRIEF FOR THE SAME FAILING TESTS: no")


def test_prior_rebrief_yes_when_history_has_same_ids(monkeypatch):
    tr = _wire(monkeypatch)
    story = {"triage_diagnosis": [{"failing_ids": sorted(IDS)}]}
    assert tr._own_test_failure_section("/wt", story).endswith("TESTS: yes")


def test_prior_rebrief_no_when_ids_differ(monkeypatch):
    tr = _wire(monkeypatch)
    story = {"triage_diagnosis": [{"failing_ids": ["tests/other.py::t"]}]}
    assert tr._own_test_failure_section("/wt", story).endswith("TESTS: no")


def test_section_empty_for_other_class(monkeypatch):
    tr = _wire(monkeypatch, name="own_lint_failure")
    assert tr._own_test_failure_section("/wt", {}) == ""


def test_collect_triage_evidence_includes_section(monkeypatch):
    tr = _wire(monkeypatch)
    monkeypatch.setattr(tr, "_own_test_failure_section", lambda wt, story: "\nSECTION-MARKER")
    assert tr.collect_triage_evidence("", {"status": "parked"}).endswith("SECTION-MARKER")


def _rule(monkeypatch, name):
    tr = _wire(monkeypatch, name=name)
    prompts = []
    monkeypatch.setattr(tr, "_load_policy", lambda: "POLICY")
    monkeypatch.setattr(tr, "overlord_context", lambda *a, **k: ("", []))
    monkeypatch.setattr(tr, "_plan_role_config", lambda *_a: None)
    monkeypatch.setattr(tr, "_invoke_overlord", lambda prompt, **k: prompts.append(prompt) or "RULING: x")
    tr.rule_on_story("p", "k", {"status": "parked"}, "EVID")
    return prompts[0], tr


def test_rule_on_story_appends_guidance_for_own_test_failure(monkeypatch):
    prompt, tr = _rule(monkeypatch, "own_test_failure")
    assert tr.OWN_TEST_FAILURE_GUIDANCE in prompt


def test_rule_on_story_no_guidance_for_other_class(monkeypatch):
    prompt, tr = _rule(monkeypatch, "own_lint_failure")
    assert tr.OWN_TEST_FAILURE_GUIDANCE not in prompt


def test_non_test_class_history_entry_has_no_failing_ids(monkeypatch):
    _setup(monkeypatch, name="own_lint_failure")
    _, story = _run("anything")
    assert "failing_ids" not in story["triage_diagnosis"][-1]
