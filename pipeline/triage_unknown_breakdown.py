"""Break the ``unknown`` park class down by the ruling's ``reason_key``.

Read-only. A ruling written before ``reason_key`` existed is grouped under
:data:`NOT_RECORDED`. Pairing is the readiness report's own: each key is
counted by running the plan's decisions through it with the unknown rulings
of every other key removed, so a ruling pairs only inside its own plan.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from typing import Any

from . import triage_readiness as _readiness

NOT_RECORDED = "(not recorded)"
MAX_ROWS = 40


def _key(ruling: dict[str, Any]) -> str:
    value = ruling.get("reason_key")
    return value if isinstance(value, str) and value else NOT_RECORDED


def _is_unknown_ruling(record: dict[str, Any]) -> bool:
    return record.get("question") == _readiness._RULING_QUESTION and (
        (record.get("park_class") or _readiness._UNKNOWN_CLASS) == _readiness._UNKNOWN_CLASS
    )


def unknown_breakdown(
    plans: Iterable[Iterable[dict[str, Any]]],
    include_inferred: bool = False,
    since: date | None = None,
) -> list[dict[str, Any]]:
    """One row per reason key in the ``unknown`` class, most shadow rulings first."""
    rows: dict[str, dict[str, Any]] = {}
    for decisions in plans:
        records = list(decisions)
        for key in {_key(r) for r in records if _is_unknown_ruling(r)}:
            kept = [r for r in records if not _is_unknown_ruling(r) or _key(r) == key]
            tally = _readiness._classify(kept, include_inferred, since)[0][_readiness._UNKNOWN_CLASS]
            if not tally["shadow_count"]:
                continue
            row = rows.setdefault(
                key, {"reason_key": key, "shadow": 0, "paired": 0, "agree": 0, "false_park": 0, "latest": None}
            )
            row["shadow"] += tally["shadow_count"]
            row["paired"] += tally["paired_count"]
            row["agree"] += tally["agree"]
            row["false_park"] += tally["false_park"]
            if tally["latest"] and (row["latest"] is None or tally["latest"] > row["latest"]):
                row["latest"] = tally["latest"]
    return sorted(rows.values(), key=lambda row: (-row["shadow"], row["reason_key"]))


def print_breakdown(rows: list[dict[str, Any]]) -> None:
    """Print the rows as a table, at most :data:`MAX_ROWS`, then a count of the rest."""
    print(f"{'reason key':<60}{'shadow':>7}{'paired':>8}{'agree':>7}{'f-park':>7}  latest")
    for row in rows[:MAX_ROWS]:
        print(
            f"{row['reason_key']:<60}{row['shadow']:>7}{row['paired']:>8}"
            f"{row['agree']:>7}{row['false_park']:>7}  {row['latest'] or '-'}"
        )
    if len(rows) > MAX_ROWS:
        print(f"... and {len(rows) - MAX_ROWS} more keys")
