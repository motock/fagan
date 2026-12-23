"""The instance heartbeat lease, and the judgement that another instance has died.

The store is an in-memory lease store with an injected wall clock, and the
grace clock is an injected monotonic clock, so every expiry is driven by
``advance`` and never by sleeping.
"""

import logging
import threading

import pytest

from pipeline import instance as instance_identity
from pipeline import instance_heartbeat as hb
from pipeline import leases
from pipeline.leases import InMemoryLeaseStore

THIS = "abc12345"
OTHER = "def67890"
TTL = 30
GRACE = 3 * TTL
START = 1000.0
ENV = hb.ENV_VAR


class FakeClock:
    def __init__(self, now: float = START) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _ConnectionRefusing(InMemoryLeaseStore):
    def acquire(self, name, owner, ttl_seconds):
        raise ConnectionError(f"refused {owner}")


class _FlakyStore(InMemoryLeaseStore):
    def __init__(self, clock: FakeClock) -> None:
        super().__init__(clock)
        self.read_raises = False

    def read(self, name):
        if self.read_raises:
            raise ConnectionError("read refused")
        return super().read(name)


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setattr(instance_identity, "instance_id", lambda: THIS)
    leases.reset_for_tests()
    hb.reset_for_tests()
    yield
    leases.reset_for_tests()
    hb.reset_for_tests()


def _store(shared: bool = True, clock: FakeClock | None = None) -> InMemoryLeaseStore:
    store = InMemoryLeaseStore(clock or FakeClock())
    store.shared = shared
    return store


def _watch(store, mono: FakeClock) -> hb.InstanceWatch:
    return hb.InstanceWatch(store, TTL, monotonic=mono)


def _mark_all(watch: hb.InstanceWatch, ids: list[str]) -> list[bool]:
    return list(map(watch.is_dead, ids))


# -- lease_name ---------------------------------------------------------------


def test_should_prefix_a_valid_instance_id() -> None:
    assert hb.lease_name("abc12345") == "instance/abc12345"


@pytest.mark.parametrize("value", ["", "abc1234", "ABC12345", "abc/12345"])
def test_should_refuse_an_invalid_instance_id_naming_the_parameter(value: str) -> None:
    with pytest.raises(ValueError, match="instance"):
        hb.lease_name(value)


def test_should_not_echo_the_refused_instance_id() -> None:
    with pytest.raises(ValueError) as excinfo:
        hb.lease_name("BAD/Value")
    assert "BAD/Value" not in str(excinfo.value)


# -- ttl_from_env -------------------------------------------------------------


def test_should_default_the_ttl_to_thirty_seconds() -> None:
    assert hb.ttl_from_env() == 30


@pytest.mark.parametrize("raw, expected", [("10", 10), ("300", 300)])
def test_should_accept_the_bounds_of_the_ttl(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: int
) -> None:
    monkeypatch.setenv(ENV, raw)
    assert hb.ttl_from_env() == expected


@pytest.mark.parametrize("raw", ["9", "301", "", "ten"])
def test_should_refuse_a_ttl_outside_the_bounds_naming_the_variable(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv(ENV, raw)
    with pytest.raises(ValueError) as excinfo:
        hb.ttl_from_env()
    message = str(excinfo.value)
    assert ENV in message
    assert "10" in message and "300" in message


# -- InstanceHeartbeat.beat ---------------------------------------------------


def test_should_acquire_the_lease_on_the_first_beat() -> None:
    store = _store()
    beat = hb.InstanceHeartbeat(store, THIS, "host-a:1", TTL, monotonic=FakeClock())
    assert beat.beat() is True
    assert store.read(hb.lease_name(THIS)).owner == "host-a:1"


def test_should_move_the_expiry_forward_on_a_second_beat() -> None:
    clock = FakeClock()
    store = _store(clock=clock)
    beat = hb.InstanceHeartbeat(store, THIS, "host-a:1", TTL, monotonic=FakeClock())
    beat.beat()
    first_expiry = store.read(hb.lease_name(THIS)).expires_at
    clock.advance(10)
    beat.beat()
    assert store.read(hb.lease_name(THIS)).expires_at > first_expiry


def test_should_hold_for_exactly_one_of_two_heartbeats_of_one_instance() -> None:
    store = _store()
    first = hb.InstanceHeartbeat(store, THIS, "host-a:1", TTL, monotonic=FakeClock())
    second = hb.InstanceHeartbeat(store, THIS, "host-b:2", TTL, monotonic=FakeClock())
    assert first.beat() is True
    assert second.beat() is False


def test_should_let_the_other_heartbeat_take_over_after_the_holder_stops() -> None:
    clock = FakeClock()
    store = _store(clock=clock)
    holder = hb.InstanceHeartbeat(store, THIS, "host-a:1", TTL, monotonic=FakeClock())
    other = hb.InstanceHeartbeat(store, THIS, "host-b:2", TTL, monotonic=FakeClock())
    holder.beat()
    clock.advance(TTL)
    assert other.beat() is True


def test_should_return_false_when_acquire_raises() -> None:
    beat = hb.InstanceHeartbeat(
        _ConnectionRefusing(FakeClock()), THIS, "host-a:1", TTL, monotonic=FakeClock()
    )
    assert beat.beat() is False


def test_should_log_one_warning_when_acquire_raises(caplog: pytest.LogCaptureFixture) -> None:
    beat = hb.InstanceHeartbeat(
        _ConnectionRefusing(FakeClock()), THIS, "host-a:1", TTL, monotonic=FakeClock()
    )
    with caplog.at_level("WARNING", logger="pipeline.instance_heartbeat"):
        beat.beat()
    assert [record.levelname for record in caplog.records] == ["WARNING"]


def test_should_log_the_operation_and_exception_type_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    beat = hb.InstanceHeartbeat(
        _ConnectionRefusing(FakeClock()), THIS, "owner-secret-1", TTL, monotonic=FakeClock()
    )
    with caplog.at_level("WARNING", logger="pipeline.instance_heartbeat"):
        beat.beat()
    record = caplog.records[0]
    assert record.operation == "acquire"
    assert record.exception_type == "ConnectionError"
    assert "owner-secret-1" not in caplog.text


def test_should_start_the_heartbeat_thread_with_the_lease_taken_at_once() -> None:
    store = _store()
    beat = hb.InstanceHeartbeat(store, THIS, "host-a:1", TTL, monotonic=FakeClock())
    stop = threading.Event()
    thread = beat.start(stop)
    stop.set()
    thread.join(5)
    assert thread.name == "instance-heartbeat"
    assert store.read(hb.lease_name(THIS)).owner == "host-a:1"


def test_should_leave_the_lease_in_place_when_the_heartbeat_stops() -> None:
    store = _store()
    beat = hb.InstanceHeartbeat(store, THIS, "host-a:1", TTL, monotonic=FakeClock())
    stop = threading.Event()
    thread = beat.start(stop)
    stop.set()
    thread.join(5)
    assert store.read(hb.lease_name(THIS)) is not None


# -- InstanceWatch.is_dead ----------------------------------------------------


def test_should_not_judge_this_instance_dead_after_the_grace() -> None:
    mono = FakeClock()
    watch = _watch(_store(), mono)
    watch.is_dead(THIS)
    mono.advance(GRACE)
    assert watch.is_dead(THIS) is False


@pytest.mark.parametrize("value", [None, "", 123, "BAD/ID", "short"])
def test_should_not_judge_an_invalid_instance_dead(value: object) -> None:
    mono = FakeClock()
    watch = _watch(_store(), mono)
    mono.advance(GRACE)
    assert watch.is_dead(value) is False


def test_should_not_judge_dead_on_a_store_that_is_not_shared() -> None:
    mono = FakeClock()
    watch = _watch(_store(shared=False), mono)
    watch.is_dead(OTHER)
    mono.advance(GRACE)
    assert watch.is_dead(OTHER) is False


def test_should_return_false_on_the_first_absent_read() -> None:
    watch = _watch(_store(), FakeClock())
    assert watch.is_dead(OTHER) is False


def test_should_return_false_just_before_the_grace() -> None:
    mono = FakeClock()
    watch = _watch(_store(), mono)
    watch.is_dead(OTHER)
    mono.advance(GRACE - 0.5)
    assert watch.is_dead(OTHER) is False


def test_should_return_true_at_the_grace() -> None:
    mono = FakeClock()
    watch = _watch(_store(), mono)
    watch.is_dead(OTHER)
    mono.advance(GRACE)
    assert watch.is_dead(OTHER) is True


def test_should_restart_the_grace_after_a_present_read() -> None:
    store_clock = FakeClock()
    store = _store(clock=store_clock)
    mono = FakeClock()
    watch = _watch(store, mono)
    watch.is_dead(OTHER)
    mono.advance(60)
    lease = store.acquire(hb.lease_name(OTHER), "host-c:3", 1000)
    assert watch.is_dead(OTHER) is False
    store.release(lease)
    mono.advance(40)
    assert watch.is_dead(OTHER) is False


def test_should_return_false_when_the_read_raises() -> None:
    store = _FlakyStore(FakeClock())
    store.shared = True
    watch = _watch(store, FakeClock())
    store.read_raises = True
    assert watch.is_dead(OTHER) is False


def test_should_restart_the_grace_after_a_raising_read() -> None:
    store = _FlakyStore(FakeClock())
    store.shared = True
    mono = FakeClock()
    watch = _watch(store, mono)
    watch.is_dead(OTHER)
    mono.advance(50)
    store.read_raises = True
    watch.is_dead(OTHER)
    store.read_raises = False
    mono.advance(40)
    assert watch.is_dead(OTHER) is False


def test_should_evict_the_oldest_absent_mark_beyond_1024_instances() -> None:
    mono = FakeClock()
    watch = _watch(_store(), mono)
    ids = [f"node-{n:05d}" for n in range(1025)]
    _mark_all(watch, ids)
    mono.advance(GRACE)
    assert watch.is_dead(ids[-1]) is True
    assert watch.is_dead(ids[0]) is False


# -- module functions ---------------------------------------------------------


def test_should_return_no_heartbeat_on_a_store_that_is_not_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(leases, "lease_store", lambda: _store(shared=False))
    assert hb.heartbeat() is None


def test_should_build_the_heartbeat_once_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leases, "lease_store", lambda: _store())
    assert hb.heartbeat() is hb.heartbeat()


def test_should_rebuild_the_watch_after_reset_for_tests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(leases, "lease_store", lambda: _store())
    first = hb.watch()
    hb.reset_for_tests()
    assert hb.watch() is not first


# -- InstanceWatch dead-judgement log -------------------------------------------

DEAD_MESSAGE = "instance judged dead; its recorded processes are treated as gone"


def _dead_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == DEAD_MESSAGE]


def _judge_dead_after_grace(watch: hb.InstanceWatch, mono: FakeClock, instance: str) -> bool:
    watch.is_dead(instance)
    mono.advance(GRACE)
    return watch.is_dead(instance)


def test_should_log_one_warning_when_the_judgement_first_turns_true(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mono = FakeClock()
    watch = _watch(_store(), mono)

    with caplog.at_level(logging.WARNING, logger="pipeline.instance_heartbeat"):
        assert _judge_dead_after_grace(watch, mono, OTHER) is True

    warnings = _dead_warnings(caplog)
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert warnings[0].__dict__["instance"] == OTHER


def test_should_not_log_again_while_the_judgement_stays_true(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mono = FakeClock()
    watch = _watch(_store(), mono)

    with caplog.at_level(logging.WARNING, logger="pipeline.instance_heartbeat"):
        _judge_dead_after_grace(watch, mono, OTHER)
        assert watch.is_dead(OTHER) is True
        assert watch.is_dead(OTHER) is True

    assert len(_dead_warnings(caplog)) == 1


def test_should_log_again_only_after_the_lease_reappears_and_the_grace_passes_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store_clock = FakeClock()
    store = _store(clock=store_clock)
    mono = FakeClock()
    watch = _watch(store, mono)

    with caplog.at_level(logging.WARNING, logger="pipeline.instance_heartbeat"):
        assert _judge_dead_after_grace(watch, mono, OTHER) is True
        lease = store.acquire(hb.lease_name(OTHER), "host-c:3", 1000)
        assert watch.is_dead(OTHER) is False
        store.release(lease)
        assert _judge_dead_after_grace(watch, mono, OTHER) is True

    assert len(_dead_warnings(caplog)) == 2


def test_should_keep_the_owner_string_and_store_detail_out_of_the_dead_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store_clock = FakeClock()
    store = _store(clock=store_clock)
    mono = FakeClock()
    watch = _watch(store, mono)
    lease = store.acquire(hb.lease_name(OTHER), "host-c:3", 1000)
    watch.is_dead(OTHER)
    store.release(lease)

    with caplog.at_level(logging.WARNING, logger="pipeline.instance_heartbeat"):
        assert _judge_dead_after_grace(watch, mono, OTHER) is True

    [warning] = _dead_warnings(caplog)
    assert "host-c" not in warning.getMessage()
    assert "host-c" not in str(warning.__dict__)


def test_should_log_again_for_an_instance_whose_dead_mark_was_evicted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mono = FakeClock()
    watch = _watch(_store(), mono)
    ids = [f"node-{n:05d}" for n in range(hb.MAX_TRACKED_ABSENCES + 1)]

    with caplog.at_level(logging.WARNING, logger="pipeline.instance_heartbeat"):
        for instance_id in ids:
            assert _judge_dead_after_grace(watch, mono, instance_id) is True
        assert _judge_dead_after_grace(watch, mono, ids[0]) is True
        assert _judge_dead_after_grace(watch, mono, ids[-1]) is True

    logged = [r.__dict__["instance"] for r in _dead_warnings(caplog)]
    assert logged.count(ids[0]) == 2
    assert logged.count(ids[-1]) == 1
