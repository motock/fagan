"""``purge_namespace`` on the in-memory record store (ADR 0009).

The shared contract suite covers the kinds every served namespace holds. These
cases cover what it does not seed: the outbox and the security-audit state, and
the per-plan lock a purge takes. The lock case holds a real plan lock on a second
thread, so no internal call is mocked.
"""

import contextlib
import threading

import pytest

from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_purge import NamespaceBusyError
from pipeline.store_records import DEFAULT_NAMESPACE

FOREIGN = 'foreign'
ALPHA = 'alpha'
BETA = 'beta'
REPO_KEY = 'a' * 16
AUDIT_STATE = {
    'repo_root': '/repos/app',
    'last_audited_sha': 'a' * 40,
    'last_audited_at': '2026-09-26T12:00:00+00:00',
}
OUTBOX_CHANNEL = 'ops'
OUTBOX_RECORD = {'ts': '2026-11-10T09:00:00Z', 'message': 'plan ready'}
MANIFEST = {'title': 'a plan'}


@pytest.fixture
def store():
    return InMemoryRecordStore()


@contextlib.contextmanager
def _plan_held_by_another_thread(store, namespace, plan_name):
    """Hold ``(namespace, plan_name)``'s lock on a second thread until the block exits."""
    acquired = threading.Event()
    release = threading.Event()

    def holder():
        with store.transaction(namespace, plan_name) as held:
            assert held is True
            acquired.set()
            release.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert acquired.wait(5)
        yield
    finally:
        release.set()
        thread.join(5)


def test_purge_deletes_the_outbox_and_security_audit_state_of_the_namespace(store):
    store.append_outbox(FOREIGN, ALPHA, OUTBOX_CHANNEL, OUTBOX_RECORD)
    store.append_outbox(FOREIGN, ALPHA, OUTBOX_CHANNEL, OUTBOX_RECORD)
    store.put_security_audit_state(FOREIGN, REPO_KEY, AUDIT_STATE)

    result = store.purge_namespace(FOREIGN)

    assert result['deleted']['outbox'] == 2
    assert result['deleted']['security_audit_state'] == 1
    assert store.list_outboxes(FOREIGN) == []
    assert store.get_security_audit_state(FOREIGN, REPO_KEY) is None


def test_purge_keeps_the_outbox_and_audit_state_of_the_default_namespace(store):
    store.append_outbox(DEFAULT_NAMESPACE, ALPHA, OUTBOX_CHANNEL, OUTBOX_RECORD)
    store.put_security_audit_state(DEFAULT_NAMESPACE, REPO_KEY, AUDIT_STATE)
    store.append_outbox(FOREIGN, ALPHA, OUTBOX_CHANNEL, OUTBOX_RECORD)

    store.purge_namespace(FOREIGN)

    assert store.list_outboxes(DEFAULT_NAMESPACE) == [(ALPHA, OUTBOX_CHANNEL)]
    assert store.get_security_audit_state(DEFAULT_NAMESPACE, REPO_KEY) == AUDIT_STATE


def test_purge_refused_while_a_plan_of_the_namespace_is_held_deletes_nothing(store):
    store.put_manifest(FOREIGN, ALPHA, MANIFEST)

    with _plan_held_by_another_thread(store, FOREIGN, ALPHA), pytest.raises(NamespaceBusyError):
        store.purge_namespace(FOREIGN)

    assert store.get_manifest(FOREIGN, ALPHA) == MANIFEST


def test_purge_stopped_by_a_held_later_plan_keeps_the_earlier_plan_purged(store):
    store.put_manifest(FOREIGN, ALPHA, MANIFEST)
    store.put_manifest(FOREIGN, BETA, MANIFEST)

    with _plan_held_by_another_thread(store, FOREIGN, BETA), pytest.raises(NamespaceBusyError):
        store.purge_namespace(FOREIGN)

    assert store.get_manifest(FOREIGN, ALPHA) is None
    assert store.get_manifest(FOREIGN, BETA) == MANIFEST


def test_repeat_purge_completes_what_a_held_plan_stopped(store):
    store.put_manifest(FOREIGN, ALPHA, MANIFEST)
    store.put_manifest(FOREIGN, BETA, MANIFEST)
    with _plan_held_by_another_thread(store, FOREIGN, BETA), pytest.raises(NamespaceBusyError):
        store.purge_namespace(FOREIGN)

    result = store.purge_namespace(FOREIGN)

    assert result['deleted']['manifest'] == 1
    assert store.list_plans(FOREIGN) == []
