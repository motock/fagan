"""Job, grade, test-author and dispatch-lease pids are judged by instance and pid.

A record this instance wrote, or one with no instance, is probed locally as
before. A record from another instance is never probed locally and never
signalled: it counts as running while the lease store is shared, and as gone
when it is not. Every site below gets the same matrix.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import (
    concurrency,
    detached_grade,
    dispatch_lease,
    leases,
    merge_reverify,
    review_job,
    test_author,
)
from pipeline import instance as instance_identity

THIS = instance_identity.instance_id()
OTHER = "other-instance-0001"
TIMEOUT_S = 60.0


@pytest.fixture
def sent_signals(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, int]]:
    """Record every non-probe signal. Probes (signal 0) still reach the real OS."""
    sent: list[tuple[str, int, int]] = []
    real_kill = os.kill

    def kill(pid: int, sig: int) -> None:
        if sig == 0:
            real_kill(pid, sig)
            return
        sent.append(("kill", pid, sig))

    def killpg(pgid: int, sig: int) -> None:
        sent.append(("killpg", pgid, sig))

    monkeypatch.setattr(os, "kill", kill)
    monkeypatch.setattr(os, "killpg", killpg)
    return sent


@pytest.fixture
def waitpid_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record every os.waitpid call, passing it through to the real OS."""
    calls: list[int] = []
    real_waitpid = os.waitpid

    def waitpid(pid: int, options: int) -> tuple[int, int]:
        calls.append(pid)
        return real_waitpid(pid, options)

    monkeypatch.setattr(os, "waitpid", waitpid)
    return calls


def _store_is_shared(monkeypatch: pytest.MonkeyPatch, shared: bool) -> None:
    monkeypatch.setattr(leases, "lease_store", lambda: SimpleNamespace(shared=shared))


@contextmanager
def _reaped_pid() -> Iterator[int]:
    """A pid whose process has exited and been reaped: the pid names nothing."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    yield proc.pid


@contextmanager
def _zombie_pid() -> Iterator[int]:
    """A pid whose process has exited but is not yet reaped (state Z)."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
    try:
        yield proc.pid
    finally:
        proc.wait()


def _started_ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat()


# -- detached grade: live_grade_count ------------


@pytest.mark.parametrize(
    ("instance", "shared", "expected"),
    [
        (THIS, None, 1),
        (None, None, 1),
        (OTHER, True, 1),
        (OTHER, False, 0),
    ],
    ids=["this-instance", "no-instance", "other-shared", "other-not-shared"],
)
def test_live_grade_count_counts_a_grade_by_instance(
    monkeypatch: pytest.MonkeyPatch, instance: str | None, shared: bool | None, expected: int
) -> None:
    if shared is not None:
        _store_is_shared(monkeypatch, shared)
    # Use this test process's pid, alive locally. The OTHER rows must not care.
    manifests = {"other-plan": {"stories": {"s": {
        "grading_pid": os.getpid(), "grading_instance": instance,
    }}}}
    monkeypatch.setattr(detached_grade.bound_records, "get_manifests", lambda _store: manifests)
    monkeypatch.setattr(detached_grade, "_is_pid_alive", lambda pid: pid == os.getpid())
    assert detached_grade.live_grade_count() == expected


def test_live_grade_count_counts_a_live_grade_of_another_instance_when_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store_is_shared(monkeypatch, shared=True)
    with _reaped_pid() as pid:
        manifests = {"other-plan": {"stories": {"s": {
            "grading_pid": pid, "grading_instance": OTHER,
        }}}}
        monkeypatch.setattr(detached_grade.bound_records, "get_manifests", lambda _store: manifests)
        assert detached_grade.live_grade_count() == 1


# -- merge re-verify and review job: collect and cancel ---------------------

JOBS = [
    pytest.param(
        merge_reverify.collect_merge_reverify, merge_reverify.cancel_merge_reverify,
        id="merge_reverify",
    ),
    pytest.param(review_job.collect_review_job, review_job.cancel_review_job, id="review_job"),
]


def _job(pid: int, instance: str | None, hours: float = 0.0) -> dict:
    job = {"pid": pid, "started_at": _started_ago(hours), "log_path": "", "result_path": None}
    if instance is not None:
        job["instance"] = instance
    return job


@pytest.mark.parametrize(("collect", "_cancel"), JOBS)
def test_job_collect_signals_an_over_budget_job_of_this_instance(
    collect, _cancel, sent_signals: list
) -> None:
    outcome = collect(_job(os.getpid(), THIS, hours=1), TIMEOUT_S)
    assert outcome is not None and outcome["timed_out"] is True
    assert sent_signals == [("killpg", os.getpid(), signal.SIGTERM)]


@pytest.mark.parametrize(("collect", "_cancel"), JOBS)
def test_job_collect_keeps_waiting_within_budget_without_signalling(
    collect, _cancel, sent_signals: list
) -> None:
    assert collect(_job(os.getpid(), THIS, hours=0), TIMEOUT_S) is None
    assert sent_signals == []


@pytest.mark.parametrize(("collect", "_cancel"), JOBS)
def test_job_collect_times_out_another_instance_job_without_signalling_when_shared(
    collect, _cancel, monkeypatch: pytest.MonkeyPatch, sent_signals: list
) -> None:
    _store_is_shared(monkeypatch, shared=True)
    with _reaped_pid() as pid:
        outcome = collect(_job(pid, OTHER, hours=1), TIMEOUT_S)
    assert outcome is not None and outcome["timed_out"] is True
    assert sent_signals == []


@pytest.mark.parametrize(("collect", "_cancel"), JOBS)
def test_job_collect_keeps_waiting_on_another_instance_within_budget_when_shared(
    collect, _cancel, monkeypatch: pytest.MonkeyPatch, sent_signals: list
) -> None:
    _store_is_shared(monkeypatch, shared=True)
    with _reaped_pid() as pid:
        assert collect(_job(pid, OTHER, hours=0), TIMEOUT_S) is None
    assert sent_signals == []


@pytest.mark.parametrize(("collect", "_cancel"), JOBS)
def test_job_collect_reports_another_instance_job_gone_when_not_shared(
    collect, _cancel, monkeypatch: pytest.MonkeyPatch, sent_signals: list
) -> None:
    _store_is_shared(monkeypatch, shared=False)
    outcome = collect(_job(os.getpid(), OTHER, hours=1), TIMEOUT_S)
    assert outcome is not None
    assert outcome["state"] == "error"
    assert "timed_out" not in outcome
    assert sent_signals == []


@pytest.mark.parametrize(("collect", "_cancel"), JOBS)
def test_job_collect_reports_a_zombie_job_of_this_instance_gone(
    collect, _cancel, sent_signals: list
) -> None:
    with _zombie_pid() as pid:
        outcome = collect(_job(pid, THIS, hours=1), TIMEOUT_S)
    assert outcome is not None
    assert "timed_out" not in outcome
    assert sent_signals == []


@pytest.mark.parametrize(("collect", "_cancel"), JOBS)
def test_job_collect_treats_a_job_with_no_instance_as_this_instance(
    collect, _cancel, sent_signals: list
) -> None:
    outcome = collect(_job(os.getpid(), None, hours=1), TIMEOUT_S)
    assert outcome is not None and outcome["timed_out"] is True
    assert sent_signals == [("killpg", os.getpid(), signal.SIGTERM)]


@pytest.mark.parametrize(("_collect", "cancel"), JOBS)
def test_job_cancel_signals_a_live_job_of_this_instance(
    _collect, cancel, sent_signals: list
) -> None:
    assert cancel(_job(os.getpid(), THIS)) is None
    assert sent_signals == [("killpg", os.getpid(), signal.SIGTERM)]


@pytest.mark.parametrize(("_collect", "cancel"), JOBS)
def test_job_cancel_never_signals_another_instance_job_when_shared(
    _collect, cancel, monkeypatch: pytest.MonkeyPatch, sent_signals: list
) -> None:
    _store_is_shared(monkeypatch, shared=True)
    assert cancel(_job(os.getpid(), OTHER)) is None
    assert sent_signals == []


@pytest.mark.parametrize(("_collect", "cancel"), JOBS)
def test_job_cancel_never_signals_another_instance_job_when_not_shared(
    _collect, cancel, monkeypatch: pytest.MonkeyPatch, sent_signals: list
) -> None:
    _store_is_shared(monkeypatch, shared=False)
    assert cancel(_job(os.getpid(), OTHER)) is None
    assert sent_signals == []


@pytest.mark.parametrize(("_collect", "cancel"), JOBS)
def test_job_cancel_is_a_no_op_for_a_gone_job_of_this_instance(
    _collect, cancel, sent_signals: list
) -> None:
    with _reaped_pid() as pid:
        assert cancel(_job(pid, THIS)) is None
    assert sent_signals == []


# -- test-author phase: agent exit probe and timeout SIGTERM ----------------


def test_agent_has_exited_reports_a_running_agent_of_this_instance_as_running(
    sent_signals: list, waitpid_calls: list
) -> None:
    assert test_author._agent_has_exited(os.getpid(), THIS) is False


def test_agent_has_exited_reports_a_reaped_agent_of_this_instance_as_exited(
    waitpid_calls: list,
) -> None:
    with _reaped_pid() as pid:
        assert test_author._agent_has_exited(pid, THIS) is True


def test_agent_has_exited_reaps_a_zombie_agent_of_this_instance(
    waitpid_calls: list,
) -> None:
    with _zombie_pid() as pid:
        assert test_author._agent_has_exited(pid, THIS) is True
        assert waitpid_calls == [pid]


def test_agent_has_exited_treats_an_agent_with_no_instance_as_this_instance(
    waitpid_calls: list,
) -> None:
    with _reaped_pid() as pid:
        assert test_author._agent_has_exited(pid) is True


def test_agent_has_exited_never_reaps_another_instance_agent_when_shared(
    monkeypatch: pytest.MonkeyPatch, sent_signals: list, waitpid_calls: list
) -> None:
    _store_is_shared(monkeypatch, shared=True)
    with _reaped_pid() as pid:
        waitpid_calls.clear()  # the fixture's own reap is not under test
        assert test_author._agent_has_exited(pid, OTHER) is False
        assert waitpid_calls == []
    assert sent_signals == []


def test_agent_has_exited_reports_another_instance_agent_exited_when_not_shared(
    monkeypatch: pytest.MonkeyPatch, sent_signals: list, waitpid_calls: list
) -> None:
    _store_is_shared(monkeypatch, shared=False)
    assert test_author._agent_has_exited(os.getpid(), OTHER) is True
    assert waitpid_calls == []
    assert sent_signals == []


def test_collect_test_author_phase_does_not_signal_another_instance_past_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sent_signals: list
) -> None:
    _store_is_shared(monkeypatch, shared=True)
    monkeypatch.setenv("PIPELINE_TEST_AUTHOR_TIMEOUT_SECONDS", "60")
    monkeypatch.setattr(test_author, "_notify_user", lambda *_args: None)
    now = datetime.now(UTC)
    with _reaped_pid() as pid:
        phase = {"pid": pid, "instance": OTHER, "started_at": (now - timedelta(hours=2)).isoformat()}
        outcome = test_author.collect_test_author_phase(
            phase,
            story={},
            story_key="ilc-04",
            worktree_path=tmp_path,
            plan_name="plan",
            now=now,
        )
    assert outcome is False
    assert sent_signals == []


def test_collect_test_author_phase_keeps_waiting_on_another_instance_before_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sent_signals: list
) -> None:
    _store_is_shared(monkeypatch, shared=True)
    monkeypatch.setenv("PIPELINE_TEST_AUTHOR_TIMEOUT_SECONDS", "60")
    now = datetime.now(UTC)
    with _reaped_pid() as pid:
        phase = {"pid": pid, "instance": OTHER, "started_at": now.isoformat()}
        outcome = test_author.collect_test_author_phase(
            phase,
            story={},
            story_key="ilc-04",
            worktree_path=tmp_path,
            plan_name="plan",
            now=now,
        )
    assert outcome is None
    assert sent_signals == []


# -- concurrency: a live test-author phase occupies a slot ------------------


def _story_with_phase(pid: int, instance: str | None) -> dict:
    phase = {"pid": pid}
    if instance is not None:
        phase["instance"] = instance
    return {"test_author_phase": phase}


def test_live_test_author_phase_of_this_instance_counts(sent_signals: list) -> None:
    assert concurrency._has_live_test_author_phase(_story_with_phase(os.getpid(), THIS)) is True


def test_gone_test_author_phase_of_this_instance_does_not_count(sent_signals: list) -> None:
    with _reaped_pid() as pid:
        assert concurrency._has_live_test_author_phase(_story_with_phase(pid, THIS)) is False


def test_test_author_phase_with_no_instance_is_probed_locally(sent_signals: list) -> None:
    with _reaped_pid() as pid:
        assert concurrency._has_live_test_author_phase(_story_with_phase(pid, None)) is False


def test_test_author_phase_of_another_instance_counts_while_store_is_shared(
    monkeypatch: pytest.MonkeyPatch, sent_signals: list
) -> None:
    _store_is_shared(monkeypatch, shared=True)
    with _reaped_pid() as pid:
        assert concurrency._has_live_test_author_phase(_story_with_phase(pid, OTHER)) is True
    assert sent_signals == []


def test_test_author_phase_of_another_instance_does_not_count_when_not_shared(
    monkeypatch: pytest.MonkeyPatch, sent_signals: list
) -> None:
    _store_is_shared(monkeypatch, shared=False)
    assert concurrency._has_live_test_author_phase(_story_with_phase(os.getpid(), OTHER)) is False
    assert sent_signals == []


# -- dispatch lease owner: lease_is_live ------------


def _lease_story(*, pid: int, instance: str | None, expires_in_hours: float) -> dict:
    story: dict = {
        "dispatch_lease_owner_pid": pid,
        "dispatch_lease_expires_at": (
            datetime.now(UTC) + timedelta(hours=expires_in_hours)
        ).isoformat(),
    }
    if instance is not None:
        story["dispatch_lease_owner_instance"] = instance
    return story


def test_lease_of_another_instance_is_re_claimable_at_once_when_not_shared(
    monkeypatch: pytest.MonkeyPatch, sent_signals: list
) -> None:
    _store_is_shared(monkeypatch, False)
    with _reaped_pid() as pid:
        story = _lease_story(pid=pid, instance=OTHER, expires_in_hours=1)

        assert dispatch_lease.lease_is_live(story) is False
    assert sent_signals == []


def test_lease_of_another_instance_stays_live_until_expiry_when_shared(
    monkeypatch: pytest.MonkeyPatch, sent_signals: list
) -> None:
    _store_is_shared(monkeypatch, True)
    with _reaped_pid() as pid:
        story = _lease_story(pid=pid, instance=OTHER, expires_in_hours=1)

        assert dispatch_lease.lease_is_live(story) is True
    assert sent_signals == []


def test_lease_of_another_instance_expires_on_its_own_clock_when_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store_is_shared(monkeypatch, True)
    story = _lease_story(pid=os.getpid(), instance=OTHER, expires_in_hours=-1)

    assert dispatch_lease.lease_is_live(story) is False


@pytest.mark.parametrize("shared", [True, False], ids=["shared", "not-shared"])
def test_lease_of_this_instance_with_reaped_owner_is_re_claimable(
    monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    _store_is_shared(monkeypatch, shared)
    with _reaped_pid() as pid:
        story = _lease_story(pid=pid, instance=THIS, expires_in_hours=1)

        assert dispatch_lease.lease_is_live(story) is False


def test_lease_with_no_owner_instance_is_probed_locally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store_is_shared(monkeypatch, False)
    with _reaped_pid() as pid:
        story = _lease_story(pid=pid, instance=None, expires_in_hours=1)

        assert dispatch_lease.lease_is_live(story) is False


# -- detached grade: collect ------------------------------------------------

GRADE_RESULT = {"returncode": 0, "stdout": "passed", "stderr": ""}


def _write_grade_result(tmp_path: Path) -> str:
    path = tmp_path / "grade.json"
    path.write_text(json.dumps(GRADE_RESULT), encoding="utf-8")
    return str(path)


@pytest.mark.parametrize(
    ("instance", "shared", "pid_alive_here", "expected"),
    [
        (THIS, None, True, None),
        (THIS, None, False, GRADE_RESULT),
        (None, None, False, GRADE_RESULT),
        (OTHER, True, True, None),
        (OTHER, False, True, GRADE_RESULT),
        (OTHER, False, False, GRADE_RESULT),
    ],
    ids=[
        "this-instance-alive",
        "this-instance-gone",
        "no-instance-gone",
        "other-shared-alive-here",
        "other-not-shared-alive-here",
        "other-not-shared-gone-here",
    ],
)
def test_collect_grade_judges_a_grade_by_instance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sent_signals: list,
    instance: str | None, shared: bool | None, pid_alive_here: bool, expected: dict | None,
) -> None:
    if shared is not None:
        _store_is_shared(monkeypatch, shared)
    result_path = _write_grade_result(tmp_path)
    with _reaped_pid() as gone_pid:
        pid = os.getpid() if pid_alive_here else gone_pid
        got = detached_grade._collect_grade(
            detached_grade.collect_detached_grade, pid, result_path, instance,
        )
    assert got == expected
    assert sent_signals == []


def test_collect_grade_never_hands_another_instance_pid_to_the_local_collector(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _store_is_shared(monkeypatch, shared=False)

    def local_collector(pid: int, result_path: str) -> dict | None:
        raise AssertionError("a grade from another instance must not be probed locally")

    got = detached_grade._collect_grade(
        local_collector, os.getpid(), _write_grade_result(tmp_path), OTHER,
    )
    assert got == GRADE_RESULT


def test_collect_grade_of_another_instance_stays_pending_when_shared(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _store_is_shared(monkeypatch, shared=True)
    with _reaped_pid() as gone_pid:
        got = detached_grade._collect_grade(
            detached_grade.collect_detached_grade, gone_pid, _write_grade_result(tmp_path), OTHER,
        )
    assert got is None


def test_grade_collect_reads_a_foreign_grade_result_without_local_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _store_is_shared(monkeypatch, shared=False)
    monkeypatch.setattr(detached_grade, "_grade_persist", lambda _inp: None)
    story = {
        "status": "in_progress",
        "grading_result_path": _write_grade_result(tmp_path),
        "grading_instance": OTHER,
        "grading_started_at": _started_ago(0.0),
    }
    inp = SimpleNamespace(
        story=story,
        exports={"collect_detached_grade": detached_grade.collect_detached_grade},
        pid=None,
        test_cmd=["pytest"],
    )
    early, test_result = detached_grade._grade_collect(inp, os.getpid())
    assert early is None
    assert test_result.returncode == 0
    assert test_result.stdout == "passed"
