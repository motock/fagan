"""The local agent's model calls hand their token counts to the usage drop.

A sandboxed agent process has no store and no bound usage scope, so before
this change a chat turn recorded nothing. These tests drive one real chat
turn through scripts/local_agent.py (the provider path and the Ollama stream
path) and check what it leaves behind on disk and in the store.
"""

import importlib.util
import json
import os
from pathlib import Path

import httpx
import pytest

from app import role_registry
from pipeline import checkpoint_drop, usage_drop, usage_record

os.environ.setdefault("LOCAL_AGENT_MODEL", "test-model")
_spec = importlib.util.spec_from_file_location(
    "local_agent_usage_drop_under_test",
    str(Path(__file__).parent.parent.parent / "scripts" / "local_agent.py"),
)
la = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(la)

MESSAGES = [{"role": "user", "content": "hi"}]


class _FakeStore:
    def __init__(self):
        self.appended = []

    def append_usage(self, namespace, plan, record):
        self.appended.append((namespace, plan, record))


class _FakeProvider:
    name = "lmstudio"

    def chat(self, messages, **kwargs):
        return {
            "message": {"role": "assistant", "content": "ok"},
            "prompt_eval_count": 1200,
            "eval_count": 34,
        }


class _FakeStream:
    def __init__(self, chunks):
        self._chunks = chunks

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        return None

    def iter_lines(self):
        for chunk in self._chunks:
            yield json.dumps(chunk).encode()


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
            "ollama": {"models": {"m": {"tag": "test-model", "input_usd_per_mtok": 1.0, "output_usd_per_mtok": 1.0}}},
        }
    }
    monkeypatch.setattr(role_registry, "load_registry", lambda *a, **k: registry)


@pytest.fixture
def worktree(tmp_path, monkeypatch):
    monkeypatch.setattr(la, "CWD", tmp_path)
    monkeypatch.setattr(la, "PROVIDER", "lmstudio")
    monkeypatch.setattr(la, "MODEL", "test-model")
    return tmp_path


def test_provider_chat_turn_in_file_mode_writes_one_usage_line(
    worktree, monkeypatch, store, registry
):
    monkeypatch.setenv(checkpoint_drop.MODE_ENV, "file")
    monkeypatch.setattr(la.inference_providers, "get_local_provider", lambda *a, **k: _FakeProvider())

    la._provider_chat_turn(MESSAGES)

    lines = (worktree / usage_drop.DROP_NAME).read_text().splitlines()
    assert [json.loads(line) for line in lines] == [
        {"role": "dispatch", "provider": "lmstudio", "model": "test-model",
         "input_tokens": 1200, "output_tokens": 34},
    ]
    assert store.appended == []


def test_provider_chat_turn_without_file_mode_or_scope_records_nothing(
    worktree, monkeypatch, store, registry
):
    monkeypatch.delenv(checkpoint_drop.MODE_ENV, raising=False)
    monkeypatch.setattr(la.inference_providers, "get_local_provider", lambda *a, **k: _FakeProvider())

    la._provider_chat_turn(MESSAGES)

    assert not (worktree / usage_drop.DROP_NAME).exists()
    assert store.appended == []


def test_stream_chat_turn_in_file_mode_writes_one_usage_line(
    worktree, monkeypatch, store, registry
):
    monkeypatch.setenv(checkpoint_drop.MODE_ENV, "file")
    monkeypatch.setattr(la, "PROVIDER", "ollama")
    monkeypatch.setattr(la, "_last_prompt_eval_count", None)
    chunks = [
        {"message": {"role": "assistant", "content": "ok"}, "done": False},
        {"message": {"role": "assistant", "content": ""}, "done": True,
         "prompt_eval_count": 800, "eval_count": 12},
    ]
    monkeypatch.setattr(httpx, "stream", lambda *a, **k: _FakeStream(chunks))

    la._stream_one_turn({"model": "test-model", "messages": MESSAGES})

    lines = (worktree / usage_drop.DROP_NAME).read_text().splitlines()
    assert [json.loads(line) for line in lines] == [
        {"role": "dispatch", "provider": "ollama", "model": "test-model",
         "input_tokens": 800, "output_tokens": 12},
    ]
    assert store.appended == []
