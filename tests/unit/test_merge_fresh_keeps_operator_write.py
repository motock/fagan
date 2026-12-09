"""low-01: a tick's save onto a fresh manifest writes only what the tick changed.

``merge_into_fresh_manifest`` re-reads the plan and merges one story onto the
fresh copy. Merging the tick's WHOLE story dict, and copying every plan-level
key of the tick's manifest, wrote the tick's read-time values back over an
operator command that landed after the tick read the plan: the unblock's
status, note, cleared field and approval reset were silently undone.

The reproduction models the plugin-store configuration: the tick holds the
plan flock (``_plan_lock``) for its whole read-to-save span, but the store's
``transaction()`` is its own lock, independent of that flock (as a Postgres
advisory lock is). So the operator's ``unblock_story`` is granted while the
tick is mid-span and its write lands between the tick's read and its save.
The plan flock therefore does not serialise operator commands against ticks
here: the revision check and the merge helper are the only guard.
"""

from __future__ import annotations

import copy
from contextlib import contextmanager

import pytest

from app.identity import Principal
from pipeline import (
    bound_records,
    plan_approval,
    story_fields,
    story_status_review_reuse,
)
from pipeline import server as p
from pipeline import server_tools_lifecycle as lifecycle
from pipeline import story_status as pstory_status
from pipeline import unpark as unpark_mod
from pipeline.actor import bind_principal
from pipeline.authorization import ENFORCE_ENV
from pipeline.concurrency import _plan_lock
from pipeline.story_fields import merge_into_fresh_manifest
from tests.unit._pipeline_mcp_server_test_helpers import (  # noqa: F401
    _clear_caches,
    _hermetic_ollama_seams,
    _isolate_usage_state,
    _plane_configured,
)
from tests.unit.test_no_commit_cap_after_detached_grade import (
    KEY as COLLECTED_KEY,
)
from tests.unit.test_no_commit_cap_after_detached_grade import (
    PLAN as COLLECTED_PLAN,
)
from tests.unit.test_no_commit_cap_after_detached_grade import (
    _collected_grade_setup,
)

PLAN = "billing-console"
KEY = "bco-03"
NOTE = "Rework: keep the fixture, drop the stub."
ALICE = Principal(subject="https://idp#alice", auth_method="oidc")


@contextmanager
def _independent_transaction(plan_name: str, wait_seconds: float = 0.0):
    """A ``transaction()`` that is granted without touching the plan flock.

    This is the plugin-store behaviour: the store's own lock, not ``_plan_lock``,
    decides whether an operator's write is admitted. Reads and the revision-
    checked save are still the store's own, so a stale write is refused.
    """
    yield True


@pytest.fixture
def store(plan_dir, monkeypatch):
    monkeypatch.delenv(ENFORCE_ENV, raising=False)
    monkeypatch.setenv(plan_approval.APPROVAL_ENV, "1")
    monkeypatch.setattr(unpark_mod, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr(unpark_mod, "_record_resolution", lambda *a, **k: None)
    monkeypatch.setattr(
        "pipeline.plan_approval_notice.notify_approval_event", lambda *a, **k: None
    )
    manifest = {
        "plan": PLAN,
        "owner": "https://idp#alice",
        "stories": {
            KEY: {
                "summary": "billing console",
                "status": "parked",
                "agent_instructions": "Build the billing console.",
                "files": ["console/billing.py"],
                "rework_attempts": 3,
                "pid": 4242,
            }
        },
    }
    manifest["approval"] = {
        "status": "approved",
        "digest": plan_approval.canonical_digest(manifest),
        "digest_version": plan_approval.APPROVAL_DIGEST_VERSION,
        "decided_by": "https://idp#alice",
    }
    st = p._store
    st.save_manifest(PLAN, manifest)
    monkeypatch.setattr(st, "transaction", _independent_transaction)
    return st


def _stored(store):
    return store.get_manifest(PLAN)


def test_operator_unblock_between_tick_read_and_save_survives_the_tick_save(store):
    """The tick's save must not undo an unblock that landed after the tick read.

    Plugin-store configuration: the tick holds the plan flock, the operator's
    transaction is granted anyway. The stored result must keep the operator's
    status, note, cleared field and approval reset, and the tick's own field.
    """
    tick_manifest = bound_records.get_manifest(store, PLAN)
    tick_story = tick_manifest["stories"][KEY]
    keys = tuple(tick_story)
    story_at_entry = copy.deepcopy(tick_story)

    with _plan_lock(PLAN) as acquired:
        assert acquired
        with bind_principal(ALICE):
            unblocked = lifecycle.unblock_story(
                plan_name=PLAN,
                story_key=KEY,
                clear_fields=["rework_attempts"],
                status="changes_requested",
                note=NOTE,
            )
        assert unblocked["ok"] is True, unblocked
        assert unblocked.get("approval_reset") is True, unblocked

        tick_story["last_test_check"] = {"returncode": 0}
        bound_records.put_manifest(
            store,
            PLAN,
            merge_into_fresh_manifest(
                store,
                PLAN,
                KEY,
                tick_story,
                tick_manifest,
                keys_at_entry=keys,
                story_at_entry=story_at_entry,
            ),
        )

    stored = _stored(store)
    story = stored["stories"][KEY]
    assert story["status"] == "changes_requested"
    assert NOTE in story["agent_instructions"]
    assert "rework_attempts" not in story
    assert stored["approval"]["status"] == "pending_approval"
    assert story["last_test_check"] == {"returncode": 0}


# ---------- merge semantics, against a fresh copy held by a stub store ----------
# The stub stands in for the storage boundary only: it returns a deep copy of the
# manifest the test built, as a store read does, and merge_into_fresh_manifest
# runs for real.


class _FreshCopy:
    def __init__(self, manifest):
        self.manifest = manifest

    def get_manifest(self, plan_name):
        return copy.deepcopy(self.manifest)


def _plan(story, **plan_level):
    return {"stories": {KEY: copy.deepcopy(story)}, **plan_level}


def _merge(fresh, tick_manifest, story, entry, **kwargs):
    merged = merge_into_fresh_manifest(
        _FreshCopy(fresh),
        PLAN,
        KEY,
        story,
        tick_manifest,
        story_at_entry=entry,
        **kwargs,
    )
    return merged


ENTRY = {"status": "parked", "last_test_check": {"returncode": 1}, "pid": 7}


def test_tick_changed_field_also_changed_by_operator_takes_the_tick_value():
    """A field both the tick and the operator changed is written with the tick's value."""
    fresh = _plan({**ENTRY, "last_test_check": {"returncode": 2}})
    tick = _plan({**ENTRY, "last_test_check": {"returncode": 0}})
    story = tick["stories"][KEY]

    merged = _merge(fresh, tick, story, ENTRY)

    assert merged["stories"][KEY]["last_test_check"] == {"returncode": 0}


def test_field_deleted_by_tick_is_deleted_from_the_fresh_copy():
    """A field the tick popped is a deletion, so the fresh copy loses it too."""
    entry = {**ENTRY, "grading_pid": 9}
    fresh = _plan(entry)
    tick = _plan(ENTRY)
    story = tick["stories"][KEY]

    merged = _merge(fresh, tick, story, entry)

    assert "grading_pid" not in merged["stories"][KEY]


def test_field_the_tick_never_touched_and_the_operator_deleted_stays_deleted():
    """An operator's deletion survives a tick that merely read the field unchanged."""
    entry = {**ENTRY, "rework_attempts": 3}
    fresh = _plan(ENTRY)
    tick = _plan(entry)
    story = tick["stories"][KEY]

    merged = _merge(fresh, tick, story, entry)

    assert "rework_attempts" not in merged["stories"][KEY]


def test_plan_field_named_in_plan_fields_is_copied_from_the_caller():
    """A plan-level key the caller names is taken from the caller's manifest."""
    fresh = _plan(ENTRY, role_config={"review": {"provider": "claude"}})
    tick = _plan(ENTRY, role_config={"review": {"provider": "mlx"}})
    story = tick["stories"][KEY]

    merged = _merge(fresh, tick, story, ENTRY, plan_fields=("role_config",))

    assert merged["role_config"] == {"review": {"provider": "mlx"}}


def test_plan_field_not_named_in_plan_fields_is_not_copied():
    """A plan-level key the caller did not name keeps the fresh value."""
    fresh = _plan(ENTRY, role_config={"review": {"provider": "claude"}})
    tick = _plan(ENTRY, role_config={"review": {"provider": "mlx"}})
    story = tick["stories"][KEY]

    merged = _merge(fresh, tick, story, ENTRY)

    assert merged["role_config"] == {"review": {"provider": "claude"}}


def test_approval_is_never_copied_even_when_named_in_plan_fields():
    """The approval block is an operator decision: a tick's copy never restores it."""
    tick_approval = {"status": "approved", "digest": "old"}
    reset_approval = {"status": "pending_approval", "digest": "new"}
    fresh = _plan(ENTRY, approval=reset_approval)
    tick = _plan(ENTRY, approval=tick_approval)
    story = tick["stories"][KEY]

    merged = _merge(fresh, tick, story, ENTRY, plan_fields=("approval",))

    assert merged["approval"] == reset_approval


def test_without_story_at_entry_the_whole_story_and_plan_keys_are_written_as_before():
    """Pins master's behaviour for a caller that has not taken a snapshot.

    The tick's whole story wins over the fresh copy, and every plan-level key of
    the tick's manifest is copied, approval included.
    """
    fresh = _plan(
        {**ENTRY, "status": "changes_requested"},
        approval={"status": "pending_approval"},
    )
    tick = _plan(ENTRY, approval={"status": "approved"})
    story = tick["stories"][KEY]

    merged = merge_into_fresh_manifest(
        _FreshCopy(fresh),
        PLAN,
        KEY,
        story,
        tick,
        keys_at_entry=tuple(story),
    )

    assert merged["stories"][KEY]["status"] == "parked"
    assert merged["approval"] == {"status": "approved"}


# ---------- each caller hands the entry copy to the merge ----------


@pytest.fixture
def merge_calls(monkeypatch):
    """Record every merge call, passing each one through to the real helper.

    Each caller module imports the helper by name (detached_grade imports it
    from story_fields when it runs), so every one of those names is wrapped.
    """
    real = merge_into_fresh_manifest
    calls = []

    def spy(store, plan_name, story_key, story, manifest=None, **kwargs):
        calls.append({"story": story, **kwargs})
        return real(store, plan_name, story_key, story, manifest, **kwargs)

    for module in (story_fields, pstory_status, story_status_review_reuse):
        monkeypatch.setattr(module, "merge_into_fresh_manifest", spy)
    return calls


def test_detached_grade_caller_passes_the_entry_copy(
    tmp_path, monkeypatch, merge_calls
):
    """The grade's persist, reached through check_story_status, gets the read-time copy."""
    _collected_grade_setup(tmp_path, monkeypatch)

    p.check_story_status(COLLECTED_PLAN, COLLECTED_KEY)

    grade_writes = [c for c in merge_calls if "story_at_entry" in c]
    assert grade_writes, "no merge carried a story_at_entry"
    for call in grade_writes:
        assert isinstance(call["story_at_entry"], dict)
        assert call["story_at_entry"] is not call["story"]


def test_review_reuse_caller_passes_the_entry_copy(tmp_path, monkeypatch, merge_calls):
    """The no-commit park, reached through check_story_status, merges with the entry copy."""
    _collected_grade_setup(tmp_path, monkeypatch)

    p.check_story_status(COLLECTED_PLAN, COLLECTED_KEY)

    parked = [c for c in merge_calls if c["story"].get("status") == "parked"]
    assert parked, "the no-commit park did not merge"
    assert isinstance(parked[-1]["story_at_entry"], dict)
    assert parked[-1]["story_at_entry"] is not parked[-1]["story"]


def test_story_status_save_helper_passes_the_entry_copy(monkeypatch):
    """The story_status save helper forwards the snapshot it is given to the merge."""
    seen = []
    monkeypatch.setattr(
        pstory_status,
        "merge_into_fresh_manifest",
        lambda store, plan, key, story, manifest=None, **kwargs: (
            seen.append(kwargs) or None
        ),
    )
    monkeypatch.setattr(bound_records, "put_manifest", lambda *a, **k: None)
    story = {"status": "tests_passed", "pid": 1}
    entry = copy.deepcopy(story)

    pstory_status._save_story_on_fresh_copy(
        PLAN, KEY, story, {}, ("status", "pid"), story_at_entry=entry
    )

    assert seen == [{"keys_at_entry": ("status", "pid"), "story_at_entry": entry}]
    assert seen[0]["story_at_entry"] is not story
