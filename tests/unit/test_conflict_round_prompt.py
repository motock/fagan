"""A rebase-conflict round tells the agent to rebase, not to hold off from it.

The three handoffs (merge gate, resumed dispatch, overlord triage) all hand
the implementer a conflict. The dispatch prompt used to close with "never run
git pull, git merge, or git rebase against origin - just commit and push" and
"push the branch, and exit", which told the agent never to resolve the
conflict. A conflict round now closes with its own paragraph that defers to
the conflict instructions; an ordinary story still closes exactly as before.

Mocking policy: the merge-gate and resume writers run for real. Only the
notification seam and the default-branch lookup (a git call) are stubbed.
"""

import pytest

from pipeline import advance as adv
from pipeline import advance_merge_gate_failure as gate
from pipeline import rebase_conflict_feedback as rcf
from pipeline import server as p
from pipeline import unpark as unpark_mod
from pipeline.dispatch_prompt_build import _assemble_spec
from pipeline.rebase_conflict_feedback import (
    _merge_ci_rework_feedback,
    conflict_rework_feedback,
    route_resumed_conflict,
)
from pipeline.triage_rebase import build_rebase_task
from tests.unit._pipeline_mcp_server_test_helpers import (  # noqa: F401
    _isolate_usage_state,
    _read_manifest,
    _write_manifest,
    agents_dir,
    plan_dir,
)

PLAN = "rch"
KEY = "RCH-1"
CONFLICT_ERROR = (
    "rebase: CONFLICT (content): Merge conflict in src/app.py\n"
    "CONFLICT (content): Merge conflict in docs/guide.md"
)
OTHER_CONFLICT_ERROR = "CONFLICT (content): Merge conflict in src/parser.py"
CI_BRIEF = (
    "The merge-gate CI check failed on your submitted branch\n"
    "Gate error: tests/unit/test_parser.py::test_strict FAILED"
)
REVIEW_TEXT = "REQUEST_CHANGES: keep the parser strict about trailing commas."
JOURNAL = [{"step": "step-1", "summary": "Wrote the parser", "next_hint": "add tests"}]

FORBIDDEN_IN_CONFLICT_ROUND = ("git rebase against origin", "push the branch, and exit")
ORDINARY_CLOSING = (
    "The pipeline owns this branch's remote state: never run git pull, "
    "git merge, or git rebase against origin — just commit and push. "
    "If a push is rejected, stop and report it rather than merging.\n\n"
    "When finished, commit your work, push the branch, and exit."
)


def _story(**extra):
    story = {
        "summary": "Parser story",
        "agent_instructions": "Add the strict parser.",
        "persona": "software-engineer",
        "status": "changes_requested",
    }
    story.update(extra)
    return story


def _merge_gate_story():
    story = _story()
    summary = {"notify": []}
    gate._route_conflict_rework("rch-plan", KEY, story, CONFLICT_ERROR, summary)
    return story


def _resumed_story():
    story = _story()
    assert route_resumed_conflict(story, CONFLICT_ERROR, "master") is True
    return story


def _triage_story():
    return _story(
        conflict_handoff=True,
        triage_diagnosis=[
            {"text": build_rebase_task("master", ["src/app.py"], "agent/RCH-1")}
        ],
    )


HANDOFFS = {
    "merge_gate": _merge_gate_story,
    "resumed": _resumed_story,
    "triage": _triage_story,
}


def _prompt(story, *, resumed):
    """Build the prompt the way dispatch does: the transcript resume passes
    no feedback argument, so the story itself must carry the signal."""
    return p._build_dispatch_command(
        story,
        KEY,
        resume_journal=JOURNAL if resumed else None,
        review_feedback=None if resumed else story.get("review_feedback"),
    )["prompt"]


@pytest.fixture(autouse=True)
def _stub_external_seams(monkeypatch):
    monkeypatch.setattr(adv, "_notify_user", lambda *args, **kwargs: None)
    monkeypatch.setattr(adv, "_default_branch", lambda: "master")
    monkeypatch.delenv("PIPELINE_CONFLICT_REWORK_MAX", raising=False)
    monkeypatch.delenv("PIPELINE_REWORK_ON_CONFLICT", raising=False)


# ---------- conflict rounds: what the prompt tells the agent ----------


@pytest.mark.parametrize("resumed", [False, True], ids=["fresh", "resumed"])
@pytest.mark.parametrize("handoff", sorted(HANDOFFS))
@pytest.mark.usefixtures("agents_dir")
def test_conflict_round_prompt_does_not_forbid_the_rebase_or_order_a_push(handoff, resumed):
    prompt = _prompt(HANDOFFS[handoff](), resumed=resumed)

    for phrase in FORBIDDEN_IN_CONFLICT_ROUND:
        assert phrase not in prompt, f"{handoff} prompt still contains {phrase!r}"


@pytest.mark.parametrize("resumed", [False, True], ids=["fresh", "resumed"])
@pytest.mark.parametrize("handoff", sorted(HANDOFFS))
@pytest.mark.usefixtures("agents_dir")
def test_conflict_round_prompt_still_forbids_git_pull_and_git_merge(handoff, resumed):
    prompt = _prompt(HANDOFFS[handoff](), resumed=resumed)

    assert "never run git pull" in prompt
    assert "git merge" in prompt


@pytest.mark.parametrize("resumed", [False, True], ids=["fresh", "resumed"])
@pytest.mark.usefixtures("agents_dir")
def test_conflict_round_closing_defers_to_the_conflict_instructions(resumed):
    prompt = _prompt(_merge_gate_story(), resumed=resumed)

    assert "handed a rebase conflict" in prompt
    assert "decide whether to push" in prompt
    assert prompt.endswith("When finished, commit your work and exit.")


@pytest.mark.usefixtures("agents_dir")
def test_conflict_round_is_read_from_the_story_when_no_feedback_argument_is_passed():
    story = _merge_gate_story()

    spec = _assemble_spec(PLAN, KEY, story, False, True, story["review_feedback"], "", None)

    assert "decide whether to push" in spec["prompt"]
    assert "git rebase against origin" not in spec["prompt"]


# ---------- ordinary rounds: byte-identical closing ----------


@pytest.mark.parametrize("resumed", [False, True], ids=["fresh", "resumed"])
@pytest.mark.usefixtures("agents_dir")
def test_plain_reviewer_feedback_ends_exactly_as_today(resumed):
    story = _story(review_feedback=REVIEW_TEXT, rework_attempts=1)

    assert _prompt(story, resumed=resumed).endswith(ORDINARY_CLOSING)


@pytest.mark.parametrize("resumed", [False, True], ids=["fresh", "resumed"])
@pytest.mark.usefixtures("agents_dir")
def test_ci_only_brief_ends_exactly_as_today(resumed):
    story = _story(review_feedback=CI_BRIEF, ci_rework=True)

    assert _prompt(story, resumed=resumed).endswith(ORDINARY_CLOSING)


# ---------- merged feedback: a stale brief must not survive ----------


def test_conflict_brief_followed_by_a_ci_brief_is_not_a_conflict_round():
    conflict = conflict_rework_feedback(CONFLICT_ERROR, 1, 2, "master")
    merged = _merge_ci_rework_feedback(conflict, CI_BRIEF)

    assert rcf.conflict_round_is_current({"review_feedback": merged}) is False


def test_conflict_brief_is_dropped_but_reviewer_text_before_it_survives():
    prior = f"{REVIEW_TEXT}\n\n{conflict_rework_feedback(CONFLICT_ERROR, 1, 2, 'master')}"
    merged = _merge_ci_rework_feedback(prior, CI_BRIEF)

    assert "REBASE CONFLICT" not in merged
    assert REVIEW_TEXT in merged
    assert merged.index(REVIEW_TEXT) < merged.index(CI_BRIEF)


def test_second_conflict_round_keeps_only_the_newest_brief():
    story = _story()
    route_resumed_conflict(story, CONFLICT_ERROR, "master")
    route_resumed_conflict(story, OTHER_CONFLICT_ERROR, "master")

    feedback = story["review_feedback"]
    assert feedback.count("REBASE CONFLICT - attempt") == 1
    assert "REBASE CONFLICT - attempt 2/2" in feedback
    assert "src/parser.py" in feedback
    assert "src/app.py" not in feedback


def test_reviewer_text_mentioning_the_brief_mid_line_is_kept_and_is_not_a_round():
    review = "Reviewer: the REBASE CONFLICT - attempt 1/2 wording in the docs is wrong."
    merged = _merge_ci_rework_feedback(f"{review}\nFix the parser.", CI_BRIEF)

    assert review in merged
    assert "Fix the parser." in merged
    assert rcf.conflict_round_is_current({"review_feedback": merged}) is False


# ---------- conflict_round_is_current ----------


@pytest.mark.parametrize(
    "story",
    [
        {},
        {"review_feedback": None},
        {"review_feedback": ""},
        {"review_feedback": 42},
        {"review_feedback": ["REBASE CONFLICT - attempt 1/2"]},
    ],
    ids=["missing", "none", "empty", "non-string", "list"],
)
def test_conflict_round_is_not_current_without_a_string_brief(story):
    assert rcf.conflict_round_is_current(story) is False


@pytest.mark.parametrize("marker", ["yes", 1, [True]], ids=["str", "int", "list"])
def test_conflict_round_is_not_current_for_a_truthy_non_true_handoff(marker):
    assert rcf.conflict_round_is_current({"conflict_handoff": marker}) is False


def test_conflict_round_is_current_for_a_true_handoff_and_for_a_brief():
    assert rcf.conflict_round_is_current({"conflict_handoff": True}) is True
    brief = conflict_rework_feedback(CONFLICT_ERROR, 1, 2, "master")
    assert rcf.conflict_round_is_current({"review_feedback": brief}) is True


# ---------- unpark: the counter can be reset, the handoff marker cannot ----------


def _capture_nothing(monkeypatch):
    monkeypatch.setattr(unpark_mod, "_notify_user", lambda *args, **kwargs: None)


def test_clearing_conflict_reworks_removes_the_key(plan_dir, monkeypatch):  # noqa: F811 - pytest fixture param, not a redefinition
    _write_manifest(plan_dir, PLAN, {KEY: _story(conflict_reworks=2)})
    _capture_nothing(monkeypatch)

    result = unpark_mod.clear_story_fields(PLAN, KEY, ["conflict_reworks"])

    assert result["cleared"] == ["conflict_reworks"]
    assert "conflict_reworks" not in _read_manifest(plan_dir, PLAN)["stories"][KEY]


def test_cleared_story_at_the_cap_is_routed_to_the_agent_again(plan_dir, monkeypatch):  # noqa: F811 - pytest fixture param, not a redefinition
    _write_manifest(plan_dir, PLAN, {KEY: _story(conflict_reworks=2)})
    _capture_nothing(monkeypatch)
    story = _read_manifest(plan_dir, PLAN)["stories"][KEY]
    assert route_resumed_conflict(dict(story), CONFLICT_ERROR, "master") is False

    unpark_mod.clear_story_fields(PLAN, KEY, ["conflict_reworks"])
    story = _read_manifest(plan_dir, PLAN)["stories"][KEY]

    assert route_resumed_conflict(story, CONFLICT_ERROR, "master") is True
    assert story["conflict_reworks"] == 1


def test_conflict_handoff_is_still_refused_by_unpark(plan_dir, monkeypatch):  # noqa: F811 - pytest fixture param, not a redefinition
    _write_manifest(plan_dir, PLAN, {KEY: _story(conflict_handoff=True)})
    _capture_nothing(monkeypatch)

    with pytest.raises(ValueError, match="conflict_handoff"):
        unpark_mod.clear_story_fields(PLAN, KEY, ["conflict_handoff"])
    assert _read_manifest(plan_dir, PLAN)["stories"][KEY]["conflict_handoff"] is True
