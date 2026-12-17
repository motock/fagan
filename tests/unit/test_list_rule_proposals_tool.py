"""The operator's MCP read of a namespace's rule proposals (ADR 0018, decisions 7 and 12).

The tool is host-scoped: a remote principal is refused by the default-deny remote
policy before the handler runs. Unlike the signal read it answers the rule text
and rationale, because standalone core lists only through this tool. Refused
proposals carry no text. The store is the in-memory record store; no network or
model call is made.
"""

from __future__ import annotations

import asyncio
import json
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
RULE_TEXT = "Name the exit code in each CLI test assertion."
RATIONALE = "Three stories were sent back for an unchecked exit code."
_BAD = {"ok": False, "error": "bad_argument"}
SUMMARY_KEYS = {
    "proposal_id",
    "lesson_id",
    "team",
    "repo",
    "status",
    "scope",
    "target_file",
    "category",
    "evidence_count",
    "reason_tokens",
    "model",
    "ts",
    "rule_text",
    "rationale",
}


def _proposal(number: int, *, hours_ago: float, team: str = "acme", status: str = "pending") -> dict:
    refused = status == "refused_guard"
    return {
        "proposal_id": f"{number:032x}",
        "ts": f"2026-12-17T{12 - int(hours_ago):02d}:00:00+00:00",
        "team": team,
        "repo": "",
        "lesson_id": f"{number + 100:032x}",
        "status": status,
        "scope": "team",
        "target_file": None if refused else "testing.md",
        "target_sha256": "" if refused else "a" * 64,
        "category": "testing",
        "rule_text": None if refused else RULE_TEXT,
        "rationale": None if refused else RATIONALE,
        "evidence": [f"{number + 200:032x}"],
        "reason_tokens": ["weakens_verification"] if refused else [],
        "model": "claude-haiku-5-5",
        "prompt_sha256": "b" * 64,
        "policy_misses": 0,
        "delivered": False,
    }


@pytest.fixture
def operator_store(monkeypatch: pytest.MonkeyPatch) -> InMemoryRecordStore:
    """Proposals in the bound namespace of several statuses and teams, plus one in another namespace."""
    store = InMemoryRecordStore()
    store.append_rule_proposal(NS, _proposal(1, hours_ago=5))
    store.append_rule_proposal(NS, _proposal(2, hours_ago=1))
    store.append_rule_proposal(NS, _proposal(3, hours_ago=3, status="refused_guard"))
    store.append_rule_proposal(NS, _proposal(4, hours_ago=2, team="other"))
    store.append_rule_proposal(OTHER_NS, _proposal(5, hours_ago=0.5))
    monkeypatch.setattr(correction_signals, "_server_store", lambda: store)
    return store


def _read(**arguments: Any) -> dict[str, Any]:
    with bind_namespace(NS):
        return server_tools_read.list_rule_proposals(**arguments)


# --- registration ---------------------------------------------------------


def test_tool_is_registered_as_the_module_function() -> None:
    registered = pipeline.server.mcp._tool_manager._tools["list_rule_proposals"]
    assert registered.fn is server_tools_read.list_rule_proposals


def test_tool_is_listed_in_the_read_tools() -> None:
    assert server_tools_read.list_rule_proposals in server_tools_read.TOOLS


# --- content --------------------------------------------------------------


def test_returns_the_bound_namespace_proposals_newest_first_with_rule_text(operator_store) -> None:
    result = _read()

    assert result["ok"] is True
    assert result["available"] is True
    ids = [p["proposal_id"] for p in result["proposals"]]
    assert ids == [f"{n:032x}" for n in (2, 4, 3, 1)]
    first = result["proposals"][0]
    assert first["rule_text"] == RULE_TEXT
    assert first["rationale"] == RATIONALE


def test_summary_carries_the_documented_fields_and_the_evidence_count(operator_store) -> None:
    (row,) = [p for p in _read()["proposals"] if p["status"] == "pending"][:1]

    assert set(row) == SUMMARY_KEYS
    assert row["evidence_count"] == 1
    assert row["model"] == "claude-haiku-5-5"


def test_refused_proposal_carries_no_text(operator_store) -> None:
    (row,) = _read(status="refused_guard")["proposals"]

    assert row["rule_text"] is None
    assert row["rationale"] is None
    assert row["reason_tokens"] == ["weakens_verification"]


def test_status_argument_keeps_only_that_status(operator_store) -> None:
    rows = _read(status="refused_guard")["proposals"]

    assert [p["status"] for p in rows] == ["refused_guard"]


def test_team_argument_keeps_only_that_team(operator_store) -> None:
    rows = _read(team="other")["proposals"]

    assert [p["team"] for p in rows] == ["other"]


def test_other_namespaces_are_never_returned(operator_store) -> None:
    ids = {p["proposal_id"] for p in _read(limit=200)["proposals"]}

    assert f"{5:032x}" not in ids


def test_limit_keeps_the_newest_proposals(operator_store) -> None:
    rows = _read(limit=2)["proposals"]

    assert [p["proposal_id"] for p in rows] == [f"{n:032x}" for n in (2, 4)]


# --- arguments ------------------------------------------------------------


@pytest.mark.parametrize(
    "arguments",
    [
        {"status": "delivered"},
        {"status": "PENDING"},
        {"status": 1},
        {"limit": 0},
        {"limit": 201},
        {"limit": True},
        {"limit": "10"},
        {"team": 7},
    ],
)
def test_bad_status_limit_or_team_is_bad_argument(operator_store, arguments) -> None:
    assert _read(**arguments) == _BAD


@pytest.mark.parametrize("limit", [1, 200])
def test_boundary_limits_are_accepted(operator_store, limit) -> None:
    assert _read(limit=limit)["ok"] is True


def test_store_without_the_capability_answers_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(correction_signals, "_server_store", lambda: object())

    assert _read() == {"ok": True, "available": False, "proposals": []}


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
    result, recorder = _remote_call({"name": "list_rule_proposals", "arguments": {}})

    assert (result["isError"], recorder.calls) == (True, 0)


def test_remote_refusal_is_audited_as_a_denied_tool_call(plan_dir) -> None:
    _remote_call({"name": "list_rule_proposals", "arguments": {}})
    records = [
        json.loads(line)
        for line in (plan_dir / HOST_AUDIT_FILE).read_text().splitlines()
        if line.strip()
    ]

    assert [
        (r["action"], r["outcome"], r["detail"]["tool"])
        for r in records
        if r["action"] == "tool:call"
    ] == [("tool:call", "denied", "list_rule_proposals")]


def test_tool_is_listed_as_host_refused_by_the_remote_policy() -> None:
    assert "list_rule_proposals" in REMOTE_HOST_REFUSED
