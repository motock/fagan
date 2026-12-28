"""The shared fake clock serves the test's own thread and no other."""
import threading
import time

import pytest

from tests.unit._fake_clock import install_fake_clock


@pytest.fixture
def clock(monkeypatch):
    return install_fake_clock(monkeypatch)


def _in_another_thread(call):
    results = []
    thread = threading.Thread(target=lambda: results.append(call()))
    thread.start()
    thread.join(timeout=10)
    assert results, "the other thread did not finish"
    return results[0]


def test_should_advance_the_clock_without_waiting_when_the_test_sleeps(clock):
    time.sleep(3600)

    assert time.monotonic() == 4600.0
    assert clock["sleeps"] == 1


def test_should_run_the_hook_when_the_test_sleeps(clock):
    calls = []
    clock["on_sleep"] = lambda: calls.append(threading.get_ident())

    time.sleep(1)

    assert calls == [threading.get_ident()]


def test_should_not_run_the_hook_when_another_thread_sleeps(clock):
    calls = []
    clock["on_sleep"] = lambda: calls.append(threading.get_ident())

    _in_another_thread(lambda: time.sleep(0.001))

    assert calls == []


def test_should_not_advance_the_clock_when_another_thread_sleeps(clock):
    _in_another_thread(lambda: time.sleep(0.001))

    assert clock["now"] == 1000.0
    assert clock["sleeps"] == 0


def test_should_give_another_thread_the_real_time(clock):
    clock["now"] = -1.0

    assert _in_another_thread(time.monotonic) >= 0
