"""A recorded pid of a dead instance counts as gone; every doubt keeps it ELSEWHERE.

The lease store and the instance watch are stubbed at their boundaries. The
end-to-end test builds a real ``InstanceWatch`` over an in-memory store and
drives its grace with a fake monotonic clock, so nothing sleeps.
"""

import pytest

from pipeline import instance, instance_heartbeat, leases, process_liveness
from pipeline.leases import InMemoryLeaseStore
from pipeline.process_liveness import Owner

THIS = "abc12345"
OTHER = "def67890"
TTL = 30
GRACE = 3 * TTL
PID = 4242


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _Store:
    def __init__(self, shared: bool) -> None:
        self.shared = shared


class _Watch:
    """Stands in for ``InstanceWatch``; answers ``is_dead`` as configured."""

    def __init__(
        self, answer: object = False, raises: BaseException | None = None
    ) -> None:
        self.answer = answer
        self.raises = raises
        self.asked: list[object] = []

    def is_dead(self, instance_id: object) -> object:
        self.asked.append(instance_id)
        if self.raises is not None:
            raise self.raises
        return self.answer


class _Probe:
    """Records every local liveness probe so a test can prove none ran."""

    def __init__(self, answer: bool = True) -> None:
        self.answer = answer
        self.calls: list[object] = []

    def __call__(self, pid: object) -> bool:
        self.calls.append(pid)
        return self.answer


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(instance.ENV_VAR, raising=False)
    monkeypatch.setattr(instance, "instance_id", lambda: THIS)
    leases.reset_for_tests()
    instance_heartbeat.reset_for_tests()
    yield
    leases.reset_for_tests()
    instance_heartbeat.reset_for_tests()


def _use_store(monkeypatch: pytest.MonkeyPatch, store: object) -> None:
    monkeypatch.setattr(leases, "lease_store", lambda: store)


def _use_watch(monkeypatch: pytest.MonkeyPatch, watch: _Watch) -> list[int]:
    built: list[int] = []

    def _watch() -> _Watch:
        built.append(1)
        return watch

    monkeypatch.setattr(instance_heartbeat, "watch", _watch)
    return built


def _no_local_probe(monkeypatch: pytest.MonkeyPatch) -> _Probe:
    probe = _Probe()
    monkeypatch.setattr(process_liveness, "pid_is_running", probe)
    return probe


# -- a dead instance's pid is gone --------------------------------------------


def test_should_report_gone_for_a_dead_instance_on_a_shared_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_store(monkeypatch, _Store(shared=True))
    _use_watch(monkeypatch, _Watch(answer=True))
    probe = _no_local_probe(monkeypatch)

    assert process_liveness.owner_state(PID, OTHER) is Owner.GONE
    assert probe.calls == []


def test_should_report_no_running_process_for_a_dead_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_store(monkeypatch, _Store(shared=True))
    _use_watch(monkeypatch, _Watch(answer=True))
    probe = _no_local_probe(monkeypatch)

    assert process_liveness.is_running_for(PID, OTHER, probe) is False
    assert probe.calls == []


def test_should_not_allow_signalling_a_dead_instances_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_store(monkeypatch, _Store(shared=True))
    _use_watch(monkeypatch, _Watch(answer=True))

    assert process_liveness.owner_state(PID, OTHER) is Owner.GONE
    assert process_liveness.may_signal(OTHER) is False


# -- every other answer stays ELSEWHERE ---------------------------------------


def test_should_report_elsewhere_when_the_watch_does_not_judge_the_instance_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_store(monkeypatch, _Store(shared=True))
    _use_watch(monkeypatch, _Watch(answer=False))

    assert process_liveness.owner_state(PID, OTHER) is Owner.ELSEWHERE


def test_should_report_elsewhere_when_is_dead_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_store(monkeypatch, _Store(shared=True))
    _use_watch(monkeypatch, _Watch(raises=ConnectionError("refused")))

    assert process_liveness.owner_state(PID, OTHER) is Owner.ELSEWHERE


def test_should_report_elsewhere_when_the_watch_cannot_be_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_store(monkeypatch, _Store(shared=True))

    def _broken() -> None:
        raise ValueError("TTL refused")

    monkeypatch.setattr(instance_heartbeat, "watch", _broken)

    assert process_liveness.owner_state(PID, OTHER) is Owner.ELSEWHERE


@pytest.mark.parametrize("answer", [1, "yes", None, object()])
def test_should_report_elsewhere_when_is_dead_answers_a_non_bool(
    monkeypatch: pytest.MonkeyPatch, answer: object
) -> None:
    _use_store(monkeypatch, _Store(shared=True))
    _use_watch(monkeypatch, _Watch(answer=answer))

    assert process_liveness.owner_state(PID, OTHER) is Owner.ELSEWHERE


def test_should_report_elsewhere_for_a_non_string_instance_on_a_shared_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock()
    store = InMemoryLeaseStore(clock)
    store.shared = True
    real_watch = instance_heartbeat.InstanceWatch(store, TTL, monotonic=clock)
    _use_store(monkeypatch, store)
    _use_watch(monkeypatch, real_watch)

    assert process_liveness.owner_state(PID, 42) is Owner.ELSEWHERE


# -- the watch is consulted only for another instance on a shared store -------


def test_should_report_gone_without_consulting_the_watch_when_the_store_is_not_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_store(monkeypatch, _Store(shared=False))
    watch = _Watch(answer=True)
    built = _use_watch(monkeypatch, watch)

    assert process_liveness.owner_state(PID, OTHER) is Owner.GONE
    assert built == []
    assert watch.asked == []


def test_should_report_elsewhere_without_consulting_the_watch_when_the_store_cannot_be_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _broken() -> None:
        raise leases.LeaseError("lease store cannot be built")

    monkeypatch.setattr(leases, "lease_store", _broken)
    watch = _Watch(answer=True)
    built = _use_watch(monkeypatch, watch)

    assert process_liveness.owner_state(PID, OTHER) is Owner.ELSEWHERE
    assert built == []
    assert watch.asked == []


@pytest.mark.parametrize("instance_value", [THIS, None, ""])
def test_should_probe_locally_and_not_consult_the_watch_for_this_or_unset_instance(
    monkeypatch: pytest.MonkeyPatch, instance_value: object
) -> None:
    _use_store(monkeypatch, _Store(shared=True))
    watch = _Watch(answer=True)
    built = _use_watch(monkeypatch, watch)
    probe = _no_local_probe(monkeypatch)

    assert process_liveness.owner_state(PID, instance_value) is Owner.RUNNING
    assert probe.calls == [PID]
    assert built == []
    assert watch.asked == []


def test_should_leave_may_signal_unchanged_for_this_instance_with_a_dead_watch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_store(monkeypatch, _Store(shared=True))
    _use_watch(monkeypatch, _Watch(answer=True))

    assert process_liveness.may_signal(THIS) is True
    assert process_liveness.may_signal(None) is True


# -- end to end over a real InstanceWatch -------------------------------------


def test_should_report_gone_only_after_the_grace_of_an_absent_lease_and_elsewhere_once_it_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wall = FakeClock()
    mono = FakeClock()
    store = InMemoryLeaseStore(wall)
    store.shared = True
    watch = instance_heartbeat.InstanceWatch(store, TTL, monotonic=mono)
    _use_store(monkeypatch, store)
    _use_watch(monkeypatch, watch)

    assert process_liveness.owner_state(PID, OTHER) is Owner.ELSEWHERE
    mono.advance(GRACE - 1)
    assert process_liveness.owner_state(PID, OTHER) is Owner.ELSEWHERE
    mono.advance(1)
    assert process_liveness.owner_state(PID, OTHER) is Owner.GONE

    store.acquire(instance_heartbeat.lease_name(OTHER), "host-c:3", TTL)
    assert process_liveness.owner_state(PID, OTHER) is Owner.ELSEWHERE
