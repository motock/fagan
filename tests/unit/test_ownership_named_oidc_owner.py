"""rpo-01: a named plan owner may be an OIDC principal ``<issuer>#<sub>``.

An OIDC login subject (app/oidc.py) is ``f"{iss}#{sub}"``. It is not a routing
subject (``/`` and ``#`` are outside SUBJECT_RE), so before this change the
local operator could not name such a principal as a plan's owner on first
ingest: the ingest was refused. The accepted shapes are now a routing subject
or a single-line, length-capped OIDC principal; everything else is refused with
the existing structured refusal.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.identity import LOCAL_OPERATOR
from pipeline import audit as audit_mod
from pipeline import persistence as ppers
from pipeline.ownership import (
    MAX_LENIENT_OWNER,
    OWNER_REFUSAL,
    oidc_principal_or_none,
    ownership_from_plan,
    resolve_ownership,
)

PLAN = "payments-rollout"

OIDC_OWNER = (
    "https://idp.example.test/realms/pipeline#11111111-2222-3333-4444-555555555555"
)
OIDC_PREFIX = "https://idp.example.test/a#"
OTHER_ACTOR = (
    "https://idp.example.test/realms/pipeline#99999999-8888-7777-6666-555555555555"
)


@pytest.fixture
def audit_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the audit sink at a temp directory, as the neighbouring tests do."""
    monkeypatch.setattr(ppers, "PLAN_DIR", tmp_path)
    monkeypatch.setattr(audit_mod, "PLAN_DIR", tmp_path, raising=False)
    return tmp_path


def test_local_operator_can_name_an_oidc_principal_as_owner_on_first_ingest(
    audit_dir: Path,
) -> None:
    assert resolve_ownership(
        PLAN, {"owner": OIDC_OWNER, "delegates": []}, {}, LOCAL_OPERATOR.subject
    ) == {"owner": OIDC_OWNER, "delegates": []}


def test_http_issuer_oidc_principal_is_accepted_as_owner() -> None:
    owner = "http://idp.example.test/a#b"
    assert ownership_from_plan({"owner": owner}, LOCAL_OPERATOR.subject) == {
        "owner": owner,
        "delegates": [],
    }


def test_oidc_principal_of_exactly_the_lenient_bound_is_accepted() -> None:
    owner = OIDC_PREFIX + "b" * (MAX_LENIENT_OWNER - len(OIDC_PREFIX))
    assert len(owner) == MAX_LENIENT_OWNER
    assert ownership_from_plan({"owner": owner}, LOCAL_OPERATOR.subject) == {
        "owner": owner,
        "delegates": [],
    }


def test_oidc_principal_one_character_over_the_lenient_bound_is_refused() -> None:
    owner = OIDC_PREFIX + "b" * (MAX_LENIENT_OWNER + 1 - len(OIDC_PREFIX))
    assert len(owner) == MAX_LENIENT_OWNER + 1
    with pytest.raises(ValueError) as excinfo:
        ownership_from_plan({"owner": owner}, LOCAL_OPERATOR.subject)
    assert str(excinfo.value) == OWNER_REFUSAL


@pytest.mark.parametrize(
    "owner",
    [
        "https://idp.example.test/realms/x#",  # empty sub
        "#sub",  # no issuer
        "https://idp.example.test/a#b#c",  # two #
        "https://idp.example.test/a b#c",  # space
        "https://idp.example.test/a#b\n",  # trailing newline
        " https://idp.example.test/a#b",  # leading space
        "ftp://idp.example.test/a#b",  # not http(s)
        "idp.example.test/a#b",  # no scheme
    ],
)
def test_malformed_oidc_principal_is_refused_with_the_structured_refusal(
    owner: str,
) -> None:
    with pytest.raises(ValueError) as excinfo:
        ownership_from_plan({"owner": owner}, LOCAL_OPERATOR.subject)
    assert str(excinfo.value) == OWNER_REFUSAL


def test_non_operator_naming_an_oidc_owner_other_than_itself_keeps_itself_as_owner(
    audit_dir: Path,
) -> None:
    result = resolve_ownership(
        PLAN, {"owner": OIDC_OWNER, "delegates": []}, {}, OTHER_ACTOR
    )
    assert result == {"owner": OTHER_ACTOR, "delegates": []}


def test_non_operator_naming_an_oidc_owner_is_audited_as_ignored(
    audit_dir: Path,
) -> None:
    resolve_ownership(PLAN, {"owner": OIDC_OWNER, "delegates": []}, {}, OTHER_ACTOR)
    records = [
        json.loads(line)
        for line in (audit_dir / f"{PLAN}.audit.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert [(r["action"], r["outcome"], r["detail"]) for r in records] == [
        (
            "plan:ownership_change",
            "ignored",
            {"ignored_owner": OIDC_OWNER, "ignored_delegates": 0},
        )
    ]


@pytest.mark.parametrize("value", [123, None, {"owner": OIDC_OWNER}, [OIDC_OWNER]])
def test_oidc_principal_helper_rejects_non_strings(value: object) -> None:
    assert oidc_principal_or_none(value) is None
