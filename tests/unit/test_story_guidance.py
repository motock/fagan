"""Tests for ``pipeline.story_guidance.apply_story_guidance`` (ftc-05).

A counting PR comment sends its story back with the comment as quoted
guidance. The verb is in-process and scheduler-only: it is not an MCP tool,
and every refusal writes nothing to the manifest and one ``refused`` audit
record whose only detail is a reason token. Guidance is runtime state outside
the approval digest, so applying it never resets the plan's approval.
"""

import json

import pytest

from app.identity import LOCAL_OPERATOR, Principal
from pipeline import actor, plan_approval, server, story_guidance
from pipeline.plan_approval import canonical_digest
from pipeline.rebase_conflict_feedback import _merge_ci_rework_feedback
from pipeline.store import FileStore
from pipeline.story_guidance import SOURCES, apply_story_guidance, fence

PLAN = "p"
STORY = "S1"
PR_ID = "github.com:owner/repo:1001"
TEXT = "please rename foo to bar"
LABEL = "alice"
HUMAN = Principal(subject="bob", roles=frozenset({"approver"}), auth_method="oidc")
FEEDBACK_HEADER = "PR comment guidance (quoted data from the forge, written by "
PRIOR_FEEDBACK = "Fix the lint in a.py."


def _manifest(status="pr_open"):
    return {
        "repo_root": "/tmp/repo",
        "role_config": {},
        "context": "ctx",
        "stories": {
            STORY: {
                "summary": "do the thing",
                "agent_instructions": "instructions",
                "dependencies": [],
                "persona": "engineer",
                "model": None,
                "acceptance": ["it works"],
                "risk": "low",
                "backend": "claude",
                "tdd_split": True,
                "files": ["a.py"],
                "blocked_by": [],
                "status": status,
            }
        },
    }


@pytest.fixture
def plan(plan_dir):
    """An approved plan with one pr_open story in the shared plan_dir fixture."""
    manifest = _manifest()
    manifest["approval"] = {
        "status": "approved",
        "digest": canonical_digest(manifest),
        "digest_version": plan_approval.APPROVAL_DIGEST_VERSION,
    }
    _write(plan_dir, manifest)
    return plan_dir


def _manifest_path(plan_dir):
    return plan_dir / f"{PLAN}.manifest.json"


def _read(plan_dir):
    return json.loads(_manifest_path(plan_dir).read_text())


def _write(plan_dir, manifest):
    _manifest_path(plan_dir).write_text(json.dumps(manifest))


def _manifest_bytes(plan_dir):
    return _manifest_path(plan_dir).read_bytes()


def _story(plan_dir):
    return _read(plan_dir)["stories"][STORY]


def _set_story(plan_dir, **fields):
    manifest = _read(plan_dir)
    manifest["stories"][STORY].update(fields)
    _write(plan_dir, manifest)


def _audit_records(plan_dir):
    path = plan_dir / f"{PLAN}.audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def _apply(**overrides):
    kwargs = {
        "guidance_id": PR_ID,
        "text": TEXT,
        "source": "pr_comment",
        "author_label": LABEL,
        "hold": False,
        "store": FileStore(),
    }
    story_key = overrides.pop("story_key", STORY)
    kwargs.update(overrides)
    return apply_story_guidance(PLAN, story_key, **kwargs)


def _assert_refused(plan_dir, before_bytes, reason, prior_audit=0):
    """A refusal writes no manifest, and exactly one refused audit record."""
    assert _manifest_path(plan_dir).read_bytes() == before_bytes
    records = _audit_records(plan_dir)
    assert len(records) == prior_audit + 1
    assert records[-1]["action"] == "story.guidance_refused"
    assert records[-1]["outcome"] == "refused"
    assert records[-1]["detail"] == {"reason": reason}


# -- positive path: sending a reviewed story back ---------------------------


def test_should_send_pr_open_story_back_with_quoted_guidance(plan):
    result = _apply()

    assert result == {"ok": True, "outcome": "applied"}
    story = _story(plan)
    assert story["status"] == "changes_requested"
    assert story["comment_reopens"] == 1
    assert story["review_feedback"] == fence(TEXT, LABEL)
    assert story["review_feedback"].startswith(FEEDBACK_HEADER + LABEL + "; ")


def test_should_leave_plan_approval_and_digest_unchanged(plan):
    before = _read(plan)
    _apply()

    after = _read(plan)
    assert after["approval"] == before["approval"]
    assert canonical_digest(after) == canonical_digest(before)


def test_should_keep_prior_review_feedback_in_front(plan):
    _set_story(plan, review_feedback=PRIOR_FEEDBACK)

    _apply()

    feedback = _story(plan)["review_feedback"]
    assert PRIOR_FEEDBACK in feedback
    assert feedback.index(PRIOR_FEEDBACK) < feedback.index(FEEDBACK_HEADER)
    assert feedback.endswith(fence(TEXT, LABEL))


@pytest.mark.parametrize("status", ["pr_open", "tests_passed", "parked"])
def test_should_treat_review_statuses_alike(plan, status):
    _set_story(plan, status=status)

    result = _apply()

    assert result == {"ok": True, "outcome": "applied"}
    assert _story(plan)["status"] == "changes_requested"


@pytest.mark.parametrize(
    "status", ["in_progress", "running", "interrupted", "changes_requested", "todo"]
)
def test_should_queue_guidance_without_changing_status(plan, status):
    _set_story(plan, status=status)

    result = _apply()

    assert result == {"ok": True, "outcome": "queued"}
    story = _story(plan)
    assert story["status"] == status
    assert "review_feedback" not in story
    assert story["queued_guidance"][0]["text"] == TEXT
    assert story["queued_guidance"][0]["author_label"] == LABEL
    [record] = _audit_records(plan)
    assert record["action"] == "story.guidance_applied"
    assert record["detail"]["queued"] is True


def test_should_queue_guidance_for_an_unlisted_status(plan):
    # Decision: a status outside the listed sets is queued, never refused.
    _set_story(plan, status="blocked")

    assert _apply() == {"ok": True, "outcome": "queued"}
    assert _story(plan)["status"] == "blocked"


def test_should_cancel_a_pending_merge_reverify_on_apply(plan, monkeypatch):
    from pipeline import merge_reverify

    cancelled = []
    monkeypatch.setattr(merge_reverify, "cancel_merge_reverify", cancelled.append)
    _set_story(plan, merge_reverify={"job": "j1"})

    _apply()

    assert cancelled == [{"job": "j1"}]
    assert "merge_reverify" not in _story(plan)


def test_should_record_the_applied_audit_without_text_or_label(plan):
    _apply()

    [record] = _audit_records(plan)
    assert record["action"] == "story.guidance_applied"
    assert record["outcome"] == "allowed"
    assert record["detail"]["guidance_id"] == PR_ID
    assert record["detail"]["source"] == "pr_comment"
    assert record["detail"]["outcome"] == "applied"


# -- negative path: story and plan state ------------------------------------


@pytest.mark.parametrize("status", ["done", "failed"])
def test_should_refuse_a_closed_story(plan, status):
    _set_story(plan, status=status)
    before = _manifest_bytes(plan)

    result = _apply()

    assert result == {"ok": False, "reason": "story_closed"}
    _assert_refused(plan, before, "story_closed")


def test_should_refuse_an_unknown_story(plan):
    before = _manifest_bytes(plan)

    result = _apply(story_key="nope")

    assert result == {"ok": False, "reason": "no_such_story"}
    _assert_refused(plan, before, "no_such_story")


def test_should_refuse_an_unknown_plan(plan):
    result = apply_story_guidance(
        "missing",
        STORY,
        guidance_id=PR_ID,
        text=TEXT,
        source="pr_comment",
        author_label=LABEL,
        hold=False,
        store=FileStore(),
    )

    assert result == {"ok": False, "reason": "no_such_plan"}
    assert _audit_records(plan) == []
    records = (plan / "missing.audit.jsonl").read_text().splitlines()
    assert json.loads(records[0])["detail"] == {"reason": "no_such_plan"}


def test_should_refuse_the_same_guidance_id_twice(plan):
    _apply()
    after_first = _manifest_bytes(plan)

    result = _apply()

    assert result == {"ok": False, "reason": "duplicate"}
    assert _manifest_bytes(plan) == after_first
    assert _audit_records(plan)[-1]["detail"] == {"reason": "duplicate"}


def test_should_keep_only_the_newest_200_guidance_ids(plan):
    old_ids = [f"github.com:owner/repo:{n}" for n in range(200)]
    _set_story(plan, status="in_progress", guidance_ids=old_ids)

    _apply()

    ids = _story(plan)["guidance_ids"]
    assert len(ids) == 200
    assert ids[-1] == PR_ID
    assert old_ids[0] not in ids


# -- caps -------------------------------------------------------------------


def test_should_cap_the_sixth_apply_and_park_the_story(plan):
    for n in range(5):
        _set_story(plan, status="pr_open")
        assert _apply(guidance_id=f"github.com:owner/repo:{n}")["outcome"] == "applied"
    _set_story(plan, status="pr_open")
    feedback_before = _story(plan)["review_feedback"]

    result = _apply(guidance_id="github.com:owner/repo:5")

    assert result == {"ok": True, "outcome": "capped"}
    story = _story(plan)
    assert story["status"] == "parked"
    assert story["parked_reason"] == "comment_cap"
    assert story["comment_reopens"] == 5
    assert story["review_feedback"] == feedback_before


def test_should_refuse_the_11th_queued_guidance(plan):
    _set_story(plan, status="todo")
    for n in range(10):
        assert _apply(guidance_id=f"github.com:owner/repo:{n}")["outcome"] == "queued"
    before = _manifest_bytes(plan)

    result = _apply(guidance_id="github.com:owner/repo:10")

    assert result == {"ok": False, "reason": "queue_full"}
    _assert_refused(plan, before, "queue_full", prior_audit=10)


# -- hold -------------------------------------------------------------------


def test_should_hold_guidance_on_a_pr_open_story_and_park_it(plan):
    result = _apply(hold=True)

    assert result == {"ok": True, "outcome": "held"}
    story = _story(plan)
    assert story["status"] == "parked"
    assert story["parked_reason"] == "PR comment guidance awaiting approval"
    [held] = story["held_guidance"]
    assert held["guidance_id"] == PR_ID
    assert held["text"] == TEXT
    assert held["author_label"] == LABEL
    assert held["source"] == "pr_comment"
    assert "held_at" in held
    assert "review_feedback" not in story
    [record] = _audit_records(plan)
    assert record["action"] == "story.guidance_held"


def test_should_hold_guidance_on_a_running_story_without_changing_status(plan):
    _set_story(plan, status="running")

    assert _apply(hold=True) == {"ok": True, "outcome": "held"}

    story = _story(plan)
    assert story["status"] == "running"
    assert len(story["held_guidance"]) == 1


def test_should_refuse_the_11th_held_guidance(plan):
    _set_story(plan, status="running")
    for n in range(10):
        _apply(guidance_id=f"github.com:owner/repo:{n}", hold=True)
    before = _manifest_bytes(plan)

    result = _apply(guidance_id="github.com:owner/repo:10", hold=True)

    assert result == {"ok": False, "reason": "held_full"}
    _assert_refused(plan, before, "held_full", prior_audit=10)


# -- scheduler-only and argument checks -------------------------------------


@pytest.mark.parametrize("principal", [HUMAN, LOCAL_OPERATOR])
def test_should_refuse_a_transport_bound_or_human_caller(plan, principal):
    before = _manifest_bytes(plan)

    with actor.bind_principal(principal):
        result = _apply()

    assert result == {"ok": False, "reason": "not_scheduler"}
    _assert_refused(plan, before, "not_scheduler")


@pytest.mark.parametrize(
    "overrides",
    [
        {"source": "jira"},
        {"guidance_id": "github.com:owner/repo 1"},
        {"guidance_id": "a" * 201},
        {"text": ""},
        {"text": "\x01\x02\x03"},
        {"hold": "yes"},
        {"author_label": ""},
    ],
    ids=[
        "source",
        "guidance_id_space",
        "guidance_id_too_long",
        "empty_text",
        "control_only_text",
        "hold_not_bool",
        "empty_label",
    ],
)
def test_should_refuse_bad_arguments_without_writing(plan, overrides):
    before = _manifest_bytes(plan)

    result = _apply(**overrides)

    assert result == {"ok": False, "reason": "bad_argument"}
    _assert_refused(plan, before, "bad_argument")


def test_should_accept_a_guidance_id_of_exactly_200_characters(plan):
    assert _apply(guidance_id="a" * 200)["ok"] is True


def test_should_accept_only_the_pr_comment_source():
    assert SOURCES == ("pr_comment",)


def test_should_strip_control_characters_from_the_stored_text(plan):
    _apply(text="please\x07 fix\tit")

    feedback = _story(plan)["review_feedback"]
    assert "please fix\tit" in feedback
    assert "\x07" not in feedback


# -- fence and label rendering ----------------------------------------------


def test_should_fence_text_with_a_longer_backtick_run_than_it_contains():
    rendered = fence("a `````b", LABEL)

    fence_line = rendered.splitlines()[1]
    assert len(fence_line) >= 6
    assert set(fence_line) == {"`"}
    assert "`" * len(fence_line) not in "a `````b"


def test_should_use_a_three_backtick_fence_for_plain_text():
    rendered = fence("no ticks here", LABEL)

    assert rendered.splitlines()[1] == "```"


def test_should_render_a_label_with_unsafe_characters_as_dashes(plan):
    _apply(author_label="evil name\n")

    feedback = _story(plan)["review_feedback"]
    header = feedback.splitlines()[0]
    assert "written by evil-name-;" in header
    assert fence(TEXT, "evil name\n") == fence(TEXT, "evil-name-")


def test_should_cap_the_label_at_64_characters():
    rendered = fence(TEXT, "x" * 100)

    assert "written by " + "x" * 64 + ";" in rendered
    assert "x" * 65 not in rendered


# -- audit contains no forge text ------------------------------------------


def test_should_keep_text_and_label_out_of_every_audit_record(plan):
    secret_text = "SECRET-GUIDANCE-TEXT"
    secret_label = "secret-author-label"
    _apply(text=secret_text, author_label=secret_label)
    _apply(
        guidance_id="github.com:owner/repo:2",
        text=secret_text,
        hold=True,
        author_label=secret_label,
    )
    _apply(
        guidance_id="github.com:owner/repo:3",
        source="jira",
        text=secret_text,
        author_label=secret_label,
    )

    raw = (plan / f"{PLAN}.audit.jsonl").read_text()
    assert len(_audit_records(plan)) == 3
    assert secret_text not in raw
    assert secret_label not in raw


# -- not an MCP tool ---------------------------------------------------------


def test_should_not_register_apply_story_guidance_as_an_mcp_tool():
    tools = server.mcp._tool_manager._tools

    assert "apply_story_guidance" not in tools


def test_should_export_the_public_names():
    assert "apply_story_guidance" in story_guidance.__all__
    assert "fence" in story_guidance.__all__
    assert "SOURCES" in story_guidance.__all__


# -- pipeline markers inside quoted text (review fix 1) ----------------------

CI_MARKER = "The merge-gate CI check failed on your submitted branch"
PRIOR_MARKER = "Earlier review feedback on this branch (still relevant - address it too):"
CONFLICT_MARKER = "REBASE CONFLICT - attempt 1/2"
PIPELINE_MARKERS = (CI_MARKER, PRIOR_MARKER, CONFLICT_MARKER)
NEXT_CI_ROUND = f"{CI_MARKER}.\nerror: lint failed in b.py"


@pytest.mark.parametrize("marker", PIPELINE_MARKERS)
def test_should_remove_each_pipeline_marker_from_the_quoted_text(marker):
    rendered = fence(f"keep this\n{marker}\nand this", LABEL)

    assert marker not in rendered
    assert "[pipeline marker removed]" in rendered
    assert "keep this" in rendered
    assert "and this" in rendered


@pytest.mark.parametrize("marker", PIPELINE_MARKERS)
def test_should_keep_the_whole_fenced_block_through_a_later_ci_round(plan, marker):
    _apply(text=f"first line\n{marker}\nlast line")
    block = _story(plan)["review_feedback"]

    merged = _merge_ci_rework_feedback(block, NEXT_CI_ROUND)

    assert block in merged
    assert merged.endswith(NEXT_CI_ROUND)


def test_should_leave_a_comment_without_pipeline_markers_unchanged():
    assert fence(TEXT, LABEL).endswith(f"\n```\n{TEXT}\n```")


# -- a stale park reason (review fix 2) --------------------------------------


def test_should_drop_the_park_reason_when_guidance_sends_a_story_back(plan):
    _set_story(
        plan, status="parked", parked_reason="high risk held for human review"
    )

    assert _apply() == {"ok": True, "outcome": "applied"}

    story = _story(plan)
    assert story["status"] == "changes_requested"
    assert "parked_reason" not in story


# -- a hold must not erase another park (review fix 3) ----------------------

HOLD_REASON = "PR comment guidance awaiting approval"
OTHER_PARK = "high risk held for human review"


def test_should_keep_another_park_reason_when_guidance_is_held(plan):
    _set_story(plan, status="parked", parked_reason=OTHER_PARK)

    assert _apply(hold=True) == {"ok": True, "outcome": "held"}

    story = _story(plan)
    assert story["status"] == "parked"
    assert story["parked_reason"] == OTHER_PARK
    assert len(story["held_guidance"]) == 1


def test_should_keep_the_held_guidance_park_when_more_guidance_is_held(plan):
    _set_story(plan, status="parked", parked_reason=HOLD_REASON)
    _apply(hold=True)

    result = _apply(guidance_id="github.com:owner/repo:2", hold=True)

    assert result == {"ok": True, "outcome": "held"}
    story = _story(plan)
    assert story["status"] == "parked"
    assert story["parked_reason"] == HOLD_REASON
    assert len(story["held_guidance"]) == 2
