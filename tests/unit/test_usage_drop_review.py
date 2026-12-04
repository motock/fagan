"""The review loop's model calls and its result read hand usage to the usage drop.

A review that runs with no bound usage scope cannot record in-process, so its
model call writes a usage line beside ``review.log`` in the review's working
directory, and the control plane ingests that line where the review's result is
read. A review with a bound scope records directly and writes no drop, so each
call is counted once.
"""

import json
from types import SimpleNamespace

import pytest

from app import ollama_review_loop, role_registry
from pipeline import advance_review, checkpoint_drop, usage_drop, usage_record
from pipeline.actor import bind_namespace

PLAN = "plan-a"
STORY = "S1"
ENVELOPE = {"message": {"role": "assistant", "content": "ok"},
            "prompt_eval_count": 1200, "eval_count": 34}


class _FakeStore:
    def __init__(self):
        self.appended = []

    def append_usage(self, namespace, plan, record):
        self.appended.append((namespace, plan, record))


class _FakeDriver:
    _REVIEW_TOOLS = ()
    endpoint = "http://localhost:0"
    provider = SimpleNamespace(name="lmstudio")

    def _chat(self, messages, model, tools=None):
        return dict(ENVELOPE)


@pytest.fixture
def store(monkeypatch):
    fake = _FakeStore()
    monkeypatch.setattr(usage_record, "_store", fake)
    monkeypatch.setattr(usage_record.telemetry_usage, "record", lambda record: None)
    return fake


@pytest.fixture
def registry(monkeypatch):
    registry = {
        "providers": {
            "lmstudio": {"models": {"m": {"tag": "test-model", "input_usd_per_mtok": 1.0, "output_usd_per_mtok": 1.0}}},
        }
    }
    monkeypatch.setattr(role_registry, "load_registry", lambda *a, **k: registry)


@pytest.fixture
def worktree(tmp_path):
    return tmp_path


def _review_ctx(worktree):
    return ollama_review_loop.ReviewContext(
        driver=_FakeDriver(), cwd=str(worktree), cell_dir=None,
        resolved_model="test-model", num_ctx=4096, max_steps=5,
    )


def test_review_chat_turn_in_file_mode_writes_one_usage_line_beside_review_log(
    worktree, monkeypatch, store, registry
):
    monkeypatch.setenv(checkpoint_drop.MODE_ENV, "file")

    ollama_review_loop._chat_turn(_review_ctx(worktree), [{"role": "user", "content": "hi"}], 0)

    lines = (worktree / usage_drop.DROP_NAME).read_text().splitlines()
    assert [json.loads(line) for line in lines] == [
        {"role": "review", "provider": "lmstudio", "model": "test-model",
         "input_tokens": 1200, "output_tokens": 34},
    ]
    assert store.appended == []


def test_review_chat_turn_with_bound_scope_records_once_and_writes_no_drop(
    worktree, monkeypatch, store, registry
):
    monkeypatch.setenv(checkpoint_drop.MODE_ENV, "file")

    with usage_record.usage_scope(PLAN, STORY):
        ollama_review_loop._chat_turn(_review_ctx(worktree), [{"role": "user", "content": "hi"}], 0)

    assert len(store.appended) == 1
    assert store.appended[0][2]["role"] == "review"
    assert not (worktree / usage_drop.DROP_NAME).exists()


def test_review_chat_turn_without_file_mode_or_scope_records_nothing(
    worktree, monkeypatch, store, registry
):
    monkeypatch.delenv(checkpoint_drop.MODE_ENV, raising=False)

    ollama_review_loop._chat_turn(_review_ctx(worktree), [{"role": "user", "content": "hi"}], 0)

    assert not (worktree / usage_drop.DROP_NAME).exists()
    assert store.appended == []


@pytest.fixture
def collect(monkeypatch):
    """Stub the result read and the verdict apply; the store and registry are real stubs."""
    applied = []
    monkeypatch.setattr(advance_review, "_timeout", lambda *a, **k: 60)
    monkeypatch.setattr(advance_review, "_apply", lambda *a, **k: applied.append(a))
    state = {"result": None}
    monkeypatch.setattr(
        advance_review.review_job, "collect_review_job",
        lambda job, timeout: state["result"],
    )
    return SimpleNamespace(applied=applied, state=state)


def _story(worktree):
    return {"worktree": str(worktree), "status": "tests_passed", "review_job": {"pid": 1}}


def test_finished_review_ingests_its_drop_under_the_control_plane_scope(
    worktree, monkeypatch, store, registry, collect
):
    monkeypatch.setenv(checkpoint_drop.MODE_ENV, "file")
    usage_drop.write(worktree, role="review", provider="lmstudio", model="test-model",
                     input_tokens=1200, output_tokens=34)
    collect.state["result"] = {"state": "done", "status": "approved"}

    with bind_namespace("team-x"):
        advance_review.review_or_collect(PLAN, STORY, _story(worktree), {})

    assert [(ns, plan) for ns, plan, _ in store.appended] == [("team-x", PLAN)]
    record = store.appended[0][2]
    assert record["story_key"] == STORY
    assert record["backend"] == "lmstudio"
    assert record["cost_usd"] == pytest.approx((1200 + 34) / 1_000_000)
    assert not (worktree / usage_drop.DROP_NAME).exists()
    assert len(collect.applied) == 1


def test_review_that_died_without_a_result_still_ingests_its_drop(
    worktree, monkeypatch, store, registry, collect
):
    monkeypatch.setenv(checkpoint_drop.MODE_ENV, "file")
    usage_drop.write(worktree, role="review", provider="lmstudio", model="test-model",
                     input_tokens=5, output_tokens=6)
    collect.state["result"] = {"state": "error", "error": "review job timed out"}

    advance_review.review_or_collect(PLAN, STORY, _story(worktree), {})

    assert len(store.appended) == 1
    assert store.appended[0][2]["input_tokens"] == 5


def test_running_review_leaves_its_drop_for_a_later_tick(
    worktree, monkeypatch, store, registry, collect
):
    monkeypatch.setenv(checkpoint_drop.MODE_ENV, "file")
    usage_drop.write(worktree, role="review", provider="lmstudio", model="test-model",
                     input_tokens=1200, output_tokens=34)
    collect.state["result"] = None

    advance_review.review_or_collect(PLAN, STORY, _story(worktree), {})

    assert store.appended == []
    assert (worktree / usage_drop.DROP_NAME).exists()
    assert collect.applied == []
