"""``unpark_story`` clears the merge attempt counter when it sets ``pr_open``.

A story whose merge gate failed ``MERGE_MAX_ATTEMPTS`` times ends ``failed`` with
``merge_attempts`` at the cap. An operator who fixes the cause and unblocks to
``pr_open`` without naming ``merge_attempts`` would otherwise see the next gate
failure counted as cap+1, so the gate gives up after one try. Setting ``pr_open``
therefore removes the counter in the same write. Every other status, and a call
with no status, leaves it alone unless the caller named it.

Shares the fixtures and manifest helpers of ``test_unpark.py``; see that module
for why every ``PLAN_DIR`` binding is patched to ``tmp_path``.
"""

from __future__ import annotations

import pytest

import pipeline.server as p
from app.identity import Principal
from pipeline import persistence as ppers
from pipeline import plan_approval
from pipeline import server_tools_lifecycle as lifecycle
from pipeline import unpark as unpark_mod
from pipeline.actor import bind_principal
from pipeline.authorization import ENFORCE_ENV
from pipeline.store import FileStore

_PLAN = "forge"
_STORY = "FORGE-S1B"
_OWNER = "https://idp#alice"
_ALICE = Principal(subject=_OWNER, auth_method="oidc")


@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    """Point every ``PLAN_DIR`` binding at ``tmp_path``."""
    d = tmp_path / "plans"
    d.mkdir()
    monkeypatch.setattr(p, "PLAN_DIR", d)
    monkeypatch.setattr(ppers, "PLAN_DIR", d)
    return d


def _write_manifest(story: dict) -> None:
    FileStore().save_manifest(_PLAN, {"plan": _PLAN, "stories": {_STORY: story}})


def _read_story() -> dict:
    return FileStore().get_manifest(_PLAN)["stories"][_STORY]


def _capture_notices(monkeypatch) -> list[dict]:
    """Replace the notification seam and record every call's kwargs."""
    notices: list[dict] = []

    def fake(plan_name, message, **kwargs):
        notices.append({"plan": plan_name, "message": message, **kwargs})

    monkeypatch.setattr(unpark_mod, "_notify_user", fake)
    return notices


def _merge_failed_story(status: str = "failed") -> dict:
    return {
        "status": status,
        "pr_url": "https://x/1",
        "merge_attempts": 3,
    }


def test_pr_open_removes_merge_attempts_and_names_it_in_cleared(plan_dir, monkeypatch):
    _write_manifest(_merge_failed_story())
    _capture_notices(monkeypatch)

    result = unpark_mod.clear_story_fields(_PLAN, _STORY, [], status="pr_open")

    assert "merge_attempts" not in _read_story()
    assert result["cleared"] == ["merge_attempts"]


def test_pr_open_on_a_story_without_merge_attempts_succeeds_and_does_not_name_it(
    plan_dir, monkeypatch
):
    _write_manifest({"status": "failed", "pr_url": "https://x/1"})
    _capture_notices(monkeypatch)

    result = unpark_mod.clear_story_fields(_PLAN, _STORY, [], status="pr_open")

    assert _read_story()["status"] == "pr_open"
    assert "merge_attempts" not in result["cleared"]


def test_tests_passed_keeps_merge_attempts(plan_dir, monkeypatch):
    _write_manifest(_merge_failed_story())
    _capture_notices(monkeypatch)

    result = unpark_mod.clear_story_fields(_PLAN, _STORY, [], status="tests_passed")

    assert _read_story()["merge_attempts"] == 3
    assert "merge_attempts" not in result["cleared"]


def test_no_status_and_no_clear_fields_keeps_merge_attempts(plan_dir, monkeypatch):
    _write_manifest(_merge_failed_story())
    _capture_notices(monkeypatch)

    result = unpark_mod.clear_story_fields(_PLAN, _STORY, [])

    assert _read_story()["merge_attempts"] == 3
    assert result["cleared"] == []


def test_no_status_clearing_merge_attempts_by_name_still_clears_it(plan_dir, monkeypatch):
    _write_manifest(_merge_failed_story())
    _capture_notices(monkeypatch)

    result = unpark_mod.clear_story_fields(_PLAN, _STORY, ["merge_attempts"])

    assert "merge_attempts" not in _read_story()
    assert result["cleared"] == ["merge_attempts"]


@pytest.fixture
def tool_path(plan_dir, monkeypatch):
    """The MCP ``unblock_story`` path: owner-authorized, no approval or enforcement gate."""
    monkeypatch.delenv(ENFORCE_ENV, raising=False)
    monkeypatch.delenv(plan_approval.APPROVAL_ENV, raising=False)
    _capture_notices(monkeypatch)
    monkeypatch.setattr(unpark_mod, "_record_resolution", lambda *a, **k: None)
    return plan_dir


def _write_tool_story(story: dict) -> None:
    FileStore().save_manifest(
        _PLAN, {"plan": _PLAN, "owner": _OWNER, "stories": {_STORY: story}}
    )


def _unblock_tool(**kwargs) -> dict:
    args = {"plan_name": _PLAN, "story_key": _STORY, "clear_fields": []}
    args.update(kwargs)
    with bind_principal(_ALICE):
        return lifecycle.unblock_story(**args)


def test_tool_pr_open_removes_merge_attempts_and_names_it_in_cleared(tool_path):
    _write_tool_story(_merge_failed_story())

    result = _unblock_tool(status="pr_open")

    assert result["ok"] is True
    assert "merge_attempts" not in _read_story()
    assert result["cleared"] == ["merge_attempts"]


def test_tool_tests_passed_keeps_merge_attempts(tool_path):
    _write_tool_story(_merge_failed_story())

    result = _unblock_tool(status="tests_passed")

    assert result["ok"] is True
    assert _read_story()["merge_attempts"] == 3
    assert "merge_attempts" not in result["cleared"]


def test_tool_no_status_keeps_merge_attempts(tool_path):
    _write_tool_story(_merge_failed_story())

    result = _unblock_tool()

    assert result["ok"] is True
    assert _read_story()["merge_attempts"] == 3
    assert result["cleared"] == []
