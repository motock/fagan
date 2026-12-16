"""Plan guidance accepts the ``linear`` source kind.

The enterprise Linear intake calls ``raise_guidance`` with kind ``linear`` and a
Linear identifier such as ``ENG-123``. These tests pin that the kind is accepted
with the same record, notice and validation as ``jira``, and that near-miss
spellings and malformed refs are still refused. The fixtures mirror those in
``tests/unit/test_plan_guidance.py``.
"""

import json

import pytest

from pipeline import persistence, plan_approval, plan_guidance, server

NEEDS = "plan_needs_guidance"


def _manifest():
    return {
        "repo_root": "/tmp/repo",
        "role_config": {},
        "context": "ctx",
        "stories": {
            "S1": {
                "summary": "do the thing",
                "agent_instructions": "instructions",
                "dependencies": [],
                "persona": "software-engineer",
                "model": None,
                "acceptance": ["it works"],
                "risk": "low",
                "backend": "claude",
                "tdd_split": True,
                "files": ["a.py"],
                "blocked_by": [],
                "status": "todo",
            }
        },
    }


def _read(tmp_path):
    return json.loads((tmp_path / "p.manifest.json").read_text())


@pytest.fixture
def plan(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "PLAN_DIR", tmp_path)
    monkeypatch.setattr(persistence, "PLAN_DIR", tmp_path)
    monkeypatch.delenv("PIPELINE_DASHBOARD_PUBLIC_URL", raising=False)
    (tmp_path / "p.manifest.json").write_text(json.dumps(_manifest()))
    return tmp_path


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv(plan_approval.APPROVAL_ENV, "on")
    monkeypatch.setenv("PIPELINE_POLICY_ENFORCE", "0")


@pytest.fixture
def notices(monkeypatch):
    records: list[dict] = []

    def recorder(plan_name, message, *, story_key=None, severity="info", event=None,
                 dedup_key=None, correlation_id=None, attempt=None, role=None,
                 provider=None, model=None):
        records.append({"plan": plan_name, "message": message, "event": event})

    monkeypatch.setattr(persistence, "_notify_user", recorder)
    return records


def _raise(kind="linear", ref="ENG-123"):
    return plan_guidance.raise_guidance(
        "p", ["Which team owns the rollout?"], kind, ref, "ticket text"
    )


# ---------------------------------------------------------------------------
# positive: the record and the notice
# ---------------------------------------------------------------------------


def test_raising_with_linear_source_writes_the_record_with_that_source(plan, enabled):
    result = _raise()

    assert result["ok"] is True
    record = _read(plan)["guidance"]
    assert record["status"] == "needed"
    assert record["source"] == {"kind": "linear", "ref": "ENG-123"}


def test_raising_with_linear_source_sends_exactly_one_needs_guidance_notice(
    plan, enabled, notices
):
    _raise()

    assert len(notices) == 1
    assert notices[0]["event"] == NEEDS
    assert notices[0]["plan"] == "p"


# ---------------------------------------------------------------------------
# negative: near-miss kind spellings are refused and nothing is written
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["Linear", "linear ", "LINEAR"],
                         ids=["capitalised", "trailing_space", "upper_case"])
def test_refuses_a_linear_kind_that_is_not_exact_and_writes_nothing(
    plan, enabled, notices, kind
):
    result = _raise(kind=kind)

    assert result == {"ok": False, "error": "invalid_source"}
    assert "guidance" not in _read(plan)
    assert notices == []


# ---------------------------------------------------------------------------
# negative: a malformed ref is refused even with the linear kind
# ---------------------------------------------------------------------------


def test_refuses_a_linear_ref_with_a_space_and_writes_nothing(plan, enabled, notices):
    result = _raise(ref="ENG 1")

    assert result == {"ok": False, "error": "invalid_source"}
    assert "guidance" not in _read(plan)
    assert notices == []
