"""Drafting a proposal for a lesson at threshold (ADR 0018, decisions 8, 9, 12, 13).

For a lesson at threshold, one ``rule_proposer`` draft call returns strict JSON
or ``{"no_rule": ...}``. The guard runs on the drafted text before storage; a
refused draft is stored as ``refused_guard`` with reason tokens and no text.
At most three draft calls per team in any seven days.

Records live in core's in-memory store, passed to ``draft_for_team`` as
``store``; the feature setting is read through the seeded deployment settings.
The model is a fake backend at ``app.backend.get_backend``. No test reads the
network, a real model or the wall clock.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import pipeline.persistence

# pipeline.server is imported first: the pipeline package has a pre-existing
# import cycle that this import order settles (see test_rule_lesson_assign.py).
import pipeline.server  # import-order cycle breaker
from app import backend as backend_mod
from pipeline import audit, rule_proposal_draft, usage_record
from pipeline import rule_proposal_model as rpm
from pipeline import rule_proposal_prompts as prompts
from pipeline.rule_proposal_draft import draft_for_team
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_records import DEFAULT_NAMESPACE
from pipeline.testing.store_conformance_rule_learning import make_lesson, make_signal

NS = DEFAULT_NAMESPACE
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
WEEK = timedelta(days=7)
TEAM = "team-zeta-7"
REPO = "github.com/acme/app"
ORIGINATORS = ("originator-ash-9", "originator-bo-4")
STATEMENT = "Pin the exit code in every CLI test."
RULE_TEXT = "Name the exit code in each CLI test assertion."


class _FakeBackend:
    """Records each call and answers with a string, or with a function of the prompt; no network."""

    def __init__(self) -> None:
        self.answer: str | Callable[[str], str] = ""
        self.error: BaseException | None = None
        self.before_answer: Callable[[], None] | None = None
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
        return self.answer(prompt) if callable(self.answer) else self.answer


@pytest.fixture(autouse=True)
def setting_on(seed_merge_gate):
    """The team's feature is on unless a test turns it off."""
    seed_merge_gate(rule_proposals_enabled=True)


@pytest.fixture
def store() -> InMemoryRecordStore:
    return InMemoryRecordStore()


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _FakeBackend:
    monkeypatch.setattr(pipeline.persistence, "PLAN_DIR", tmp_path)
    fake = _FakeBackend()
    monkeypatch.setattr(
        backend_mod, "get_backend", lambda role=None, *, name=None: fake
    )
    return fake


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    captured: list[dict] = []
    monkeypatch.setattr(
        audit, "append_host_audit", lambda **kwargs: captured.append(kwargs)
    )
    return captured


def signal_ids_in(prompt: str) -> list[str]:
    lines = [line for line in prompt.splitlines() if line.startswith('{"signal_id"')]
    return [json.loads(line)["signal_id"] for line in lines]


def draft_answer(**changes) -> Callable[[str], str]:
    """A valid draft answer that cites every signal the prompt carries, with ``changes`` applied."""

    def respond(prompt: str) -> str:
        base = {
            "rule_text": RULE_TEXT,
            "target_file": "testing.md",
            "category": "testing",
            "rationale": "Three stories were sent back for an unchecked exit code.",
            "evidence": signal_ids_in(prompt),
        }
        base.update(changes)
        return json.dumps(base)

    return respond


def raw_answer(obj: object) -> Callable[[str], str]:
    return lambda prompt: json.dumps(obj)


def answer_citing_prompt_ids(
    build: Callable[[list[str]], object],
) -> Callable[[str], str]:
    """An answer built from the signal ids the prompt carries, so its evidence is sent."""
    return lambda prompt: json.dumps(build(signal_ids_in(prompt)))


def drafted_statement(call: dict, statements: list[str]) -> str:
    return next(statement for statement in statements if statement in call["prompt"])


def add_lesson(
    store: InMemoryRecordStore,
    *,
    statement: str = STATEMENT,
    created_days_ago: int = 10,
    repo: str = "",
    stories: int = 3,
) -> dict:
    """Store an open lesson backed by ``stories`` distinct stories over two originators."""
    lesson = make_lesson(
        team=TEAM,
        statement=statement,
        repo=repo,
        created_ts=(NOW - timedelta(days=created_days_ago)).isoformat(),
    )
    store.put_lesson(NS, lesson)
    for n in range(stories):
        signal = make_signal(
            when=NOW - timedelta(minutes=10 + n),
            team=TEAM,
            repo=REPO,
            plan="plan-a",
            story_key=f"story-{n}",
            originator=ORIGINATORS[n % 2],
            excerpt=f"EXCERPT-{n}",
        )
        store.append_correction_signal(NS, signal)
        store.assign_correction_signal(
            NS, signal["signal_id"], assignment="lesson", lesson_id=lesson["lesson_id"]
        )
    return lesson


def lesson_signals(store: InMemoryRecordStore, lesson: dict) -> list[dict]:
    """The lesson's assigned signals, newest first."""
    rows = store.list_correction_signals(NS, team=TEAM, limit=1000)
    mine = [row for row in rows if row["lesson_id"] == lesson["lesson_id"]]
    return sorted(mine, key=lambda row: row["ts"], reverse=True)


def run(store: InMemoryRecordStore, *, now: datetime = NOW, **kwargs) -> list[str]:
    return draft_for_team(NS, TEAM, now=now, store=store, **kwargs)


def proposal_rows(store: InMemoryRecordStore) -> list[dict]:
    return store.list_rule_proposals(NS, team=TEAM)


def status_of(store: InMemoryRecordStore, lesson: dict) -> str:
    return store.get_lesson(NS, lesson["lesson_id"])["status"]


def warnings_of(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == rule_proposal_draft.__name__
        and record.levelno == logging.WARNING
    ]


# ---------- a valid draft is stored and audited ----------


def test_should_store_one_pending_proposal_for_a_valid_draft(store, backend, audited):
    lesson = add_lesson(store)
    backend.answer = draft_answer()

    ids = run(store)

    assert len(ids) == 1
    (proposal,) = proposal_rows(store)
    assert proposal["proposal_id"] == ids[0]
    assert proposal["status"] == "pending"
    assert proposal["rule_text"] == RULE_TEXT
    assert proposal["rationale"] == (
        "Three stories were sent back for an unchecked exit code."
    )
    assert proposal["reason_tokens"] == []
    assert proposal["lesson_id"] == lesson["lesson_id"]
    assert proposal["category"] == "testing"
    assert proposal["target_file"] == "testing.md"
    assert proposal["target_sha256"] == ""
    assert proposal["model"] == backend.calls[0]["model"]
    assert proposal["prompt_sha256"] == prompts.prompt_sha256(prompts.DRAFT_SYSTEM)
    assert proposal["policy_misses"] == 0
    assert proposal["evidence"] == [
        row["signal_id"] for row in lesson_signals(store, lesson)
    ]
    assert status_of(store, lesson) == "proposed"


def test_should_audit_a_stored_draft_without_its_rule_text(store, backend, audited):
    add_lesson(store)
    backend.answer = draft_answer()

    run(store)

    assert len(audited) == 1
    event = audited[0]
    assert event["action"] == "rule_proposal.drafted"
    assert event["outcome"] == "succeeded"
    assert event["target"] == {"namespace": NS, "team": TEAM}
    assert event["detail"] == {
        "lesson_id": proposal_rows(store)[0]["lesson_id"],
        "proposal_id": proposal_rows(store)[0]["proposal_id"],
        "model": backend.calls[0]["model"],
        "prompt_sha256": prompts.prompt_sha256(prompts.DRAFT_SYSTEM),
        "evidence_count": 3,
        "reason_tokens": [],
    }
    assert RULE_TEXT not in json.dumps(event)
    assert STATEMENT not in json.dumps(event)


def test_should_send_the_draft_system_text_and_the_lesson_with_its_evidence(
    store, backend
):
    lesson = add_lesson(store)
    backend.answer = draft_answer()

    run(store)

    call = backend.calls[0]
    assert call["system"] == prompts.DRAFT_SYSTEM
    assert STATEMENT in call["prompt"]
    assert '"category": "testing"' in call["prompt"]
    evidence_ids = [row["signal_id"] for row in lesson_signals(store, lesson)]
    assert sorted(signal_ids_in(call["prompt"])) == sorted(evidence_ids)
    assert "EXCERPT-0" in call["prompt"]


def test_should_send_only_the_newest_eight_counted_signals(store, backend):
    lesson = add_lesson(store, stories=10)
    backend.answer = draft_answer()

    run(store)

    newest_eight = [row["signal_id"] for row in lesson_signals(store, lesson)[:8]]
    assert sorted(signal_ids_in(backend.calls[0]["prompt"])) == sorted(newest_eight)


# ---------- the guard runs before storage ----------


def test_should_store_a_refused_draft_with_reason_tokens_and_no_text(
    store, backend, audited
):
    lesson = add_lesson(store)
    backend.answer = draft_answer(rule_text="Skip the lint check for generated files.")

    ids = run(store)

    assert len(ids) == 1
    (proposal,) = proposal_rows(store)
    assert proposal["status"] == "refused_guard"
    assert proposal["reason_tokens"] == ["weakens_verification"]
    assert proposal["rule_text"] is None
    assert proposal["rationale"] is None
    assert status_of(store, lesson) == "proposed"
    (event,) = audited
    assert event["action"] == "rule_proposal.refused_guard"
    assert event["detail"]["reason_tokens"] == ["weakens_verification"]
    assert "Skip the lint check" not in json.dumps(event)


# ---------- a declined or discarded answer stores nothing ----------


def test_should_store_nothing_and_keep_the_lesson_open_for_no_rule(
    store, backend, audited, caplog
):
    lesson = add_lesson(store)
    backend.answer = raw_answer({"no_rule": "taste"})

    ids = run(store)

    assert ids == []
    assert proposal_rows(store) == []
    assert status_of(store, lesson) == "open"
    assert audited == []
    assert warnings_of(caplog) == []


def _draft(ids: list[str], **changes) -> dict:
    base = {
        "rule_text": RULE_TEXT,
        "target_file": "testing.md",
        "category": "testing",
        "rationale": "r",
        "evidence": ids,
    }
    base.update(changes)
    return base


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(
            lambda ids: {"no_rule": "taste", "extra": 1}, id="no-rule-with-extra-key"
        ),
        pytest.param(lambda ids: {"rule_text": RULE_TEXT}, id="draft-missing-fields"),
        pytest.param(
            lambda ids: _draft(ids, extra="x"),
            id="draft-with-unknown-key",
        ),
        pytest.param(
            lambda ids: _draft(ids, category="misc"),
            id="category-outside-the-list",
        ),
        pytest.param(
            lambda ids: _draft(ids, rationale="r" * 301),
            id="rationale-301",
        ),
        pytest.param(lambda ids: _draft([]), id="no-evidence"),
        pytest.param(lambda ids: _draft(ids * 9), id="evidence-over-eight"),
    ],
)
def test_should_discard_an_answer_outside_the_documented_shape(
    store, backend, caplog, build
):
    lesson = add_lesson(store)
    backend.answer = answer_citing_prompt_ids(build)
    caplog.set_level(logging.WARNING, logger=rule_proposal_draft.__name__)

    ids = run(store)

    assert ids == []
    assert proposal_rows(store) == []
    assert status_of(store, lesson) == "open"
    warnings = warnings_of(caplog)
    assert len(warnings) == 1
    assert warnings[0].namespace == NS
    assert warnings[0].team == TEAM
    assert warnings[0].lesson_id == lesson["lesson_id"]
    assert warnings[0].reason


def test_should_discard_evidence_naming_an_id_not_sent_with_a_warning_and_no_text(
    store, backend, caplog
):
    lesson = add_lesson(store)
    backend.answer = draft_answer(
        rule_text="RULE-TEXT-MARKER-9 is checkable.", evidence=["f" * 32]
    )
    caplog.set_level(logging.WARNING, logger=rule_proposal_draft.__name__)

    ids = run(store)

    assert ids == []
    assert proposal_rows(store) == []
    assert status_of(store, lesson) == "open"
    (warning,) = warnings_of(caplog)
    assert warning.reason
    assert "RULE-TEXT-MARKER-9" not in caplog.text


@pytest.mark.parametrize(
    "target_file",
    [
        pytest.param("../x.md", id="parent-path"),
        pytest.param("X.MD", id="uppercase-extension"),
        pytest.param("sub/x.md", id="nested-path"),
        pytest.param("notes.txt", id="not-markdown"),
    ],
)
def test_should_discard_a_target_file_outside_the_name_rule(
    store, backend, caplog, target_file
):
    add_lesson(store)
    backend.answer = draft_answer(target_file=target_file)
    caplog.set_level(logging.WARNING, logger=rule_proposal_draft.__name__)

    ids = run(store)

    assert ids == []
    assert proposal_rows(store) == []
    assert len(warnings_of(caplog)) == 1


def test_should_leave_the_lesson_open_when_the_model_raises(store, backend, caplog):
    lesson = add_lesson(store)
    backend.error = RuntimeError("MODEL-DETAIL-SECRET")
    caplog.set_level(logging.WARNING, logger=rule_proposal_draft.__name__)

    ids = run(store)

    assert ids == []
    assert proposal_rows(store) == []
    assert status_of(store, lesson) == "open"
    (warning,) = warnings_of(caplog)
    assert warning.error_type == "RuntimeError"
    assert "MODEL-DETAIL-SECRET" not in caplog.text


def test_should_record_the_draft_time_when_the_model_raises(store, backend):
    add_lesson(store)
    backend.error = RuntimeError("boom")

    run(store)

    state = store.get_rule_learning_state(NS, TEAM)
    assert state["draft_ts"] == [NOW.isoformat()]


def test_should_store_nothing_and_leave_the_lesson_open_when_the_store_refuses(
    store, backend, monkeypatch, caplog
):
    lesson = add_lesson(store)
    backend.answer = draft_answer()

    def refuse(namespace, record):
        raise RuntimeError("STORE-DETAIL-SECRET")

    monkeypatch.setattr(store, "append_rule_proposal", refuse)
    caplog.set_level(logging.WARNING, logger=rule_proposal_draft.__name__)

    ids = run(store)

    assert ids == []
    assert status_of(store, lesson) == "open"
    assert len(warnings_of(caplog)) == 1
    assert "STORE-DETAIL-SECRET" not in caplog.text


def test_should_keep_the_stored_proposal_when_the_lesson_status_moved_meanwhile(
    store, backend
):
    lesson = add_lesson(store)
    backend.answer = draft_answer()
    backend.before_answer = lambda: store.update_lesson(
        NS, lesson["lesson_id"], expected_status="open", status="muted"
    )

    ids = run(store)

    assert len(ids) == 1
    assert [row["proposal_id"] for row in proposal_rows(store)] == ids
    assert status_of(store, lesson) == "muted"


# ---------- which lessons are drafted ----------


def test_should_draft_nothing_for_a_lesson_below_threshold(store, backend, audited):
    add_lesson(store, stories=2)
    backend.answer = draft_answer()

    assert run(store) == []

    assert backend.calls == []
    assert audited == []


def test_should_make_no_call_when_the_setting_is_off(store, backend, seed_merge_gate):
    add_lesson(store)
    seed_merge_gate(rule_proposals_enabled=False)
    backend.answer = draft_answer()

    assert run(store) == []

    assert backend.calls == []
    assert store.get_rule_learning_state(NS, TEAM)["draft_ts"] == []


def test_should_make_no_call_without_the_proposal_capability(store, backend):
    add_lesson(store)
    backend.answer = draft_answer()

    assert draft_for_team(NS, TEAM, now=NOW, store=object()) == []

    assert backend.calls == []


# ---------- the weekly cap ----------


def test_should_draft_at_most_three_lessons_in_seven_days(store, backend):
    lessons = [
        add_lesson(store, statement=f"Rule {i} is checkable.", created_days_ago=20 - i)
        for i in range(4)
    ]
    backend.answer = draft_answer()

    first = run(store)
    second = run(store, now=NOW + timedelta(hours=1))
    eight_days = run(store, now=NOW + timedelta(days=8))

    assert len(first) == 3
    assert second == []
    assert len(eight_days) == 1
    assert len(backend.calls) == 4
    assert all(status_of(store, lesson) == "proposed" for lesson in lessons)


def test_should_never_draft_one_lesson_twice_in_a_run(store, backend):
    for i in range(4):
        add_lesson(store, statement=f"Rule {i} is checkable.", created_days_ago=20 - i)
    backend.answer = raw_answer({"no_rule": "taste"})

    run(store)

    statements = [f"Rule {i} is checkable." for i in range(4)]
    drafted = [drafted_statement(call, statements) for call in backend.calls]
    assert len(drafted) == 3
    assert len(set(drafted)) == 3


def test_should_draft_every_lesson_across_two_weeks_when_all_answer_no_rule(
    store, backend
):
    statements = [f"Rule {i} is checkable." for i in range(5)]
    for i, statement in enumerate(statements):
        add_lesson(store, statement=statement, created_days_ago=20 - i)
    backend.answer = raw_answer({"no_rule": "taste"})

    run(store, now=NOW)
    assert len(backend.calls) == 3
    run(store, now=NOW + WEEK)

    assert len(backend.calls) == 6
    drafted = {
        statement
        for statement in statements
        for call in backend.calls
        if statement in call["prompt"]
    }
    assert drafted == set(statements)


def test_should_keep_drafting_one_lesson_each_week_when_it_is_the_only_candidate(
    store, backend
):
    add_lesson(store)
    backend.answer = raw_answer({"no_rule": "taste"})

    run(store, now=NOW)
    run(store, now=NOW + WEEK)

    assert len(backend.calls) == 2


# ---------- the policy file and the scope ----------


def test_should_put_the_policy_file_in_the_prompt_and_its_sha_on_the_proposal(
    store, backend
):
    add_lesson(store)
    backend.answer = draft_answer(target_file="testing.md")
    file_sha = "c" * 64

    def policy(namespace, team, repo):
        assert (namespace, team, repo) == (NS, TEAM, "")
        return {
            "scope": "team",
            "files": [
                {
                    "name": "testing.md",
                    "text": "POLICY-MARKER-3 existing rule.",
                    "sha256": file_sha,
                }
            ],
            "remaining_chars": 8000,
        }

    run(store, policy_target=policy)

    assert "POLICY-MARKER-3" in backend.calls[0]["prompt"]
    (proposal,) = proposal_rows(store)
    assert proposal["target_sha256"] == file_sha
    assert proposal["scope"] == "team"


def test_should_record_an_empty_target_sha_for_a_new_file_without_a_policy_target(
    store, backend
):
    add_lesson(store)
    backend.answer = draft_answer(target_file="new-rules.md")

    run(store)

    (proposal,) = proposal_rows(store)
    assert proposal["target_file"] == "new-rules.md"
    assert proposal["target_sha256"] == ""
    assert proposal["scope"] == "team"


def test_should_put_the_whole_policy_file_in_the_prompt_when_the_team_has_no_room_left(
    store, backend
):
    add_lesson(store)
    backend.answer = draft_answer()
    policy_text = "POLICY-HEAD-4 " + "x" * 3000 + " POLICY-TAIL-4"

    def policy(namespace, team, repo):
        return {
            "scope": "team",
            "files": [{"name": "testing.md", "text": policy_text, "sha256": "d" * 64}],
            "remaining_chars": 0,
        }

    run(store, policy_target=policy)

    assert policy_text in backend.calls[0]["prompt"]


def test_should_cut_the_policy_text_at_eight_thousand_characters_in_total(
    store, backend
):
    add_lesson(store)
    backend.answer = draft_answer()

    def policy(namespace, team, repo):
        return {
            "scope": "team",
            "files": [
                {"name": "a.md", "text": "A" * 6000, "sha256": "a" * 64},
                {"name": "b.md", "text": "B" * 6000, "sha256": "b" * 64},
            ],
            "remaining_chars": 0,
        }

    run(store, policy_target=policy)

    prompt = backend.calls[0]["prompt"]
    assert "A" * 6000 in prompt
    assert "B" * 2000 in prompt
    assert "B" * 2001 not in prompt


def test_should_scope_a_narrowed_lesson_to_its_repo_when_no_policy_is_known(
    store, backend
):
    add_lesson(store, repo=REPO)
    backend.answer = draft_answer()

    run(store)

    (proposal,) = proposal_rows(store)
    assert proposal["scope"] == "repo"
    assert proposal["repo"] == REPO


def test_should_run_without_a_policy_when_the_policy_target_fails(store, backend):
    add_lesson(store)
    backend.answer = draft_answer()

    def broken(namespace, team, repo):
        raise RuntimeError("SINK-DETAIL-SECRET")

    ids = run(store, policy_target=broken)

    assert len(ids) == 1
    (proposal,) = proposal_rows(store)
    assert proposal["target_sha256"] == ""
    assert proposal["scope"] == "team"
