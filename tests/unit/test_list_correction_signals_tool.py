"""The operator's MCP read of a namespace's correction signals (ADR 0018).

The tool is host-scoped and local only: a remote principal is refused by the
default-deny remote policy before the handler runs, and the refusal is audited.
It answers counts and identifiers, never excerpt text. The store is the
in-memory record store and the policy is driven directly, as
tests/unit/test_remote_tool_policy.py does; no network or model call is made.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import pipeline.persistence
import pipeline.server
from app.identity import Principal
from pipeline import correction_signals, server_tools_read
from pipeline.actor import bind_namespace, bind_principal
from pipeline.audit import HOST_AUDIT_FILE
from pipeline.remote_tool_policy import REMOTE_HOST_REFUSED, remote_tool_policy
from pipeline.store_memory import InMemoryRecordStore

NS = "acme"
OTHER_NS = "globex-ns"
ALICE = Principal(subject="https://idp#alice", auth_method="oidc")
SENTINEL = object()
EXCERPT = "the reviewer said to use the fixture factory"
SUMMARY_KEYS = {
    "signal_id",
    "ts",
    "team",
    "repo",
    "plan",
    "story_key",
    "source",
    "originator",
    "files",
    "lesson_id",
    "excerpt_chars",
}


def _signal(
    number: int, *, hours_ago: float, team: str = "acme", excerpt: str = EXCERPT
) -> dict:
    ts = datetime.now(UTC) - timedelta(hours=hours_ago)
    return {
        "signal_id": f"{number:032x}",
        "ts": ts.isoformat(),
        "team": team,
        "repo": "github.com/acme/widgets",
        "plan": "csc-plan",
        "story_key": f"story-{number}",
        "source": "review",
        "originator": "reviewer",
        "files": ["pipeline/a.py"],
        "excerpt": excerpt,
        "ruling_ref": None,
        "assignment": None,
        "lesson_id": None,
    }


def _memory_with(*signals: tuple[str, dict]) -> InMemoryRecordStore:
    store = InMemoryRecordStore()
    for namespace, record in signals:
        store.append_correction_signal(namespace, record)
    return store


@pytest.fixture
def operator_store(monkeypatch: pytest.MonkeyPatch) -> InMemoryRecordStore:
    """Three signals in the bound namespace (newest first in the check) and one elsewhere."""
    store = _memory_with(
        (NS, _signal(1, hours_ago=5)),
        (NS, _signal(2, hours_ago=1)),
        (NS, _signal(3, hours_ago=3)),
        (OTHER_NS, _signal(4, hours_ago=0.5)),
    )
    monkeypatch.setattr(correction_signals, "_server_store", lambda: store)
    return store


def _read(**arguments: Any) -> dict[str, Any]:
    with bind_namespace(NS):
        return server_tools_read.list_correction_signals(**arguments)


# --- registration ---------------------------------------------------------


def test_tool_is_registered_as_the_module_function() -> None:
    registered = pipeline.server.mcp._tool_manager._tools["list_correction_signals"]
    assert registered.fn is server_tools_read.list_correction_signals


# --- the read -------------------------------------------------------------


def test_returns_the_bound_namespace_signals_newest_first(operator_store) -> None:
    result = _read()
    assert (
        result["ok"],
        result["available"],
        [s["signal_id"] for s in result["signals"]],
    ) == (
        True,
        True,
        [f"{2:032x}", f"{3:032x}", f"{1:032x}"],
    )


def test_summary_carries_identifiers_and_excerpt_length_not_text(
    operator_store,
) -> None:
    summary = _read()["signals"][0]
    assert (set(summary), summary["excerpt_chars"]) == (SUMMARY_KEYS, len(EXCERPT))


def test_summary_never_contains_the_excerpt_text(operator_store) -> None:
    assert EXCERPT not in json.dumps(_read())


def test_limit_keeps_the_newest_signals(operator_store) -> None:
    result = _read(limit=2)
    assert [s["signal_id"] for s in result["signals"]] == [f"{2:032x}", f"{3:032x}"]


def test_signals_older_than_days_are_not_returned(monkeypatch) -> None:
    store = _memory_with(
        (NS, _signal(1, hours_ago=24 * 40)),
        (NS, _signal(2, hours_ago=24)),
    )
    monkeypatch.setattr(correction_signals, "_server_store", lambda: store)
    assert [s["signal_id"] for s in _read(days=30)["signals"]] == [f"{2:032x}"]


def test_team_argument_keeps_only_that_team(monkeypatch) -> None:
    store = _memory_with(
        (NS, _signal(1, hours_ago=1, team="acme")),
        (NS, _signal(2, hours_ago=2, team="globex")),
    )
    monkeypatch.setattr(correction_signals, "_server_store", lambda: store)
    assert [s["signal_id"] for s in _read(team="globex")["signals"]] == [f"{2:032x}"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"days": 0},
        {"days": 91},
        {"days": True},
        {"limit": 0},
        {"limit": 501},
        {"limit": True},
        {"team": 7},
    ],
)
def test_out_of_range_or_wrong_type_arguments_are_bad_argument(
    operator_store, arguments
) -> None:
    assert _read(**arguments) == {"ok": False, "error": "bad_argument"}


@pytest.mark.parametrize(
    "arguments", [{"days": 1, "limit": 1}, {"days": 90, "limit": 500}]
)
def test_boundary_arguments_are_accepted(operator_store, arguments) -> None:
    assert _read(**arguments)["ok"] is True


def test_store_without_the_capability_answers_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(correction_signals, "_server_store", lambda: object())
    assert _read() == {"ok": True, "available": False, "signals": []}


# --- remote refusal -------------------------------------------------------


class _Ctx:
    def __init__(self, params: object) -> None:
        self.method = "tools/call"
        self.params = params


class _Recorder:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, ctx: Any) -> object:
        self.calls += 1
        return SENTINEL


@pytest.fixture
def plan_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(pipeline.persistence, "PLAN_DIR", tmp_path)
    return tmp_path


def _remote_call(params: dict) -> tuple[object, _Recorder]:
    recorder = _Recorder()

    async def _run() -> object:
        with bind_principal(ALICE):
            return await remote_tool_policy(_Ctx(params), recorder)

    return asyncio.run(_run()), recorder


def test_remote_caller_is_refused_before_the_handler_runs(plan_dir) -> None:
    result, recorder = _remote_call(
        {"name": "list_correction_signals", "arguments": {}}
    )
    assert (result["isError"], recorder.calls) == (True, 0)


def test_remote_refusal_is_audited_as_a_denied_tool_call(plan_dir) -> None:
    _remote_call({"name": "list_correction_signals", "arguments": {}})
    records = [
        json.loads(line)
        for line in (plan_dir / HOST_AUDIT_FILE).read_text().splitlines()
        if line.strip()
    ]
    assert [
        (r["action"], r["outcome"], r["detail"]["tool"])
        for r in records
        if r["action"] == "tool:call"
    ] == [("tool:call", "denied", "list_correction_signals")]


def test_tool_is_listed_as_host_refused_by_the_remote_policy() -> None:
    assert "list_correction_signals" in REMOTE_HOST_REFUSED
