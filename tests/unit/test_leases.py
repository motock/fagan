"""Tests for the lease store seam in ``pipeline/leases.py``.

The file store is exercised against a real directory. ``lease_store()`` is
pointed at a temporary host state root by replacing ``build_host_state`` in
``pipeline.leases``; plugins are small modules written to a temporary directory
and named through ``PIPELINE_LEASE_STORE_PLUGIN``.
"""

import os
import stat
import threading
from pathlib import Path

import pytest

from pipeline import leases
from pipeline.host_state import FileHostState
from pipeline.leases import FileLeaseStore, InMemoryLeaseStore, Lease, LeaseError

PLUGIN_ENV = "PIPELINE_LEASE_STORE_PLUGIN"
ALLOWLIST_ENV = "PIPELINE_PLUGIN_MODULES"
START = 1000.0
TTL = 60.0
LEASE_FILE = ".leases.json"


class ManualClock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch, tmp_path):
    leases.reset_for_tests()
    monkeypatch.delenv(PLUGIN_ENV, raising=False)
    monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
    monkeypatch.setattr(leases, "build_host_state", lambda: FileHostState(tmp_path))
    yield
    leases.reset_for_tests()


def _write_plugin(tmp_path: Path, module: str, body: str, monkeypatch) -> str:
    (tmp_path / f"{module}.py").write_text(body, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv(ALLOWLIST_ENV, module)
    return f"{module}:build"


GOOD_PLUGIN = """\
from pipeline.leases import InMemoryLeaseStore


class Store(InMemoryLeaseStore):
    shared = True


def build():
    return Store()
"""


# -- file store ---------------------------------------------------------------


def test_file_store_keeps_a_lease_across_two_instances(tmp_path):
    clock = ManualClock()
    first = FileLeaseStore(tmp_path, clock=clock)
    second = FileLeaseStore(tmp_path, clock=clock)
    lease = first.acquire("job", "alice", TTL)
    assert second.read("job") == lease
    assert second.acquire("job", "bob", TTL) is None


def test_file_store_writes_the_lease_file_with_mode_0600(tmp_path):
    FileLeaseStore(tmp_path, clock=ManualClock()).acquire("job", "alice", TTL)
    mode = stat.S_IMODE(os.stat(tmp_path / LEASE_FILE).st_mode)
    assert mode == 0o600


@pytest.mark.parametrize("content", [b"{not json", b"[]", b'{"names": 3}'])
def test_file_store_refuses_a_malformed_file_on_every_operation(tmp_path, content):
    (tmp_path / LEASE_FILE).write_bytes(content)
    store = FileLeaseStore(tmp_path, clock=ManualClock())
    lease = Lease(name="job", owner="alice", token=1, expires_at=START + TTL)
    with pytest.raises(LeaseError):
        store.acquire("job", "alice", TTL)
    with pytest.raises(LeaseError):
        store.renew(lease, TTL)
    with pytest.raises(LeaseError):
        store.release(lease)
    with pytest.raises(LeaseError):
        store.read("job")


def test_file_store_racing_acquire_grants_exactly_one_lease(tmp_path):
    store = FileLeaseStore(tmp_path, clock=ManualClock())
    contenders = 8
    barrier = threading.Barrier(contenders)
    results: list[Lease | None] = [None] * contenders

    def race(index: int) -> None:
        barrier.wait(timeout=10)
        results[index] = store.acquire("job", f"owner{index}", TTL)

    threads = [threading.Thread(target=race, args=(i,)) for i in range(contenders)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    granted = [lease for lease in results if lease is not None]
    assert len(granted) == 1
    assert granted[0].token == 1


# -- lease_store() selection --------------------------------------------------


def test_lease_store_is_the_file_store_in_the_host_state_root_when_unset(tmp_path):
    store = leases.lease_store()
    assert isinstance(store, FileLeaseStore)
    store.acquire("job", "alice", TTL)
    assert (tmp_path / LEASE_FILE).exists()


def test_lease_store_is_cached(tmp_path):
    assert leases.lease_store() is leases.lease_store()


def test_lease_store_refuses_a_plugin_missing_renew(tmp_path, monkeypatch):
    spec = _write_plugin(
        tmp_path,
        "lease_plugin_no_renew",
        "class Store:\n"
        "    shared = False\n"
        "    def acquire(self, *a): ...\n"
        "    def release(self, *a): ...\n"
        "    def read(self, *a): ...\n"
        "def build():\n"
        "    return Store()\n",
        monkeypatch,
    )
    monkeypatch.setenv(PLUGIN_ENV, spec)
    with pytest.raises(LeaseError) as raised:
        leases.lease_store()
    assert "renew" in str(raised.value)
    assert spec not in str(raised.value)


def test_lease_store_refuses_a_plugin_whose_shared_is_not_a_bool(tmp_path, monkeypatch):
    spec = _write_plugin(
        tmp_path,
        "lease_plugin_shared_str",
        GOOD_PLUGIN.replace("shared = True", 'shared = "yes"'),
        monkeypatch,
    )
    monkeypatch.setenv(PLUGIN_ENV, spec)
    with pytest.raises(LeaseError) as raised:
        leases.lease_store()
    assert spec not in str(raised.value)


def test_lease_store_refuses_a_factory_that_raises_by_error_type_only(tmp_path, monkeypatch):
    spec = _write_plugin(
        tmp_path,
        "lease_plugin_raises",
        "def build():\n"
        "    raise RuntimeError('db-password-hunter2')\n",
        monkeypatch,
    )
    monkeypatch.setenv(PLUGIN_ENV, spec)
    with pytest.raises(LeaseError) as raised:
        leases.lease_store()
    assert "RuntimeError" in str(raised.value)
    assert "hunter2" not in str(raised.value)
    assert spec not in str(raised.value)


def test_lease_store_refuses_a_plugin_outside_the_module_allowlist(tmp_path, monkeypatch):
    spec = _write_plugin(tmp_path, "lease_plugin_allowed_elsewhere", GOOD_PLUGIN, monkeypatch)
    monkeypatch.setenv(ALLOWLIST_ENV, "some_other_package")
    monkeypatch.setenv(PLUGIN_ENV, spec)
    with pytest.raises(LeaseError) as raised:
        leases.lease_store()
    assert spec not in str(raised.value)


def test_lease_store_accepts_a_conforming_plugin(tmp_path, monkeypatch):
    spec = _write_plugin(tmp_path, "lease_plugin_good", GOOD_PLUGIN, monkeypatch)
    monkeypatch.setenv(PLUGIN_ENV, spec)
    store = leases.lease_store()
    assert store.shared is True
    assert store.acquire("job", "alice", TTL).token == 1


# -- validation of the value --------------------------------------------------


def test_validate_name_refuses_an_invalid_name():
    with pytest.raises(LeaseError):
        leases.validate_name("Bad Name")


def test_in_memory_store_defaults_to_not_shared():
    assert InMemoryLeaseStore(clock=ManualClock()).shared is False
    assert FileLeaseStore(Path("/unused"), clock=ManualClock()).shared is False
