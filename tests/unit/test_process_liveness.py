"""One liveness helper for work whose pid is recorded beside an instance id."""

import os
import subprocess
import sys

import pytest

from pipeline import instance, leases, process_liveness
from pipeline.process_liveness import Owner


class _Store:
    def __init__(self, shared: bool) -> None:
        self.shared = shared


def _reaped_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


@pytest.fixture(autouse=True)
def _fresh_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(instance.ENV_VAR, raising=False)
    instance.reset_for_tests()
    yield
    instance.reset_for_tests()


def test_should_report_own_pid_as_running() -> None:
    assert process_liveness.pid_is_running(os.getpid()) is True


def test_should_report_reaped_child_as_not_running() -> None:
    assert process_liveness.pid_is_running(_reaped_pid()) is False


def test_should_report_unreaped_zombie_child_as_not_running() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    # WNOWAIT waits for the exit without reaping, so the child stays a zombie.
    os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
    try:
        assert process_liveness.pid_is_running(proc.pid) is False
    finally:
        proc.wait()


def test_should_report_none_as_not_running() -> None:
    assert process_liveness.pid_is_running(None) is False


def test_should_report_zero_as_not_running() -> None:
    assert process_liveness.pid_is_running(0) is False


def test_should_report_negative_pid_as_not_running() -> None:
    assert process_liveness.pid_is_running(-1) is False


def test_should_report_bool_true_as_not_running() -> None:
    assert process_liveness.pid_is_running(True) is False


def test_should_report_a_string_pid_as_not_running() -> None:
    assert process_liveness.pid_is_running(str(os.getpid())) is False


def test_should_report_an_out_of_range_pid_as_not_running() -> None:
    assert process_liveness.pid_is_running(2**40) is False


def test_should_report_running_when_the_probe_raises_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def denied(pid: int, sig: int) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(process_liveness.os, "kill", denied)
    assert process_liveness.pid_is_running(_reaped_pid()) is True


def test_should_report_running_when_the_probe_raises_another_os_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing(pid: int, sig: int) -> None:
        raise OSError("probe failed")

    monkeypatch.setattr(process_liveness.os, "kill", failing)
    assert process_liveness.pid_is_running(_reaped_pid()) is True


def test_should_report_running_for_own_pid_on_owner_state_with_no_instance() -> None:
    assert process_liveness.owner_state(os.getpid(), None) is Owner.RUNNING


def test_should_report_gone_for_reaped_pid_with_no_instance() -> None:
    assert process_liveness.owner_state(_reaped_pid(), None) is Owner.GONE


def test_should_treat_empty_instance_as_unset() -> None:
    assert process_liveness.owner_state(os.getpid(), "") is Owner.RUNNING


def test_should_report_running_for_own_pid_with_this_instance() -> None:
    assert (
        process_liveness.owner_state(os.getpid(), instance.instance_id())
        is Owner.RUNNING
    )


def test_should_report_gone_for_reaped_pid_with_this_instance() -> None:
    assert (
        process_liveness.owner_state(_reaped_pid(), instance.instance_id())
        is Owner.GONE
    )


def test_should_report_gone_for_another_instance_when_store_is_not_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(leases, "lease_store", lambda: _Store(shared=False))
    assert process_liveness.owner_state(os.getpid(), "ffffffffffffffff") is Owner.GONE


def test_should_report_elsewhere_for_another_instance_when_store_is_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(leases, "lease_store", lambda: _Store(shared=True))
    assert (
        process_liveness.owner_state(_reaped_pid(), "ffffffffffffffff")
        is Owner.ELSEWHERE
    )


def test_should_report_elsewhere_when_the_lease_store_cannot_be_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken() -> None:
        raise leases.LeaseError("lease store cannot be built")

    monkeypatch.setattr(leases, "lease_store", broken)
    assert (
        process_liveness.owner_state(_reaped_pid(), "ffffffffffffffff")
        is Owner.ELSEWHERE
    )


def test_should_treat_a_non_string_instance_as_another_instance_when_not_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(leases, "lease_store", lambda: _Store(shared=False))
    assert process_liveness.owner_state(os.getpid(), 42) is Owner.GONE


def test_should_treat_a_non_string_instance_as_another_instance_when_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(leases, "lease_store", lambda: _Store(shared=True))
    assert process_liveness.owner_state(os.getpid(), 42) is Owner.ELSEWHERE


def test_should_allow_signalling_when_instance_is_none() -> None:
    assert process_liveness.may_signal(None) is True


def test_should_allow_signalling_when_instance_is_empty() -> None:
    assert process_liveness.may_signal("") is True


def test_should_allow_signalling_when_instance_is_this_instance() -> None:
    assert process_liveness.may_signal(instance.instance_id()) is True


def test_should_refuse_signalling_when_instance_is_another_instance() -> None:
    assert process_liveness.may_signal("ffffffffffffffff") is False


def test_should_refuse_signalling_when_instance_is_not_a_string() -> None:
    assert process_liveness.may_signal(42) is False
