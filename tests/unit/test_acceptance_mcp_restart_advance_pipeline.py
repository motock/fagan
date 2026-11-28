"""Acceptance oracle: advance_pipeline's merge gate must tell the operator to
reconnect when the merge it just landed changed the MCP server's own source.

Read-only fixture. This drives the real advance_pipeline entrypoint (not the
helper in isolation) so it fails if the wiring is missing.
"""
import json

import pytest

from pipeline import config as _owner_config
from pipeline import persistence as ppers
from pipeline import pr as _pr_owner
from pipeline import server as p


@pytest.fixture(autouse=True)
def _repo_without_ci_workflows(monkeypatch):
    """These tests fake a gh failure and expect the no-CI path (state 'none');
    the live repo declares workflows, which would now yield 'unreadable'."""
    import pipeline.ci as _pci

    monkeypatch.setattr(_pci, "_repo_has_ci_configured", lambda: False)


@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    d = tmp_path / "plans"
    d.mkdir()
    monkeypatch.setattr(p, "PLAN_DIR", d)
    monkeypatch.setattr(ppers, "PLAN_DIR", d)
    return d


def _write_manifest(plan_dir, plan_name):
    stories = {
        "P1": {
            "summary": "approved",
            "status": "pr_open",
            "review_verdict": "APPROVE", "review_verdict_sha": "stub-head",
            "risk": "low",
            "worktree": "/x",
        }
    }
    (plan_dir / f"{plan_name}.manifest.json").write_text(
        json.dumps({"epics": {}, "stories": stories}, indent=2)
    )


def _run(plan_dir, monkeypatch, touched, plan_name):
    notes = []
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTONOMY", "gated")
    monkeypatch.setattr(_owner_config, "PIPELINE_RISK_THRESHOLD", "low")
    _write_manifest(plan_dir, plan_name)
    monkeypatch.setattr(_pr_owner, "_merge_pr", lambda wt, key: "merged")
    monkeypatch.setattr("pipeline.ticketing._mark_plane_done", lambda key, plan=None: None)
    monkeypatch.setattr(
        ppers, "_notify_user", lambda plan, msg, **kwargs: notes.append(msg)
    )
    monkeypatch.setattr("pipeline.self_modification._mcp_self_source_touched", lambda worktree, base_ref: list(touched)
    )
    result = p.advance_pipeline(plan_name)
    assert result["merged"] == ["P1"], result
    return notes


def _reconnect_notices(notes):
    return [n for n in notes if "/mcp reconnect" in n]


def test_notifies_when_pipeline_server_py_was_merged(plan_dir, monkeypatch):
    notes = _run(plan_dir, monkeypatch, ["pipeline/server.py"], "apsrv")
    hits = _reconnect_notices(notes)
    assert len(hits) == 1, notes
    assert "pipeline/server.py" in hits[0]


def test_notifies_when_only_the_app_module_was_merged(plan_dir, monkeypatch):
    notes = _run(plan_dir, monkeypatch, ["app/pipeline_mcp_server.py"], "apapp")
    hits = _reconnect_notices(notes)
    assert len(hits) == 1, notes
    assert "app/pipeline_mcp_server.py" in hits[0]


def test_both_files_produce_exactly_one_notification(plan_dir, monkeypatch):
    notes = _run(
        plan_dir,
        monkeypatch,
        ["pipeline/server.py", "app/pipeline_mcp_server.py"],
        "apboth",
    )
    hits = _reconnect_notices(notes)
    assert len(hits) == 1, notes
    assert "pipeline/server.py" in hits[0]
    assert "app/pipeline_mcp_server.py" in hits[0]


def test_unrelated_merge_emits_no_reconnect_notice(plan_dir, monkeypatch):
    notes = _run(plan_dir, monkeypatch, [], "apnone")
    assert _reconnect_notices(notes) == []


def test_detection_runs_before_merge_pr_destroys_the_worktree(plan_dir, monkeypatch):
    order = []
    monkeypatch.setattr(_owner_config, "PIPELINE_AUTONOMY", "gated")
    monkeypatch.setattr(_owner_config, "PIPELINE_RISK_THRESHOLD", "low")
    _write_manifest(plan_dir, "aporder")
    monkeypatch.setattr(
        _pr_owner, "_merge_pr", lambda wt, key: order.append("merge") or "merged"
    )
    monkeypatch.setattr("pipeline.ticketing._mark_plane_done", lambda key, plan=None: None)
    monkeypatch.setattr(ppers, "_notify_user", lambda plan, msg, **kwargs: None)

    def _detect(worktree, base_ref):
        order.append("detect")
        return ["pipeline/server.py"]

    monkeypatch.setattr("pipeline.self_modification._mcp_self_source_touched", _detect)

    result = p.advance_pipeline("aporder")

    assert result["merged"] == ["P1"], result
    assert order == ["detect", "merge"], order
