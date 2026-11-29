"""``--since`` counts only rulings decided on or after a UTC date."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from pipeline import server
from pipeline import triage_readiness as tr

_CLASS = "rebase_conflict"
_SINCE = "2026-11-25"


def _ruling(key: str, decided_at: str | None, *, action: str = tr.PARK_ACTION) -> dict:
    record = {"question": "failure triage", "story_key": key, "action": action, "park_class": _CLASS}
    if decided_at is not None:
        record["decided_at"] = decided_at
    return record


def _human(ruling: dict, human_action: str = "park") -> dict:
    return {
        "question": "human resolution",
        "story_key": ruling["story_key"],
        "ruling_ref": ruling["decided_at"],
        "human_action": human_action,
    }


def _report(records: list[dict], since: str | None = _SINCE) -> dict:
    day = datetime.strptime(since, "%Y-%m-%d").date() if since else None
    return tr.readiness(records, limits={"min_paired": 20, "max_false_park_percent": 10}, since=day)[_CLASS]


def _boundary_records() -> list[dict]:
    before = _ruling("B", "2026-11-24T23:59:59")
    on = _ruling("O", "2026-11-25T00:00:00")
    after = _ruling("A", "2026-11-26T12:00:00")
    return [before, _human(before), on, _human(on), after, _human(after)]


def test_before_the_date_is_excluded_and_boundary_day_included() -> None:
    cls = _report(_boundary_records())

    assert (cls["shadow_count"], cls["paired_count"]) == (2, 2)


def test_without_since_every_ruling_counts() -> None:
    cls = _report(_boundary_records(), since=None)

    assert (cls["shadow_count"], cls["paired_count"]) == (3, 3)


def test_resolution_of_excluded_ruling_is_not_paired() -> None:
    old = _ruling("B", "2026-11-01T00:00:00")

    cls = _report([old, _human(old, "resume")])

    assert (cls["shadow_count"], cls["paired_count"], cls["false_park"]) == (0, 0, 0)


def test_missing_decided_at_is_excluded_with_since_and_counted_without() -> None:
    records = [_ruling("N", None)]

    assert _report(records)["shadow_count"] == 0
    assert _report(records, since=None)["shadow_count"] == 1


def test_unparseable_decided_at_is_excluded_with_since() -> None:
    assert _report([_ruling("X", "not-a-date")])["shadow_count"] == 0


def test_timezone_offset_is_converted_to_utc() -> None:
    late_local = _ruling("Z", "2026-11-24T23:30:00-05:00")  # 2026-11-25T04:30Z

    assert _report([late_local])["shadow_count"] == 1


def test_latest_is_the_most_recent_counted_ruling_date() -> None:
    assert _report(_boundary_records())["latest"] == "2026-11-26"


def test_latest_is_dash_for_a_class_with_no_counted_ruling() -> None:
    assert _report([], since=None)["latest"] == "-"
    assert _report([_ruling("B", "2026-11-01T00:00:00")])["latest"] == "-"


def test_eligibility_uses_counted_rulings_only() -> None:
    records: list[dict] = []
    for index in range(20):
        old = _ruling(f"old{index}", "2026-11-01T00:00:00")
        records += [old, _human(old, "resume")]
    assert not _report(records, since=None)["eligible"]
    assert _report(records)["paired_count"] == 0


def test_since_applies_to_high_risk_merge_adjudications() -> None:
    old = {"question": "high-risk merge adjudication", "story_key": "M", "ruling": "park",
           "decided_at": "2026-11-01T00:00:00"}

    report = tr.readiness([old], since=datetime(2026, 11, 25).date())

    assert report["high_risk_merge"]["shadow_count"] == 0


@pytest.fixture
def plan_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_store", type("S", (), {"get_decisions": lambda self, plan: _boundary_records()})())


def test_cli_json_carries_since_and_latest(plan_log: None, capsys: pytest.CaptureFixture[str]) -> None:
    code = tr.main(["--plan", "p", "--since", _SINCE, "--json"])

    cls = json.loads(capsys.readouterr().out)["p"][_CLASS]
    assert (code, cls["since"], cls["latest"], cls["shadow_count"]) == (0, _SINCE, "2026-11-26", 2)


def test_cli_json_without_since_has_no_since_key(plan_log: None, capsys: pytest.CaptureFixture[str]) -> None:
    tr.main(["--plan", "p", "--json"])

    cls = json.loads(capsys.readouterr().out)["p"][_CLASS]
    assert "since" not in cls
    assert cls["shadow_count"] == 3


def test_cli_table_prints_since_header_line(plan_log: None, capsys: pytest.CaptureFixture[str]) -> None:
    tr.main(["--plan", "p", "--since", _SINCE])

    assert capsys.readouterr().out.splitlines()[0] == f"since: {_SINCE}"


def test_cli_table_without_since_has_no_since_line(plan_log: None, capsys: pytest.CaptureFixture[str]) -> None:
    tr.main(["--plan", "p"])

    assert not capsys.readouterr().out.startswith("since:")


@pytest.mark.parametrize("value", ["25-11-2026", "2026-02-30", "garbage", ""])
def test_cli_bad_since_exits_2(plan_log: None, capsys: pytest.CaptureFixture[str], value: str) -> None:
    code = tr.main(["--plan", "p", "--since", value])

    err = capsys.readouterr().err
    assert code == 2
    assert "YYYY-MM-DD" in err
    assert len(err.strip().splitlines()) == 1


def test_cli_future_since_exits_2(plan_log: None, capsys: pytest.CaptureFixture[str]) -> None:
    tomorrow = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%d")

    assert tr.main(["--plan", "p", "--since", tomorrow]) == 2
    assert "YYYY-MM-DD" in capsys.readouterr().err
