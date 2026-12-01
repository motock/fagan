"""An operator write that hits a stale manifest re-reads and retries once, then reports plan_changed.

``_retry_once_on_stale`` is the one place this rule lives; ``unblock_story``
runs its locked edit through it. A refused attempt writes nothing, so the
second attempt starts from the stored copy.
"""

from __future__ import annotations

import pytest

# ``pipeline.server`` must be imported before the tool modules: a pre-existing
# import cycle requires it.
import pipeline.server  # noqa: F401
from pipeline.manifest_revision import StaleManifestError
from pipeline.server_tools_lifecycle import _retry_once_on_stale


def _operation_that_fails_then_succeeds(failures: int):
    calls: list[int] = []

    def operation():
        calls.append(len(calls) + 1)
        if len(calls) <= failures:
            raise StaleManifestError("p", 1, 2)
        return {"ok": True, "attempt": len(calls)}

    return operation, calls


def test_success_on_first_attempt_runs_the_operation_once():
    operation, calls = _operation_that_fails_then_succeeds(failures=0)

    assert _retry_once_on_stale(operation) == {"ok": True, "attempt": 1}
    assert calls == [1]


def test_one_stale_refusal_is_retried_and_the_retry_result_is_returned():
    operation, calls = _operation_that_fails_then_succeeds(failures=1)

    assert _retry_once_on_stale(operation) == {"ok": True, "attempt": 2}
    assert calls == [1, 2]


def test_second_stale_refusal_reports_plan_changed_without_a_third_attempt():
    operation, calls = _operation_that_fails_then_succeeds(failures=2)

    assert _retry_once_on_stale(operation) == {"ok": False, "error": "plan_changed"}
    assert calls == [1, 2]


def test_error_other_than_a_stale_refusal_is_not_retried():
    calls: list[int] = []

    def operation():
        calls.append(1)
        raise ValueError("bad input")

    with pytest.raises(ValueError):
        _retry_once_on_stale(operation)
    assert calls == [1]
