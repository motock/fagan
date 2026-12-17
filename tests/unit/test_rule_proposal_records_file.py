"""The rule-proposal capability, run against the JSON file store (ADR 0018)."""

from __future__ import annotations

import pytest

from pipeline.rule_proposal_records import proposal_records
from pipeline.store import FileStore
from pipeline.store_file_rule_learning import (
    FileCorrectionSignals,
    FileLessonRecords,
    FileRuleProposals,
)
from pipeline.store_records import DEFAULT_NAMESPACE
from pipeline.testing.store_conformance_rule_learning import *
from pipeline.testing.store_conformance_rule_learning import make_proposal

PROPOSAL_FILE = 'rule-proposals.json'


@pytest.fixture
def plan_dir(tmp_path):
    d = tmp_path / 'plans'
    d.mkdir()
    return d


@pytest.fixture
def proposal_store(plan_dir):
    yield FileRuleProposals(FileStore(), plans_dir=plan_dir), DEFAULT_NAMESPACE


@pytest.fixture
def signal_store(plan_dir):
    yield FileCorrectionSignals(FileStore(), plans_dir=plan_dir), DEFAULT_NAMESPACE


@pytest.fixture
def lesson_store(plan_dir):
    yield FileLessonRecords(FileStore(), plans_dir=plan_dir), DEFAULT_NAMESPACE


@pytest.fixture
def signal_serves_other_namespaces():
    """The file store serves the default namespace only."""
    return False


@pytest.fixture
def lesson_serves_other_namespaces():
    """The file store serves the default namespace only."""
    return False


@pytest.fixture
def proposal_serves_other_namespaces():
    """The file store serves the default namespace only."""
    return False


def test_file_store_offers_the_proposal_capability(plan_dir):
    assert isinstance(proposal_records(FileStore()), FileRuleProposals)


def test_proposals_are_one_json_list_and_survive_a_reopen(plan_dir):
    proposal = make_proposal()
    FileRuleProposals(FileStore(), plans_dir=plan_dir).append_rule_proposal(
        DEFAULT_NAMESPACE, proposal
    )
    assert (plan_dir / PROPOSAL_FILE).is_file()
    reopened = FileRuleProposals(FileStore(), plans_dir=plan_dir)
    assert reopened.list_rule_proposals(DEFAULT_NAMESPACE) == [proposal]


def test_a_file_that_is_not_valid_json_is_refused_and_left_alone(plan_dir):
    from pipeline.store_records import RecordStoreError

    path = plan_dir / PROPOSAL_FILE
    path.write_text('{not json', encoding='utf-8')
    records = FileRuleProposals(FileStore(), plans_dir=plan_dir)
    with pytest.raises(RecordStoreError):
        records.append_rule_proposal(DEFAULT_NAMESPACE, make_proposal())
    assert path.read_text(encoding='utf-8') == '{not json'
