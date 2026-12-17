"""The daily assign batch (ADR 0018, decisions 4 and 9).

One model call per team per day maps up to 50 new correction signals onto the
team's lesson catalog. Code validates every answer: a lesson id must be in the
catalog sent, a signal id must be in the batch, anything else is dropped.

Records live in core's in-memory store, which ``run_assign`` reaches through the
server's store accessor; the feature setting is read through the seeded
deployment settings. The model is a fake backend at ``app.backend.get_backend``.
No test reads the clock, the network or a real model.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import pipeline.persistence

# pipeline.server is imported first: the pipeline package has a pre-existing
# import cycle that this import order settles (see test_rule_proposal_model.py).
import pipeline.server  # import-order cycle breaker
from app import backend as backend_mod
from pipeline import audit, rule_lesson_assign, usage_record
from pipeline import rule_proposal_model as rpm
from pipeline import rule_proposal_prompts as prompts
from pipeline.rule_lesson_assign import AssignResult, run_assign
from pipeline.rule_lesson_records import LESSON_CATEGORIES
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_records import DEFAULT_NAMESPACE
from pipeline.testing.store_conformance_rule_learning import make_lesson, make_signal

NS = DEFAULT_NAMESPACE
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
TEAM = "team-zeta-7"
ORIGINATOR = "originator-ash-9"
REPO = "github.com/acme/app"
OTHER_REPO = "github.com/acme/other"
NEW_STATEMENT = "Name each test module after the module it covers."
DAY = timedelta(hours=24)


class _FakeBackend:
    """Records each call and answers with a scripted string; no network."""

    def __init__(self) -> None:
        self.answer = ""
        self.error: BaseException | None = None
        self.before_answer = None
        self.calls: list[dict] = []

    def complete(self, prompt, *, system, model, max_tokens=None, **_kwargs):
        self.calls.append({"prompt": prompt, "system": system, "model": model})
        if self.before_answer is not None:
            self.before_answer()
        if self.error is not None:
            raise self.error
        usage_record.record_usage(
            role=rpm.RULE_PROPOSER_ROLE,
            backend="fake",
            model=model,
            input_tokens=3,
            output_tokens=5,
        )
        return self.answer


@pytest.fixture(autouse=True)
def setting_on(seed_merge_gate):
    """The team's feature is on unless a test turns it off."""
    seed_merge_gate(rule_proposals_enabled=True)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> InMemoryRecordStore:
    memory = InMemoryRecordStore()
    monkeypatch.setattr(rule_lesson_assign, "_server_store", lambda: memory)
    return memory


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _FakeBackend:
    monkeypatch.setattr(pipeline.persistence, "PLAN_DIR", tmp_path)
    fake = _FakeBackend()
    monkeypatch.setattr(
        backend_mod, "get_backend", lambda role=None, *, name=None: fake
    )
    return fake


def answer(*items: dict) -> str:
    return json.dumps({"assignments": list(items)})


def add_signal(store: InMemoryRecordStore, minutes_ago: int = 10, **changes) -> dict:
    record = make_signal(
        when=NOW - timedelta(minutes=minutes_ago),
        team=TEAM,
        originator=ORIGINATOR,
        **changes,
    )
    store.append_correction_signal(NS, record)
    return record


def add_lesson(store: InMemoryRecordStore, **changes) -> dict:
    record = make_lesson(team=TEAM, **changes)
    store.put_lesson(NS, record)
    return record


def assignment_of(
    store: InMemoryRecordStore, signal: dict
) -> tuple[str | None, str | None]:
    rows = store.list_correction_signals(NS, team=TEAM)
    row = next(row for row in rows if row["signal_id"] == signal["signal_id"])
    return row["assignment"], row["lesson_id"]


def run(**kwargs) -> AssignResult:
    return run_assign(NS, TEAM, now=kwargs.pop("now", NOW), **kwargs)


def prompt_signal_ids(prompt: str) -> set[str]:
    lines = [line for line in prompt.splitlines() if line.startswith('{"signal_id"')]
    return {json.loads(line)["signal_id"] for line in lines}


# ---------- the answer is applied per item ----------


def test_should_assign_three_signals_by_their_answers(store, backend):
    existing = add_lesson(store, statement="Pin the exit code in every CLI test.")
    first = add_signal(store, minutes_ago=30)
    second = add_signal(store, minutes_ago=20)
    third = add_signal(store, minutes_ago=10)
    backend.answer = answer(
        {"signal_id": first["signal_id"], "lesson_id": existing["lesson_id"]},
        {
            "signal_id": second["signal_id"],
            "new_lesson": {"statement": NEW_STATEMENT, "category": "testing"},
        },
        {"signal_id": third["signal_id"], "none": True},
    )

    result = run()

    assert result == AssignResult(
        called=True,
        assigned=2,
        new_lessons=1,
        none=1,
        policy_misses=0,
        dropped=0,
        reason=None,
    )
    assert assignment_of(store, first) == ("lesson", existing["lesson_id"])
    assert assignment_of(store, third) == ("none", None)
    new_lesson_id = assignment_of(store, second)[1]
    assert assignment_of(store, second)[0] == "lesson"
    created = store.get_lesson(NS, new_lesson_id)
    assert created["status"] == "open"
    assert created["assign_prompt_sha256"] == prompts.prompt_sha256(
        prompts.ASSIGN_SYSTEM
    )
    assert (
        created["repo"] == REPO
    )  # its one counted signal names one repo, so it narrows


def test_should_leave_signals_the_answer_omits_unassigned(store, backend):
    add_lesson(store)
    answered = add_signal(store, minutes_ago=20)
    omitted = add_signal(store, minutes_ago=10)
    backend.answer = answer({"signal_id": answered["signal_id"], "none": True})

    result = run()

    assert result.none == 1
    assert result.dropped == 0
    assert assignment_of(store, omitted) == (None, None)


def test_should_drop_a_lesson_id_outside_the_catalog(store, backend):
    add_lesson(store)
    signal = add_signal(store)
    backend.answer = answer({"signal_id": signal["signal_id"], "lesson_id": "f" * 32})

    result = run()

    assert result.dropped == 1
    assert result.assigned == 0
    assert assignment_of(store, signal) == (None, None)


def test_should_drop_an_assignment_to_a_never_lesson_and_not_send_it(store, backend):
    never = add_lesson(store, status="never", statement="Never lesson statement text.")
    signal = add_signal(store)
    backend.answer = answer(
        {"signal_id": signal["signal_id"], "lesson_id": never["lesson_id"]}
    )

    result = run()

    assert result.dropped == 1
    assert assignment_of(store, signal) == (None, None)
    assert never["lesson_id"] not in backend.calls[0]["prompt"]


def test_should_assign_a_signal_to_a_muted_lesson(store, backend):
    muted = add_lesson(store, status="muted", muted_until=(NOW + DAY).isoformat())
    signal = add_signal(store)
    backend.answer = answer(
        {"signal_id": signal["signal_id"], "lesson_id": muted["lesson_id"]}
    )

    result = run()

    assert result.assigned == 1
    assert assignment_of(store, signal) == ("lesson", muted["lesson_id"])


def test_should_drop_an_item_naming_a_signal_outside_the_batch(store, backend):
    add_lesson(store)
    signal = add_signal(store)
    backend.answer = answer({"signal_id": "e" * 32, "none": True})

    result = run()

    assert result.dropped == 1
    assert result.none == 0
    assert assignment_of(store, signal) == (None, None)


def test_should_drop_the_second_item_for_a_repeated_signal_id(store, backend):
    existing = add_lesson(store)
    signal = add_signal(store)
    backend.answer = answer(
        {"signal_id": signal["signal_id"], "none": True},
        {"signal_id": signal["signal_id"], "lesson_id": existing["lesson_id"]},
    )

    result = run()

    assert result.none == 1
    assert result.dropped == 1
    assert assignment_of(store, signal) == ("none", None)


def test_should_drop_a_new_statement_longer_than_200_characters(store, backend):
    signal = add_signal(store)
    backend.answer = answer(
        {
            "signal_id": signal["signal_id"],
            "new_lesson": {"statement": "x" * 201, "category": "testing"},
        }
    )

    result = run()

    assert result.dropped == 1
    assert result.new_lessons == 0
    assert store.list_lessons(NS, team=TEAM) == []
    assert assignment_of(store, signal) == (None, None)


def test_should_drop_a_new_lesson_with_an_unknown_category(store, backend):
    signal = add_signal(store)
    backend.answer = answer(
        {
            "signal_id": signal["signal_id"],
            "new_lesson": {"statement": NEW_STATEMENT, "category": "taste"},
        }
    )

    result = run()

    assert result.dropped == 1
    assert store.list_lessons(NS, team=TEAM) == []
    assert assignment_of(store, signal) == (None, None)


def test_should_record_covered_as_a_policy_miss_on_that_lesson(store, backend):
    existing = add_lesson(store)
    signal = add_signal(store)
    backend.answer = answer(
        {"signal_id": signal["signal_id"], "covered": existing["lesson_id"]}
    )

    result = run()

    assert result.policy_misses == 1
    assert result.assigned == 0
    assert assignment_of(store, signal) == ("policy_miss", existing["lesson_id"])


def test_should_create_a_new_lesson_for_covered_with_a_new_lesson_object(
    store, backend
):
    signal = add_signal(store)
    backend.answer = answer(
        {
            "signal_id": signal["signal_id"],
            "covered": {"statement": NEW_STATEMENT, "category": "testing"},
        }
    )

    result = run()

    assert result.policy_misses == 1
    assert result.new_lessons == 1
    lesson_id = assignment_of(store, signal)[1]
    assert store.get_lesson(NS, lesson_id)["statement"] == NEW_STATEMENT


@pytest.mark.parametrize(
    "wrapper",
    [
        ("Here is the result:\n", "\nThanks."),
        ("```json\n", "\n```"),
    ],
    ids=["prose", "fence"],
)
def test_should_accept_json_wrapped_in_prose_or_a_fence(store, backend, wrapper):
    existing = add_lesson(store)
    signal = add_signal(store)
    prefix, suffix = wrapper
    body = answer(
        {"signal_id": signal["signal_id"], "lesson_id": existing["lesson_id"]}
    )
    backend.answer = prefix + body + suffix

    result = run()

    assert result.assigned == 1
    assert assignment_of(store, signal) == ("lesson", existing["lesson_id"])


@pytest.mark.parametrize(
    "bad_answer",
    ["not json at all", '["assignments"]', '{"assignments": "none"}'],
    ids=["prose-only", "array", "assignments-not-a-list"],
)
def test_should_assign_nothing_for_an_answer_that_is_not_the_strict_shape(
    store, backend, bad_answer
):
    add_lesson(store)
    signal = add_signal(store)
    backend.answer = bad_answer

    result = run()

    assert result.reason == "invalid_answer"
    assert result.assigned == 0
    assert assignment_of(store, signal) == (None, None)


def test_should_warn_on_an_invalid_answer_without_its_text(store, backend, caplog):
    add_signal(store)
    backend.answer = "not json SECRET-ANSWER-TEXT"
    caplog.set_level(logging.WARNING, logger=rule_lesson_assign.__name__)

    run()

    warnings = [
        record
        for record in caplog.records
        if record.name == rule_lesson_assign.__name__
        and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert warnings[0].namespace == NS
    assert warnings[0].team == TEAM
    assert warnings[0].reason == "invalid_answer"
    assert "SECRET-ANSWER-TEXT" not in caplog.text


# ---------- the daily cap, the batch and the prompt ----------


def test_should_not_call_the_backend_again_within_24_hours(store, backend):
    add_signal(store, minutes_ago=30)
    backend.answer = answer()
    run()
    add_signal(store, minutes_ago=5)

    result = run(now=NOW + timedelta(hours=1))

    assert result == AssignResult(called=False, reason="cap")
    assert len(backend.calls) == 1


def test_should_call_the_backend_again_after_24_hours(store, backend):
    add_signal(store, minutes_ago=30)
    backend.answer = answer()
    run()
    add_signal(store, minutes_ago=5)

    result = run(now=NOW + DAY + timedelta(minutes=1))

    assert result.called is True
    assert len(backend.calls) == 2


def test_should_return_no_signals_and_not_call_when_nothing_is_unassigned(
    store, backend
):
    add_lesson(store)

    result = run()

    assert result == AssignResult(called=False, reason="no_signals")
    assert backend.calls == []
    assert store.get_rule_learning_state(NS, TEAM)["last_assign_ts"] is None


def test_should_return_disabled_and_not_call_when_the_setting_is_off(
    store, backend, seed_merge_gate
):
    seed_merge_gate(rule_proposals_enabled=False)
    add_signal(store)
    backend.answer = answer()

    result = run()

    assert result == AssignResult(called=False, reason="disabled")
    assert backend.calls == []
    assert store.get_rule_learning_state(NS, TEAM)["last_assign_ts"] is None


def test_should_send_the_fifty_oldest_unassigned_signals(store, backend):
    signals = [add_signal(store, minutes_ago=minutes) for minutes in range(60, 0, -1)]
    backend.answer = answer()

    run()

    sent = prompt_signal_ids(backend.calls[0]["prompt"])
    assert sent == {signal["signal_id"] for signal in signals[:50]}


def test_should_send_only_the_fields_the_model_needs(store, backend):
    lesson = add_lesson(store)
    add_signal(store, excerpt="EXCERPT-MARKER-7", files=["pipeline/a.py"])
    backend.answer = answer()

    run()

    prompt = backend.calls[0]["prompt"]
    lesson_line = next(
        line for line in prompt.splitlines() if lesson["lesson_id"] in line
    )
    signal_line = next(
        line for line in prompt.splitlines() if line.startswith('{"signal_id"')
    )
    assert set(json.loads(lesson_line)) == {"lesson_id", "statement", "category"}
    assert set(json.loads(signal_line)) == {"signal_id", "source", "files", "excerpt"}
    assert "EXCERPT-MARKER-7" in prompt


def test_should_frame_policy_and_data_as_reference_and_list_the_categories(
    store, backend
):
    add_signal(store)
    backend.answer = answer()

    run(policy_text="POLICY-MARKER-3")

    call = backend.calls[0]
    assert call["system"] == prompts.ASSIGN_SYSTEM
    assert call["prompt"].startswith(prompts.DATA_PREAMBLE)
    assert "POLICY-MARKER-3" in call["prompt"]
    assert json.dumps(list(LESSON_CATEGORIES)) in call["prompt"]


def test_should_truncate_the_policy_text_to_8000_characters(store, backend):
    add_signal(store)
    backend.answer = answer()

    run(policy_text="p" * 8000 + "TAIL-MARKER-9")

    assert "TAIL-MARKER-9" not in backend.calls[0]["prompt"]


def test_should_keep_the_originator_and_team_out_of_the_prompt(store, backend):
    add_signal(store)
    backend.answer = answer()

    run()

    prompt = backend.calls[0]["prompt"]
    assert ORIGINATOR not in prompt
    assert TEAM not in prompt


def test_should_cap_new_lessons_at_twenty_per_call(store, backend):
    signals = [add_signal(store, minutes_ago=minutes) for minutes in range(21, 0, -1)]
    backend.answer = answer(
        *[
            {
                "signal_id": signal["signal_id"],
                "new_lesson": {"statement": NEW_STATEMENT, "category": "testing"},
            }
            for signal in signals
        ]
    )

    result = run()

    assert result.new_lessons == 20
    assert result.assigned == 20
    assert result.dropped == 1
    assert len(store.list_lessons(NS, team=TEAM)) == 20


# ---------- model failure and the write race ----------


def test_should_record_model_error_and_assign_nothing(store, backend):
    add_lesson(store)
    signal = add_signal(store)
    backend.error = RuntimeError("upstream refused")

    result = run()

    assert result == AssignResult(called=True, reason="model_error")
    assert assignment_of(store, signal) == (None, None)
    assert store.get_rule_learning_state(NS, TEAM)["last_assign_ts"] == NOW.isoformat()


def test_should_not_retry_after_a_model_error_that_day(store, backend):
    add_signal(store)
    backend.error = RuntimeError("upstream refused")
    run()
    backend.error = None
    backend.answer = answer()

    result = run(now=NOW + timedelta(hours=2))

    assert result == AssignResult(called=False, reason="cap")
    assert len(backend.calls) == 1


def test_should_log_a_model_error_by_exception_type_only(store, backend, caplog):
    add_signal(store)
    backend.error = RuntimeError("MODEL-ERROR-DETAIL")
    caplog.set_level(logging.WARNING, logger=rule_lesson_assign.__name__)

    run()

    warnings = [
        record
        for record in caplog.records
        if record.name == rule_lesson_assign.__name__
        and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert warnings[0].reason == "model_error"
    assert warnings[0].error_type == "RuntimeError"
    assert "MODEL-ERROR-DETAIL" not in caplog.text


def test_should_send_the_newest_lessons_that_fit_when_the_catalog_is_large(
    store, backend
):
    lessons = [
        add_lesson(
            store,
            statement="a" * 200,
            last_signal_ts=(NOW - timedelta(minutes=300 - i)).isoformat(),
        )
        for i in range(300)
    ]
    add_signal(store)

    run()

    assert len(backend.calls) == 1
    prompt = backend.calls[0]["prompt"]
    assert len(prompts.ASSIGN_SYSTEM) + len(prompt) <= rpm.INPUT_CHAR_LIMIT
    assert lessons[-1]["lesson_id"] in prompt
    assert lessons[0]["lesson_id"] not in prompt


def test_should_send_fewer_than_fifty_large_signals_oldest_first_within_the_limit(
    store, backend
):
    signals = [
        add_signal(
            store,
            minutes_ago=60 - i,
            excerpt="x" * 600,
            files=["f" * 200] * 20,
        )
        for i in range(50)
    ]
    backend.answer = answer(
        *[{"signal_id": row["signal_id"], "none": True} for row in signals]
    )

    result = run()

    prompt = backend.calls[0]["prompt"]
    sent = prompt_signal_ids(prompt)
    assert 0 < len(sent) < 50
    assert sent == {row["signal_id"] for row in signals[: len(sent)]}
    assert len(prompts.ASSIGN_SYSTEM) + len(prompt) <= rpm.INPUT_CHAR_LIMIT
    assert result.none == len(sent)
    assert assignment_of(store, signals[0]) == ("none", None)
    assert assignment_of(store, signals[-1]) == (None, None)


def test_should_drop_a_lesson_that_was_not_sent_in_the_prompt(store, backend):
    lessons = [
        add_lesson(
            store,
            statement="a" * 200,
            last_signal_ts=(NOW - timedelta(minutes=300 - i)).isoformat(),
        )
        for i in range(300)
    ]
    signal = add_signal(store)
    backend.answer = answer(
        {"signal_id": signal["signal_id"], "lesson_id": lessons[0]["lesson_id"]}
    )

    result = run()

    assert lessons[0]["lesson_id"] not in backend.calls[0]["prompt"]
    assert result.dropped == 1
    assert result.assigned == 0
    assert assignment_of(store, signal) == (None, None)


def test_should_drop_a_signal_that_was_not_sent_in_the_prompt(store, backend):
    signals = [
        add_signal(
            store,
            minutes_ago=60 - i,
            excerpt="x" * 600,
            files=["f" * 200] * 20,
        )
        for i in range(50)
    ]
    backend.answer = answer({"signal_id": signals[-1]["signal_id"], "none": True})

    result = run()

    assert signals[-1]["signal_id"] not in prompt_signal_ids(backend.calls[0]["prompt"])
    assert result.dropped == 1
    assert result.none == 0
    assert assignment_of(store, signals[-1]) == (None, None)


def test_should_record_model_error_when_the_model_refuses_the_input_size(
    store, backend, monkeypatch
):
    add_signal(store)

    def refuse(**_kwargs):
        raise rpm.RuleProposerInputTooLarge("input too large")

    monkeypatch.setattr(rpm, "call_rule_proposer", refuse)

    result = run()

    assert result == AssignResult(called=True, reason="model_error")
    assert backend.calls == []


def test_should_leave_the_signal_unassigned_when_saving_the_new_lesson_fails(
    store, backend, monkeypatch
):
    signal = add_signal(store)

    def store_down(*_args, **_kwargs):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(store, "put_lesson", store_down)
    backend.answer = answer(
        {
            "signal_id": signal["signal_id"],
            "new_lesson": {"statement": NEW_STATEMENT, "category": "testing"},
        }
    )

    result = run()

    assert result.dropped == 1
    assert result.new_lessons == 0
    assert assignment_of(store, signal) == (None, None)


def test_should_drop_a_signal_pruned_after_the_batch_was_read(
    store, backend, monkeypatch
):
    pruned = add_signal(store, minutes_ago=30)
    kept = add_signal(store, minutes_ago=20)
    newest = add_signal(store, minutes_ago=10)
    captured: list[dict] = []
    monkeypatch.setattr(
        audit, "append_host_audit", lambda **kwargs: captured.append(kwargs)
    )
    backend.before_answer = lambda: store.prune_correction_signals(
        NS, older_than=NOW - timedelta(minutes=25)
    )
    backend.answer = answer(
        {"signal_id": pruned["signal_id"], "none": True},
        {"signal_id": kept["signal_id"], "none": True},
        {"signal_id": newest["signal_id"], "none": True},
    )

    result = run()

    assert result.none == 2
    assert result.dropped == 1
    assert assignment_of(store, kept) == ("none", None)
    assert assignment_of(store, newest) == ("none", None)
    assert len(captured) == 1
    assert captured[0]["outcome"] == "succeeded"
    assert captured[0]["detail"]["dropped"] == 1
    assert captured[0]["detail"]["signals"] == 3


def test_should_not_overwrite_a_signal_assigned_after_the_batch_was_read(
    store, backend
):
    existing = add_lesson(store)
    signal = add_signal(store)
    backend.before_answer = lambda: store.assign_correction_signal(
        NS, signal["signal_id"], assignment="none"
    )
    backend.answer = answer(
        {"signal_id": signal["signal_id"], "lesson_id": existing["lesson_id"]}
    )

    result = run()

    assert result.dropped == 1
    assert result.assigned == 0
    assert assignment_of(store, signal) == ("none", None)


# ---------- lesson timestamps and repo narrowing ----------


def test_should_move_the_lesson_last_signal_ts_forward_to_a_newer_signal(
    store, backend
):
    lesson = add_lesson(store, last_signal_ts=(NOW - timedelta(days=5)).isoformat())
    signal = add_signal(store, minutes_ago=10)
    backend.answer = answer(
        {"signal_id": signal["signal_id"], "lesson_id": lesson["lesson_id"]}
    )

    run()

    assert store.get_lesson(NS, lesson["lesson_id"])["last_signal_ts"] == signal["ts"]


def test_should_not_move_the_lesson_last_signal_ts_back_to_an_older_signal(
    store, backend
):
    recent = (NOW - timedelta(minutes=1)).isoformat()
    lesson = add_lesson(store, last_signal_ts=recent)
    signal = add_signal(store, minutes_ago=10)
    backend.answer = answer(
        {"signal_id": signal["signal_id"], "lesson_id": lesson["lesson_id"]}
    )

    run()

    assert store.get_lesson(NS, lesson["lesson_id"])["last_signal_ts"] == recent


def test_should_narrow_a_lesson_to_the_one_repo_its_signals_name(store, backend):
    lesson = add_lesson(store)
    signal = add_signal(store, repo=REPO)
    backend.answer = answer(
        {"signal_id": signal["signal_id"], "lesson_id": lesson["lesson_id"]}
    )

    run()

    assert store.get_lesson(NS, lesson["lesson_id"])["repo"] == REPO


def test_should_keep_a_lesson_team_wide_when_its_signals_span_two_repos(store, backend):
    lesson = add_lesson(store)
    first = add_signal(store, minutes_ago=20, repo=REPO)
    second = add_signal(store, minutes_ago=10, repo=OTHER_REPO)
    backend.answer = answer(
        {"signal_id": first["signal_id"], "lesson_id": lesson["lesson_id"]},
        {"signal_id": second["signal_id"], "lesson_id": lesson["lesson_id"]},
    )

    run()

    assert store.get_lesson(NS, lesson["lesson_id"])["repo"] == ""


# ---------- audit ----------


def test_should_audit_counts_and_prompt_sha_but_no_text(store, backend, monkeypatch):
    existing = add_lesson(store)
    first = add_signal(store, minutes_ago=20, excerpt="EXCERPT-MARKER-7")
    second = add_signal(store, minutes_ago=10)
    captured: list[dict] = []
    monkeypatch.setattr(
        audit, "append_host_audit", lambda **kwargs: captured.append(kwargs)
    )
    backend.answer = answer(
        {"signal_id": first["signal_id"], "lesson_id": existing["lesson_id"]},
        {
            "signal_id": second["signal_id"],
            "new_lesson": {
                "statement": "STATEMENT-MARKER-8 is one rule.",
                "category": "testing",
            },
        },
    )

    run()

    assert len(captured) == 1
    event = captured[0]
    assert event["action"] == "rule_lesson.assigned"
    assert event["outcome"] == "succeeded"
    assert event["target"] == {"namespace": NS, "team": TEAM}
    assert event["detail"] == {
        "prompt_sha256": prompts.prompt_sha256(prompts.ASSIGN_SYSTEM),
        "model": backend.calls[0]["model"],
        "signals": 2,
        "assigned": 2,
        "new_lessons": 1,
        "policy_misses": 0,
        "dropped": 0,
        "reason": None,
    }
    audited = json.dumps(event)
    assert "EXCERPT-MARKER-7" not in audited
    assert "STATEMENT-MARKER-8" not in audited


def test_should_audit_a_model_error_as_failed(store, backend, monkeypatch):
    add_signal(store)
    backend.error = RuntimeError("upstream refused")
    captured: list[dict] = []
    monkeypatch.setattr(
        audit, "append_host_audit", lambda **kwargs: captured.append(kwargs)
    )

    run()

    assert len(captured) == 1
    assert captured[0]["outcome"] == "failed"
    assert captured[0]["detail"]["reason"] == "model_error"
    assert captured[0]["detail"]["signals"] == 1


def test_should_audit_nothing_when_no_call_is_made(store, backend, monkeypatch):
    captured: list[dict] = []
    monkeypatch.setattr(
        audit, "append_host_audit", lambda **kwargs: captured.append(kwargs)
    )

    run()

    assert captured == []
