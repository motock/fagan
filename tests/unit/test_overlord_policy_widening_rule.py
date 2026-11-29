"""The no_commit_first_attempt paragraph: widening the kind of change is the owner's decision."""

import re
from pathlib import Path

_POLICY = Path(__file__).resolve().parents[2] / "overlord-policy.md"


def _failure_triage_part(policy: str) -> str:
    return policy.partition("## Failure triage")[2]


def _paragraph_naming(section: str, *needles: str) -> str | None:
    """Return the first paragraph containing every needle, or None."""
    for paragraph in re.split(r"\n\s*\n", section):
        flat = re.sub(r"\s+", " ", paragraph)
        if all(n in flat for n in needles):
            return flat
    return None


_NEEDLES = ("no_commit_first_attempt", "park_for_human", "owner's decision")


def test_policy_rules_park_for_human_when_the_fix_widens_the_kind_of_change():
    section = _failure_triage_part(_POLICY.read_text(encoding="utf-8"))
    assert _paragraph_naming(section, *_NEEDLES) is not None


def test_helper_reports_missing_paragraph_when_policy_lacks_it():
    section = _failure_triage_part(
        "## Failure triage\n\n`no_commit_first_attempt` rows.\n\nOther `park_for_human` text.\n"
    )
    assert _paragraph_naming(section, *_NEEDLES) is None


def test_helper_reports_missing_paragraph_without_a_failure_triage_section():
    assert _paragraph_naming(_failure_triage_part("no such section"), *_NEEDLES) is None
