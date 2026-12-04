"""LOCAL CHECKS evidence for the high-risk merge ruling (mec-02).

The overlord's prompt named a story ``?`` when the key came from the
adjudication context, reported a check that had nothing to run as ``skipped``,
and called a shadow ruling's absent local checks ``not run`` (by design). These
tests pin the corrections and the negative cases that must not change:

* the ``STORY:`` line names the resolved key, and ``?`` only with no key;
* acceptance and build checks with nothing to run record ``none``, and a real
  pass or fail, or a disabled build gate, record as before;
* ``tests none`` and ``build none`` render with their reason; ``skipped``
  renders as before; a red ``none`` test still parks;
* a shadow ruling with no stored result renders its own wording;
* the policy says so, and keeps its missing-evidence sentence.

The detached and inline checks run against stubbed external boundaries (git
head, the test and build commands, the lint gate); no network is used.
"""

import json
import subprocess
from pathlib import Path

import pipeline.ci as _pipeline_ci

# pre-existing import cycle: pipeline.server must be imported first
import pipeline.server  # noqa: F401
from pipeline import merge as merge_mod
from pipeline import merge_local_checks, merge_reverify
from pipeline import overlord as overlord_mod
from pipeline import server as server_mod

REPO_ROOT = Path(__file__).resolve().parents[2]
PASS_CHECKS = {"state": "pass", "error": ""}
HEAD = "abc1234def5678"
NONE_TESTS_REASON = "this story declares no acceptance test; PR checks are the test evidence"
NO_BUILD_REASON = "no build command"
SHADOW_NOT_RUN = (
    "LOCAL CHECKS: not run (shadow ruling: local checks run only when the ruling "
    "can act; PR checks are the test evidence)"
)


# ---------------------------------------------------------------------------
# The STORY line of the adjudication prompt
# ---------------------------------------------------------------------------


def _adjudicated_prompt(monkeypatch, story, mode="live"):
    """Run one high-risk adjudication and return the prompt it sent."""
    sent = []

    def _overlord(prompt, plan_role_config=None):
        sent.append(prompt)
        return "RULING: park\nRATIONALE: held"

    monkeypatch.setattr(overlord_mod, "_invoke_overlord", _overlord)
    monkeypatch.setattr(merge_mod, "_invoke_pr_checks_gather", lambda *a: None)
    monkeypatch.setattr(merge_mod, "_append_adjudication_decision", lambda *a: None)
    merge_mod._adjudicate_high_risk_merge(story, plan_name="go", mode=mode)
    assert len(sent) == 1
    return sent[0]


def test_story_line_names_the_key_bound_by_the_adjudication_context(monkeypatch):
    story = {"summary": "a manifest story with no key field", "pr_checks": PASS_CHECKS}

    with merge_mod.merge_adjudication_story("mec-02"):
        prompt = _adjudicated_prompt(monkeypatch, story)

    assert "\nSTORY: mec-02\n" in prompt
    assert "STORY: ?" not in prompt


def test_story_line_names_the_key_the_story_record_carries(monkeypatch):
    story = {"key": "mec-02", "summary": "s", "pr_checks": PASS_CHECKS}

    prompt = _adjudicated_prompt(monkeypatch, story)

    assert "\nSTORY: mec-02\n" in prompt


def test_story_line_is_a_question_mark_when_no_key_is_known_anywhere(monkeypatch):
    story = {"summary": "s", "pr_checks": PASS_CHECKS}

    prompt = _adjudicated_prompt(monkeypatch, story)

    assert "\nSTORY: ?\n" in prompt


# ---------------------------------------------------------------------------
# A check with nothing to run records `none`
# ---------------------------------------------------------------------------


class _ManifestStore:
    def __init__(self, path):
        self._path = path

    def records(self):
        return self

    def get_manifest(self, namespace, plan_name):
        return json.loads(self._path.read_text())


def _run_detached_job(tmp_path, monkeypatch, *, acceptance, build):
    manifest = tmp_path / "P.manifest.json"
    manifest.write_text(json.dumps({"epics": {}, "stories": {"S-1": {}}}))
    monkeypatch.setattr(server_mod, "_store", _ManifestStore(manifest))
    monkeypatch.setattr(
        merge_reverify.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=HEAD + "\n", stderr=""),
    )
    monkeypatch.setattr(
        _pipeline_ci,
        "_reverify_acceptance",
        lambda story, path, key, settings=None: acceptance,
    )
    monkeypatch.setattr(
        _pipeline_ci, "_reverify_build", lambda path, settings=None: build
    )
    worktree = tmp_path / "wt"
    worktree.mkdir()
    result_path = tmp_path / "result.json"
    rc = merge_reverify.main(["P", "S-1", str(worktree), str(result_path)])
    return rc, json.loads(result_path.read_text())


def test_detached_job_records_tests_none_when_no_acceptance_test_is_declared(
    tmp_path, monkeypatch
):
    rc, result = _run_detached_job(
        tmp_path,
        monkeypatch,
        acceptance={"state": "none", "error": ""},
        build={"state": "pass", "error": ""},
    )

    assert rc == 0
    assert result["state"] == "pass"
    assert result["checks"] == {"tests": "none", "build": "pass", "lint": "skipped"}


def test_detached_job_records_build_none_when_no_build_command_is_detected(
    tmp_path, monkeypatch
):
    rc, result = _run_detached_job(
        tmp_path,
        monkeypatch,
        acceptance={"state": "pass", "error": ""},
        build={"state": "none", "error": ""},
    )

    assert rc == 0
    assert result["state"] == "pass"
    assert result["checks"] == {"tests": "pass", "build": "none", "lint": "skipped"}


def test_detached_job_keeps_skipped_when_the_build_gate_is_disabled(tmp_path, monkeypatch):
    rc, result = _run_detached_job(
        tmp_path,
        monkeypatch,
        acceptance={"state": "pass", "error": ""},
        build={"state": "none", "error": "build gate disabled"},
    )

    assert rc == 0
    assert result["checks"]["build"] == "skipped"


def test_detached_job_still_records_a_real_acceptance_pass(tmp_path, monkeypatch):
    _rc, result = _run_detached_job(
        tmp_path,
        monkeypatch,
        acceptance={"state": "pass", "error": ""},
        build={"state": "pass", "error": ""},
    )

    assert result["checks"]["tests"] == "pass"


def test_detached_job_still_fails_on_a_red_acceptance(tmp_path, monkeypatch):
    rc, result = _run_detached_job(
        tmp_path,
        monkeypatch,
        acceptance={"state": "fail", "error": "1 failed"},
        build={"state": "pass", "error": ""},
    )

    assert rc == 0
    assert result["state"] == "fail"
    assert result["checks"]["tests"] == "fail"


def _run_inline(tmp_path, monkeypatch, *, acceptance, build):
    monkeypatch.setattr(merge_local_checks, "settings_for_plan", lambda plan: None)
    monkeypatch.setattr(
        _pipeline_ci,
        "_reverify_acceptance",
        lambda story, path, key, settings=None: acceptance,
    )
    monkeypatch.setattr(_pipeline_ci, "_reverify_build", lambda path, settings=None: build)
    monkeypatch.setattr(server_mod, "_run_lint_gate", lambda path, env: None)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    return merge_local_checks._inline("go", "S-1", {"worktree": str(worktree)}, HEAD)


def test_inline_run_records_tests_none_and_build_none_and_still_passes(tmp_path, monkeypatch):
    result = _run_inline(
        tmp_path,
        monkeypatch,
        acceptance={"state": "none", "error": ""},
        build={"state": "none", "error": ""},
    )

    assert result["state"] == "pass"
    assert result["checks"] == {"tests": "none", "build": "none", "lint": "not configured"}


def test_inline_run_still_records_a_real_acceptance_pass(tmp_path, monkeypatch):
    result = _run_inline(
        tmp_path,
        monkeypatch,
        acceptance={"state": "pass", "error": ""},
        build={"state": "pass", "error": ""},
    )

    assert result["checks"]["tests"] == "pass"


def test_inline_run_still_fails_on_a_red_acceptance(tmp_path, monkeypatch):
    result = _run_inline(
        tmp_path,
        monkeypatch,
        acceptance={"state": "fail", "error": "1 failed"},
        build={"state": "none", "error": ""},
    )

    assert result["state"] == "fail"
    assert result["checks"]["tests"] == "fail"


def test_inline_run_keeps_skipped_when_the_build_gate_is_disabled(tmp_path, monkeypatch):
    result = _run_inline(
        tmp_path,
        monkeypatch,
        acceptance={"state": "pass", "error": ""},
        build={"state": "none", "error": "build gate disabled"},
    )

    assert result["checks"]["build"] == "skipped"


# ---------------------------------------------------------------------------
# Rendering the LOCAL CHECKS line
# ---------------------------------------------------------------------------


def _result_story(checks, state="pass"):
    return {"local_checks": {"sha": HEAD, "state": state, "checks": checks, "error": ""}}


def test_none_tests_and_none_build_render_their_reasons():
    line = merge_local_checks.render_local_checks_line(
        _result_story({"tests": "none", "lint": "pass", "build": "none"})
    )

    assert line == (
        f"LOCAL CHECKS: tests none ({NONE_TESTS_REASON}) / lint pass / "
        f"build none ({NO_BUILD_REASON}) @ abc1234"
    )


def test_skipped_tests_and_build_render_exactly_as_before():
    line = merge_local_checks.render_local_checks_line(
        _result_story({"tests": "skipped", "lint": "pass", "build": "skipped"})
    )

    assert line == "LOCAL CHECKS: tests skipped / lint pass / build skipped @ abc1234"


def test_a_red_none_tests_result_still_parks_through_the_existing_verdict():
    story = _result_story({"tests": "none", "lint": "fail", "build": "none"}, state="fail")

    verdict = merge_local_checks._verdict(story, HEAD)

    assert verdict == {
        "action": "park",
        "reason": f"high risk held: local checks red @ {HEAD[:7]}",
    }


def test_a_passing_none_tests_result_is_not_a_park():
    story = _result_story({"tests": "none", "lint": "pass", "build": "none"})

    assert merge_local_checks._verdict(story, HEAD) is None


# ---------------------------------------------------------------------------
# Shadow rulings
# ---------------------------------------------------------------------------


def test_shadow_ruling_with_no_result_says_local_checks_run_only_when_it_can_act():
    assert merge_local_checks.render_local_checks_line({}, "shadow") == SHADOW_NOT_RUN


def test_live_ruling_with_no_result_still_says_not_run():
    assert merge_local_checks.render_local_checks_line({}, "live") == "LOCAL CHECKS: not run"


def test_shadow_ruling_with_a_stored_result_renders_the_result():
    story = _result_story({"tests": "pass", "lint": "pass", "build": "pass"})

    line = merge_local_checks.render_local_checks_line(story, "shadow")

    assert line == "LOCAL CHECKS: tests pass / lint pass / build pass @ abc1234"


def test_shadow_prompt_carries_the_shadow_wording_not_a_missing_result(monkeypatch):
    prompt = _adjudicated_prompt(
        monkeypatch, {"key": "mec-02", "summary": "s", "pr_checks": PASS_CHECKS}, mode="shadow"
    )

    assert SHADOW_NOT_RUN in prompt


# ---------------------------------------------------------------------------
# Policy text
# ---------------------------------------------------------------------------


def _local_checks_bullet():
    """The LOCAL CHECKS bullet, with its line wrapping folded into single spaces."""
    text = (REPO_ROOT / "overlord-policy.md").read_text()
    start = text.index("- In a high-risk merge adjudication the `LOCAL CHECKS` line")
    return " ".join(text[start : text.index("\n- ", start + 1)].split())


def test_policy_says_tests_none_means_no_acceptance_test_and_pr_checks_are_the_evidence():
    bullet = _local_checks_bullet()

    assert "`tests none`" in bullet
    assert "declares no acceptance test" in bullet
    assert "PR checks are the test evidence" in bullet


def test_policy_says_a_shadow_not_run_is_by_design_and_not_missing_evidence():
    bullet = _local_checks_bullet()

    assert "`not run (shadow ruling" in bullet
    assert "by design" in bullet
    assert "not missing evidence" in bullet


def test_policy_keeps_the_missing_evidence_sentence():
    assert "`unavailable` or `not run` is missing evidence, not a pass." in _local_checks_bullet()
