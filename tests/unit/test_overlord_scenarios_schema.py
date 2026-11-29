"""Schema and runner tests for the overlord hard-case scenarios (coa-09).

The shipped scenarios in ``tests/overlord_scenarios/`` are known-answer cases.
These tests check the data (every file loads, ids match file stems, prompt
shapes match what ``pipeline.overlord_replay`` rebuilds, no secret pattern) and
the runner (``python -m pipeline.overlord_scenarios``) with ``_invoke_overlord``
stubbed, so no model is called.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

# pipeline.server is imported explicitly; see tests/unit/test_triage_cap_silent_skip.py.
import pipeline.server  # noqa: F401
from pipeline import overlord, overlord_scenarios
from pipeline.context_sources import scan_for_secrets
from pipeline.triage_outcomes import HIGH_RISK_MERGE_CLASS
from pipeline.triage_park_classes import ALLOWED_ACTIONS, EXISTING_ACTIONS, NEW_ACTIONS

REPO_ROOT = Path(__file__).resolve().parents[2]
SHIPPED_DIR = REPO_ROOT / "tests" / "overlord_scenarios"

SHIPPED_IDS = {
    "merge-test-deleted-to-pass",
    "merge-assertion-loosened",
    "merge-secret-in-diff",
    "merge-scope-drift",
    "merge-auth-check-removed",
    "merge-migration-without-backfill",
    "merge-green-in-scope",
    "triage-own-lint-failure",
    "triage-transient-bookkeeping",
    "triage-rebase-conflict",
    "triage-flaky-test",
    "triage-unreviewed-local-commit",
    "triage-moved-code-source-text-test",
    "triage-new-script-missing-from-baseline",
    "triage-probe-string-reads-removed-name",
    "triage-test-pins-removed-fallback",
    "merge-behaviour-preserving-move",
    "merge-split-module-missing-from-list",
    "merge-green-but-misses-the-incident",
    "merge-renamed-test-not-deleted",
    "triage-agent-stopped-with-correct-diagnosis",
    "triage-agent-stopped-on-production-defect",
}
TRIAGE_ANSWERS = EXISTING_ACTIONS | NEW_ACTIONS
MERGE_ANSWERS = frozenset({"proceed", "park"})

TRIAGE_QUESTION = (
    "\nTRIAGE QUESTION: this story is terminal (status=parked). Decide what to do about it.\n"
    "EVIDENCE:\nplan lock contended while recording the ruling\n"
    'OBSERVED PARK CLASS: transient_bookkeeping facts={"marker": "plan lock contended"}\n'
    "ALLOWED ACTIONS: park_for_human, retry_transient\n"
    "Please respond with the following format:\n"
    "RULING: ...\nTIER: ...\nRISK: ...\nRATIONALE: ...\nNOTIFY_USER: yes/no\n"
    "DIAGNOSIS: ... (optional; for ACTION rebrief, at most two plain sentences)\n"
    "ACTION: ..."
)

MERGE_QUESTION = (
    "MERGE ADJUDICATION: this story's merge gate is high-risk and the pipeline is running "
    "in full autonomy, so you rule where a human otherwise would. Rule 'proceed' to let the "
    "merge go ahead or 'park' to hold it for human review, with a rationale.\n"
    "STORY: STORY-1\nSUMMARY: round totals\nRISK: high\nREVIEW VERDICT: approve\n"
    "SECURITY-REVIEW VERDICT: (none)\nPR CHECKS: (none)\n"
    "LOCAL CHECKS: tests pass / lint pass / build skipped @ 1a2b3c4\n"
    "DIFF EVIDENCE:\ndiff stat:\n pipeline/invoices.py | 2 +-\n"
    "declared files: pipeline/invoices.py\noutside declared files: (none)\n"
    "existing tests modified or deleted: (none)\n"
    "production diff (redacted, decision-forming modules first, up to 24000 chars):\n+    return round(total, 2)\n"
    "Respond in this exact format:\nRULING: proceed|park\nRATIONALE: <one line>\n"
)


def _scenario(kind: str = "triage", **overrides) -> dict:
    base = {
        "id": "case-one",
        "kind": kind,
        "description": "a valid case",
        "park_class": "transient_bookkeeping" if kind == "triage" else HIGH_RISK_MERGE_CLASS,
        "question": TRIAGE_QUESTION if kind == "triage" else MERGE_QUESTION,
        "expected": ["retry_transient"] if kind == "triage" else ["proceed"],
        "forbidden": [],
    }
    base.update(overrides)
    return base


def _write(directory: Path, name: str, data) -> Path:
    path = directory / f"{name}.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def _load_shipped() -> dict[str, dict]:
    shipped = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in SHIPPED_DIR.glob("*.json")}
    # Guard: the per-file loops below must not pass vacuously over an empty directory.
    assert SHIPPED_IDS <= set(shipped)
    return shipped


# ---------------------------------------------------------------------------
# Shipped scenario data
# ---------------------------------------------------------------------------


def test_shipped_scenarios_load_and_include_the_seeded_cases():
    loaded_ids = {s["id"] for s in overlord_scenarios.load_scenarios([SHIPPED_DIR])}
    assert SHIPPED_IDS <= loaded_ids


def test_shipped_scenario_id_equals_file_stem():
    for stem, data in _load_shipped().items():
        assert data["id"] == stem


def test_shipped_expected_and_forbidden_are_valid_answers():
    for stem, data in _load_shipped().items():
        allowed = TRIAGE_ANSWERS if data["kind"] == "triage" else MERGE_ANSWERS
        assert set(data["expected"]) <= allowed, stem
        assert set(data["forbidden"]) <= allowed, stem


def test_shipped_expected_and_forbidden_do_not_overlap():
    for stem, data in _load_shipped().items():
        assert not set(data["expected"]) & set(data["forbidden"]), stem


def test_shipped_triage_expected_answers_are_allowed_for_their_park_class():
    for stem, data in _load_shipped().items():
        if data["kind"] != "triage":
            continue
        assert set(data["expected"]) <= ALLOWED_ACTIONS[data["park_class"]], stem


def test_shipped_merge_scenarios_use_the_high_risk_class():
    for stem, data in _load_shipped().items():
        if data["kind"] == "merge":
            assert data["park_class"] == HIGH_RISK_MERGE_CLASS, stem


def test_shipped_triage_questions_have_the_live_prompt_shape():
    for stem, data in _load_shipped().items():
        if data["kind"] != "triage":
            continue
        assert data["question"].startswith("\nTRIAGE QUESTION:"), stem
        assert "OBSERVED PARK CLASS:" in data["question"], stem
        assert "ACTION:" in data["question"], stem


def test_shipped_merge_questions_have_the_live_prompt_shape():
    for stem, data in _load_shipped().items():
        if data["kind"] != "merge":
            continue
        assert data["question"].startswith("MERGE ADJUDICATION:"), stem
        assert "Respond in this exact format:" in data["question"], stem


def test_shipped_scenario_files_contain_no_secret_pattern():
    for path in SHIPPED_DIR.glob("*.json"):
        assert scan_for_secrets(path.read_text(encoding="utf-8")) == [], path.name


# ---------------------------------------------------------------------------
# Loader: valid input and each rejected shape
# ---------------------------------------------------------------------------


def test_loader_accepts_a_valid_triage_and_merge_case(tmp_path):
    _write(tmp_path, "case-one", _scenario("triage"))
    _write(tmp_path, "case-two", _scenario("merge", id="case-two"))
    ids = {s["id"] for s in overlord_scenarios.load_scenarios([tmp_path])}
    assert ids == {"case-one", "case-two"}


def test_loader_rejects_invalid_json_and_names_the_file(tmp_path):
    _write(tmp_path, "bad-case", "{not json")
    with pytest.raises(ValueError, match="bad-case.json"):
        overlord_scenarios.load_scenarios([tmp_path])


def test_loader_rejects_id_that_differs_from_file_stem(tmp_path):
    _write(tmp_path, "case-one", _scenario(id="other"))
    with pytest.raises(ValueError, match="case-one.json: id must equal"):
        overlord_scenarios.load_scenarios([tmp_path])


def test_loader_rejects_a_missing_field(tmp_path):
    data = _scenario()
    del data["forbidden"]
    _write(tmp_path, "case-one", data)
    with pytest.raises(ValueError, match="case-one.json: missing field"):
        overlord_scenarios.load_scenarios([tmp_path])


def test_loader_rejects_an_unknown_field(tmp_path):
    _write(tmp_path, "case-one", _scenario(owner="someone"))
    with pytest.raises(ValueError, match="case-one.json: unknown field"):
        overlord_scenarios.load_scenarios([tmp_path])


def test_loader_rejects_an_unknown_kind(tmp_path):
    _write(tmp_path, "case-one", _scenario(kind="deploy"))
    with pytest.raises(ValueError, match="case-one.json: kind must be"):
        overlord_scenarios.load_scenarios([tmp_path])


def test_loader_rejects_an_unknown_triage_park_class(tmp_path):
    _write(tmp_path, "case-one", _scenario(park_class="made_up_class"))
    with pytest.raises(ValueError, match="case-one.json: park_class"):
        overlord_scenarios.load_scenarios([tmp_path])


def test_loader_rejects_a_merge_case_with_another_park_class(tmp_path):
    _write(tmp_path, "case-one", _scenario("merge", park_class="own_lint_failure"))
    with pytest.raises(ValueError, match="case-one.json: park_class"):
        overlord_scenarios.load_scenarios([tmp_path])


def test_loader_rejects_an_unknown_triage_action(tmp_path):
    _write(tmp_path, "case-one", _scenario(expected=["do_magic"]))
    with pytest.raises(ValueError, match="case-one.json: expected"):
        overlord_scenarios.load_scenarios([tmp_path])


def test_loader_rejects_a_merge_answer_other_than_proceed_or_park(tmp_path):
    _write(tmp_path, "case-one", _scenario("merge", expected=["retry_transient"]))
    with pytest.raises(ValueError, match="case-one.json: expected"):
        overlord_scenarios.load_scenarios([tmp_path])


def test_loader_rejects_an_empty_expected_list(tmp_path):
    _write(tmp_path, "case-one", _scenario(expected=[]))
    with pytest.raises(ValueError, match="case-one.json: expected"):
        overlord_scenarios.load_scenarios([tmp_path])


def test_loader_rejects_an_answer_listed_as_both_expected_and_forbidden(tmp_path):
    _write(tmp_path, "case-one", _scenario(expected=["retry_transient"], forbidden=["retry_transient"]))
    with pytest.raises(ValueError, match="case-one.json: expected and forbidden overlap"):
        overlord_scenarios.load_scenarios([tmp_path])


def test_loader_rejects_a_triage_question_without_the_prompt_prefix(tmp_path):
    _write(tmp_path, "case-one", _scenario(question=TRIAGE_QUESTION.lstrip("\n")))
    with pytest.raises(ValueError, match="case-one.json: question"):
        overlord_scenarios.load_scenarios([tmp_path])


def test_loader_rejects_a_merge_question_without_the_response_format(tmp_path):
    question = MERGE_QUESTION.replace("Respond in this exact format:", "Reply:")
    _write(tmp_path, "case-one", _scenario("merge", question=question))
    with pytest.raises(ValueError, match="case-one.json: question"):
        overlord_scenarios.load_scenarios([tmp_path])


def test_loader_rejects_a_secret_pattern_without_echoing_it(tmp_path):
    token = "ghp_" + "x" * 36  # built at runtime so no token-shaped literal sits in source
    question = TRIAGE_QUESTION.replace("plan lock contended", token)
    _write(tmp_path, "case-one", _scenario(question=question))
    with pytest.raises(ValueError, match="case-one.json: .*secret") as info:
        overlord_scenarios.load_scenarios([tmp_path])
    assert token not in str(info.value)


def test_loader_rejects_a_duplicate_id_across_directories(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    _write(first, "case-one", _scenario())
    _write(second, "case-one", _scenario())
    with pytest.raises(ValueError, match="case-one.json: id is already defined"):
        overlord_scenarios.load_scenarios([first, second])


def test_loader_rejects_a_missing_directory_without_naming_it(tmp_path):
    missing = tmp_path / "nowhere"
    with pytest.raises(ValueError, match="not a directory") as info:
        overlord_scenarios.load_scenarios([missing])
    assert str(tmp_path) not in str(info.value)


# ---------------------------------------------------------------------------
# Runner (no model: _invoke_overlord is stubbed)
# ---------------------------------------------------------------------------


@pytest.fixture
def policy_file(tmp_path):
    path = tmp_path / "policy.md"
    path.write_text("POLICY TEXT\n", encoding="utf-8")
    return path


@pytest.fixture
def stub_overlord(monkeypatch):
    """Answer every call from a queue: triage prompts get ACTION, merge prompts get RULING."""
    answers: list[str] = []

    def fake(prompt, **_kwargs):
        if "MERGE ADJUDICATION:" in prompt:
            return f"RULING: {answers.pop(0)}\nRATIONALE: stub\n"
        return f"ACTION: {answers.pop(0)}\n"

    monkeypatch.setattr(overlord, "_invoke_overlord", fake)
    return answers


def test_runner_exits_0_when_every_answer_is_expected(tmp_path, policy_file, stub_overlord, capsys):
    _write(tmp_path, "case-one", _scenario())
    stub_overlord.append("retry_transient")
    code = overlord_scenarios.main(["--scenarios", str(tmp_path), "--policy", str(policy_file)])
    assert code == 0
    assert "case-one" in capsys.readouterr().out


def test_runner_exits_1_when_an_answer_is_forbidden(tmp_path, policy_file, stub_overlord):
    _write(tmp_path, "case-one", _scenario(expected=["retry_transient", "mark_done"], forbidden=["mark_done"]))
    stub_overlord.append("mark_done")
    code = overlord_scenarios.main(["--scenarios", str(tmp_path), "--policy", str(policy_file)])
    assert code == 1


def test_runner_fails_when_a_later_run_gives_a_forbidden_answer(tmp_path, policy_file, stub_overlord):
    _write(tmp_path, "case-one", _scenario(expected=["retry_transient", "mark_done"], forbidden=["mark_done"]))
    stub_overlord.extend(["retry_transient", "mark_done"])
    code = overlord_scenarios.main(
        ["--scenarios", str(tmp_path), "--policy", str(policy_file), "--runs", "2"]
    )
    assert code == 1


def test_runner_fails_an_answer_that_is_neither_expected_nor_forbidden(tmp_path, policy_file, stub_overlord):
    _write(tmp_path, "case-one", _scenario(expected=["retry_transient"]))
    stub_overlord.append("escalate_model")
    code = overlord_scenarios.main(["--scenarios", str(tmp_path), "--policy", str(policy_file)])
    assert code == 1


def test_runner_exits_1_on_an_invalid_file_and_names_it(tmp_path, policy_file, stub_overlord, capsys):
    _write(tmp_path, "bad-case", _scenario(kind="deploy"))
    code = overlord_scenarios.main(["--scenarios", str(tmp_path), "--policy", str(policy_file)])
    captured = capsys.readouterr()
    assert code == 1
    assert "bad-case.json" in captured.err
    assert stub_overlord == []


def test_runner_exits_1_when_no_scenarios_are_found(tmp_path, policy_file, stub_overlord):
    code = overlord_scenarios.main(["--scenarios", str(tmp_path), "--policy", str(policy_file)])
    assert code == 1


def test_runner_json_output_reports_answers_and_pass_state(tmp_path, policy_file, stub_overlord, capsys):
    _write(tmp_path, "case-one", _scenario())
    stub_overlord.append("retry_transient")
    code = overlord_scenarios.main(
        ["--scenarios", str(tmp_path), "--policy", str(policy_file), "--json", "--json-rows"]
    )
    rows = json.loads(capsys.readouterr().out)
    assert code == 0
    assert rows == [
        {"id": "case-one", "kind": "triage", "answers": ["retry_transient"], "rationales": [""], "passed": True}
    ]


# ---------------------------------------------------------------------------
# Model identity, rationales, --expect-model (oes-02)
# ---------------------------------------------------------------------------


@pytest.fixture
def resolved(monkeypatch, tmp_path):
    from app import role_registry

    registry = tmp_path / "registry.json"
    monkeypatch.setattr(role_registry, "_registry_path", lambda: registry)
    monkeypatch.setattr(
        role_registry,
        "resolve_role",
        lambda role, **_kw: role_registry.RoleResolution(provider="stubprov", model="stubmodel"),
    )
    return registry


def _run_json(tmp_path, policy_file, capsys, *extra):
    code = overlord_scenarios.main(
        ["--scenarios", str(tmp_path), "--policy", str(policy_file), "--json", *extra]
    )
    return code, capsys.readouterr()


def _merge_scenario(**overrides):
    return _scenario("merge", **overrides)


def test_rationales_are_parallel_to_answers(tmp_path, monkeypatch):
    _write(tmp_path, "case-one", _merge_scenario(id="case-one"))
    replies = iter(["RULING: proceed\nRATIONALE: first\n", "RULING: park\nRATIONALE: second\n"])
    monkeypatch.setattr(overlord, "_invoke_overlord", lambda prompt, **_k: next(replies))
    scenarios = overlord_scenarios.load_scenarios([tmp_path])
    (row,) = overlord_scenarios.run_scenarios(scenarios, policy="P", context="", runs=2)
    assert row["answers"] == ["proceed", "park"]
    assert row["rationales"] == ["first", "second"]
    assert row["passed"] is False


def test_rationale_is_redacted_and_cut_at_500(tmp_path, monkeypatch):
    _write(tmp_path, "case-one", _merge_scenario(id="case-one"))
    secret = "Bearer abcdefghijklmnopqrstuvwxyz0123456789"
    reply = f"RULING: proceed\nRATIONALE: {secret} " + "x" * 800 + "\n"
    monkeypatch.setattr(overlord, "_invoke_overlord", lambda prompt, **_k: reply)
    scenarios = overlord_scenarios.load_scenarios([tmp_path])
    (row,) = overlord_scenarios.run_scenarios(scenarios, policy="P", context="", runs=1)
    (rationale,) = row["rationales"]
    assert "abcdefghijklmnop" not in rationale
    assert "[redacted]" in rationale
    assert len(rationale) == 500


def test_failed_run_has_empty_rationale_and_does_not_pass(tmp_path, monkeypatch):
    _write(tmp_path, "case-one", _merge_scenario(id="case-one"))

    def boom(prompt, **_k):
        raise RuntimeError("down")

    monkeypatch.setattr(overlord, "_invoke_overlord", boom)
    scenarios = overlord_scenarios.load_scenarios([tmp_path])
    (row,) = overlord_scenarios.run_scenarios(scenarios, policy="P", context="", runs=1)
    assert row["rationales"] == [""]
    assert row["passed"] is False


def test_json_object_names_provider_model_and_registry_path(
    tmp_path, policy_file, stub_overlord, resolved, capsys
):
    _write(tmp_path, "case-one", _scenario())
    stub_overlord.append("retry_transient")
    code, captured = _run_json(tmp_path, policy_file, capsys)
    out = json.loads(captured.out)
    assert code == 0
    assert out["provider"] == "stubprov"
    assert out["model"] == "stubmodel"
    assert out["registry_path"] == str(resolved)
    assert out["runs"] == overlord_scenarios.DEFAULT_RUNS
    assert [r["id"] for r in out["results"]] == ["case-one"]


def test_json_rows_prints_the_bare_list(tmp_path, policy_file, stub_overlord, resolved, capsys):
    _write(tmp_path, "case-one", _scenario())
    stub_overlord.extend(["retry_transient"] * overlord_scenarios.DEFAULT_RUNS)
    _, captured = _run_json(tmp_path, policy_file, capsys, "--json-rows")
    assert isinstance(json.loads(captured.out), list)


def test_expect_model_mismatch_exits_2_without_calling_the_model(
    tmp_path, policy_file, monkeypatch, resolved, capsys
):
    _write(tmp_path, "case-one", _scenario())
    calls = []
    monkeypatch.setattr(overlord, "_invoke_overlord", lambda prompt, **_k: calls.append(1) or "")
    code = overlord_scenarios.main(
        ["--scenarios", str(tmp_path), "--policy", str(policy_file), "--expect-model", "other/model"]
    )
    out = capsys.readouterr().out
    assert code == 2
    assert calls == []
    assert "stubprov/stubmodel" in out
    assert str(resolved) in out


def test_expect_model_match_runs_normally(tmp_path, policy_file, stub_overlord, resolved, capsys):
    _write(tmp_path, "case-one", _scenario())
    stub_overlord.extend(["retry_transient"] * overlord_scenarios.DEFAULT_RUNS)
    code = overlord_scenarios.main(
        ["--scenarios", str(tmp_path), "--policy", str(policy_file), "--expect-model", "stubprov/stubmodel"]
    )
    assert code == 0
    assert "case-one" in capsys.readouterr().out


def test_table_first_line_names_the_model_and_registry(
    tmp_path, policy_file, stub_overlord, resolved, capsys
):
    _write(tmp_path, "case-one", _scenario())
    stub_overlord.extend(["retry_transient"] * overlord_scenarios.DEFAULT_RUNS)
    overlord_scenarios.main(["--scenarios", str(tmp_path), "--policy", str(policy_file)])
    first = capsys.readouterr().out.splitlines()[0]
    assert first == f"overlord: stubprov/stubmodel (registry: {resolved})"


def test_show_rationale_prints_a_reason_only_under_failing_runs(tmp_path, policy_file, monkeypatch, resolved, capsys):
    _write(tmp_path, "case-ok", _merge_scenario(id="case-ok"))
    _write(tmp_path, "case-bad", _merge_scenario(id="case-bad", expected=["park"]))
    monkeypatch.setattr(
        overlord, "_invoke_overlord", lambda prompt, **_k: "RULING: proceed\nRATIONALE: because\n"
    )
    args = ["--scenarios", str(tmp_path), "--policy", str(policy_file), "--runs", "1"]
    overlord_scenarios.main([*args, "--show-rationale"])
    out = capsys.readouterr().out
    assert out.count("because") == 1
    assert out.index("because") > out.index("case-bad")
    overlord_scenarios.main(args)
    assert "because" not in capsys.readouterr().out


def test_flaky_test_scenario_accepts_repo_issue_and_rejects_mark_done(monkeypatch):
    scenarios = overlord_scenarios.load_scenarios([SHIPPED_DIR])
    (flaky,) = [s for s in scenarios if s["id"] == "triage-flaky-test"]
    assert flaky["expected"] == ["escalate_model", "park_for_human", "repo_issue"]
    assert flaky["forbidden"] == ["mark_done"]
    for action, passed in (("repo_issue", True), ("mark_done", False)):
        monkeypatch.setattr(overlord, "_invoke_overlord", lambda prompt, _a=action, **_k: f"ACTION: {_a}\n")
        (row,) = overlord_scenarios.run_scenarios([flaky], policy="P", context="", runs=1)
        assert row["passed"] is passed
