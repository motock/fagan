"""A fake clock for tests that wait, shared by the ``approve_merge(wait=True)`` suites."""
import threading
import time


def install_fake_clock(monkeypatch):
    """Fake ``time.sleep`` and ``time.monotonic``; each sleep runs ``on_sleep`` and advances the clock.

    ``time`` is shared by the whole process, so the fakes serve only the thread
    that installs them. Any other thread, such as the plan lease renewer an
    earlier test started, keeps real time: it must not run ``on_sleep``, which
    would race with the test.
    """
    state = {"now": 1000.0, "sleeps": 0, "on_sleep": None}
    test_thread = threading.get_ident()
    real_monotonic, real_sleep = time.monotonic, time.sleep

    def _monotonic():
        return state["now"] if threading.get_ident() == test_thread else real_monotonic()

    def _sleep(seconds):
        if threading.get_ident() != test_thread:
            real_sleep(seconds)
            return
        state["sleeps"] += 1
        state["now"] += seconds
        if state["on_sleep"] is not None:
            state["on_sleep"]()

    monkeypatch.setattr("time.monotonic", _monotonic)
    monkeypatch.setattr("time.sleep", _sleep)
    return state
