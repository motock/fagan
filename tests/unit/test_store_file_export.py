"""``export_namespace`` on the file record layout (ADR 0009, decision 6).

The conformance suite grades the contract. These cases cover what only the file
layout can get wrong: plan names recovered from sidecar file names, a journal
that is attributed to the right plan, a journal no plan can own, and a
manifest read without its revision field. Each case runs against a real plans
directory in ``tmp_path``.
"""

import hashlib

import pytest

import pipeline.paths
import pipeline.persistence
import pipeline.server
from pipeline.store import FileStore
from pipeline.store_records import DEFAULT_NAMESPACE, RecordStoreError

PLAN = 'contract-plan'
M1 = {'schema_version': 1, 'stories': {'S1': {'status': 'pending'}}}
DRAFT = {'epics': [{'summary': 'e', 'stories': [{'key': 'S-1'}]}]}
REPO_KEY = 'a' * 16
SECURITY_STATE = {'repo_root': '/repos/app', 'last_audited_sha': 'a' * 40}
CONTENT = 'context body'


@pytest.fixture
def plans(tmp_path, monkeypatch):
    """Point every plans-directory binding at ``tmp_path``; return that directory."""
    directory = tmp_path / 'plans'
    directory.mkdir()
    monkeypatch.setattr(pipeline.server, 'PLAN_DIR', directory)
    monkeypatch.setattr(pipeline.persistence, 'PLAN_DIR', directory)
    monkeypatch.setattr(pipeline.paths, 'PLAN_DIR', directory)
    return directory


@pytest.fixture
def records(plans):
    return FileStore().records()


def _exported(records, kind):
    """The records of one kind the export of the default namespace yields."""
    return [record for k, record in records.export_namespace(DEFAULT_NAMESPACE) if k == kind]


def test_a_journal_is_attributed_to_the_plan_it_belongs_to_when_plan_names_share_a_prefix(records):
    records.put_manifest(DEFAULT_NAMESPACE, 'release', M1)
    records.put_manifest(DEFAULT_NAMESPACE, 'release.x', M1)
    records.append_journal(DEFAULT_NAMESPACE, 'release.x', 'S-1', {'event': 'dispatched'})

    journals = _exported(records, 'journal')

    assert journals == [{'plan': 'release.x', 'story_key': 'S-1', 'record': {'event': 'dispatched'}}]


def test_a_journal_no_visible_plan_owns_refuses_the_whole_export_before_any_record(records, plans):
    records.put_manifest(DEFAULT_NAMESPACE, PLAN, M1)
    (plans / 'ghost.S-1.journal.json').write_text('[]')

    with pytest.raises(RecordStoreError) as refused:
        records.export_namespace(DEFAULT_NAMESPACE)

    assert 'ghost' not in str(refused.value)


def test_a_plan_known_only_by_its_decisions_is_exported_with_no_manifest(records):
    records.append_decision(DEFAULT_NAMESPACE, 'solo', {'decision': 'approve'})

    export = records.export_namespace(DEFAULT_NAMESPACE)
    pairs = list(export)

    assert [r for k, r in pairs if k == 'decisions'] == [
        {'plan': 'solo', 'record': {'decision': 'approve'}}
    ]
    assert export.counts['manifest'] == 0


def test_a_plan_known_only_by_its_draft_is_exported_with_that_draft(records):
    records.put_plan_draft(DEFAULT_NAMESPACE, PLAN, DRAFT)

    assert _exported(records, 'plan_draft') == [{'plan': PLAN, 'draft': DRAFT}]


def test_a_sidecar_whose_name_is_not_a_plan_name_is_skipped_without_error(records, plans):
    (plans / 'Bad NS.decisions.json').write_text('[]')

    assert _exported(records, 'decisions') == []


def test_a_manifest_is_exported_without_its_revision_field(records):
    records.put_manifest(DEFAULT_NAMESPACE, PLAN, M1)

    assert _exported(records, 'manifest') == [{'plan': PLAN, 'manifest': M1}]


def test_a_security_audit_state_is_exported_under_its_repo_key(records):
    records.put_security_audit_state(DEFAULT_NAMESPACE, REPO_KEY, SECURITY_STATE)

    assert _exported(records, 'security_audit_state') == [
        {'repo_key': REPO_KEY, 'state': SECURITY_STATE}
    ]


def test_a_context_snapshot_is_exported_under_the_sha256_digest_of_its_content(records):
    digest = 'sha256:' + hashlib.sha256(CONTENT.encode('utf-8')).hexdigest()
    records.put_context_snapshot(DEFAULT_NAMESPACE, digest, CONTENT, {'source': 'unit'})

    assert [(r['digest'], r['content']) for r in _exported(records, 'context_snapshot')] == [
        (digest, CONTENT)
    ]


def test_an_audit_entry_is_exported_and_the_audit_chain_still_holds_it(records):
    audit = records._store.audit_log()
    audit.append(DEFAULT_NAMESPACE, PLAN, {'event': 'dispatched'})

    export = records.export_namespace(DEFAULT_NAMESPACE)
    list(export)

    assert export.counts['audit'] == 1
    assert len(audit.read_chain(DEFAULT_NAMESPACE, PLAN)) == 1
