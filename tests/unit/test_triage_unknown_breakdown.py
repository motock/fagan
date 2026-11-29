"""A triage ruling records ``reason_key``; ``--unknown-breakdown`` groups the unknown class by it."""

from __future__ import annotations

import json

import pytest

from pipeline import triage
from pipeline import triage_readiness as tr
from pipeline.triage_unknown_breakdown import NOT_RECORDED

_RULING = "RULING: x\nTIER: hard\nRISK: low\nRATIONALE: r\nNOTIFY_USER: no\nACTION: park_for_human\n"


def test_a_new_ruling_record_carries_the_reason_key(monkeypatch) -> None:
    records: list[dict] = []
    monkeypatch.setattr(triage, "_load_policy", lambda: "POLICY", raising=False)
    monkeypatch.setattr(triage, "_plan_role_config", lambda plan_name: {}, raising=False)
    monkeypatch.setattr(triage, "_append_decision", lambda plan, record: records.append(record), raising=False)
    monkeypatch.setattr(triage, "_invoke_overlord", lambda prompt, plan_role_config=None: _RULING)
    story = {"key": "s-1", "status": "parked", "parked_reason": "rework budget exhausted after 3 review cycles"}

    triage.rule_on_story("plan-x", "s-1", story, "EVIDENCE")

    assert records[0]["reason_key"] == "rework budget exhausted after N review cycles"


def _ruling(key: str, day: str, reason_key: str | None, park_class: str = "unknown", action: str = tr.PARK_ACTION) -> dict:
    record = {
        "question": "failure triage", "story_key": key, "action": action,
        "park_class": park_class, "decided_at": f"{day}T10:00:00+00:00",
    }
    if reason_key is not None:
        record["reason_key"] = reason_key
    return record


def _human(ruling: dict, human_action: str = "park") -> dict:
    return {
        "question": "human resolution", "story_key": ruling["story_key"],
        "ruling_ref": ruling["decided_at"], "human_action": human_action,
    }


def _run(monkeypatch, capsys, plans: dict[str, list[dict]], *argv: str) -> str:
    monkeypatch.setattr(tr, "_read_decisions", lambda plan: plans[plan])
    assert tr.main(["--plan", *plans, "--unknown-breakdown", *argv]) == 0
    return capsys.readouterr().out


def _rows(monkeypatch, capsys, plans, *argv):
    return json.loads(_run(monkeypatch, capsys, plans, "--json", *argv))


def test_groups_by_key_sorted_by_shadow_with_pairing(monkeypatch, capsys) -> None:
    a1, a2, b1 = _ruling("1", "2026-11-26", "a"), _ruling("2", "2026-11-27", "a"), _ruling("3", "2026-11-28", "b")
    rows = _rows(monkeypatch, capsys, {"p": [b1, a1, a2, _human(a1, "park"), _human(a2, "resume")]})

    assert [(r["reason_key"], r["shadow"], r["paired"], r["agree"], r["false_park"], r["latest"]) for r in rows] == [
        ("a", 2, 2, 1, 1, "2026-11-27"),
        ("b", 1, 0, 0, 0, "2026-11-28"),
    ]


def test_other_classes_are_not_listed(monkeypatch, capsys) -> None:
    rows = _rows(monkeypatch, capsys, {"p": [_ruling("1", "2026-11-26", "a", park_class="rebase_conflict")]})

    assert rows == []


def test_old_records_are_reported_as_not_recorded(monkeypatch, capsys) -> None:
    out = _run(monkeypatch, capsys, {"p": [_ruling("1", "2026-11-26", None)]})

    assert NOT_RECORDED in out


def test_since_excludes_earlier_rulings(monkeypatch, capsys) -> None:
    plans = {"p": [_ruling("1", "2026-11-20", "old"), _ruling("2", "2026-11-27", "new")]}

    rows = _rows(monkeypatch, capsys, plans, "--since", "2026-11-25")

    assert [r["reason_key"] for r in rows] == ["new"]


def test_plans_are_pooled_per_key(monkeypatch, capsys) -> None:
    plans = {"p": [_ruling("1", "2026-11-26", "k")], "q": [_ruling("2", "2026-11-27", "k")]}

    rows = _rows(monkeypatch, capsys, plans)

    assert [(r["reason_key"], r["shadow"]) for r in rows] == [("k", 2)]


def test_plan_selection_limits_the_rows(monkeypatch, capsys) -> None:
    monkeypatch.setattr(tr, "_read_decisions", lambda plan: {"p": [_ruling("1", "2026-11-26", "k1")], "q": [_ruling("2", "2026-11-26", "k2")]}[plan])

    assert tr.main(["--plan", "p", "--unknown-breakdown", "--json"]) == 0

    assert [r["reason_key"] for r in json.loads(capsys.readouterr().out)] == ["k1"]


def test_table_is_capped_at_40_rows(monkeypatch, capsys) -> None:
    out = _run(monkeypatch, capsys, {"p": [_ruling(str(i), "2026-11-26", f"key{i:02d}") for i in range(45)]})

    assert sum(line.startswith("key") for line in out.splitlines()) == 40
    assert out.rstrip().endswith("... and 5 more keys")


def test_table_at_exactly_40_has_no_more_line(monkeypatch, capsys) -> None:
    out = _run(monkeypatch, capsys, {"p": [_ruling(str(i), "2026-11-26", f"key{i:02d}") for i in range(40)]})

    assert "more keys" not in out


@pytest.mark.parametrize("flag", [[], ["--json"]])
def test_default_report_is_unchanged_without_the_flag(monkeypatch, capsys, flag) -> None:
    ruling = _ruling("1", "2026-11-26", "k")
    monkeypatch.setattr(tr, "_read_decisions", lambda plan: [ruling])
    tr.main(["--plan", "p", *flag])
    with_key = capsys.readouterr().out
    ruling.pop("reason_key")
    tr.main(["--plan", "p", *flag])

    assert capsys.readouterr().out == with_key
    assert "reason" not in with_key
