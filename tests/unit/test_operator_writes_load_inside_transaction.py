"""Each operator write loads the manifest it saves while it holds the plan's transaction.

A save is refused when the stored copy moved after the writer loaded it, so an
operator write that loads before taking its transaction can be refused on every
attempt. The spy records each manifest load and save with whether the plan's
transaction was held, and asserts that every save is preceded by a load taken
under the transaction.
"""

from __future__ import annotations

import contextlib

import pytest

from pipeline import plan_approval, unpark
from pipeline.service import PipelineService
from pipeline.store import FileStore

PLAN = "operator-plan"
STORY = "S1"


@pytest.fixture
def seeded_plan(plan_dir, monkeypatch):
    """A plan with one parked story and a pending approval, with the approval gate on."""
    monkeypatch.setenv(plan_approval.APPROVAL_ENV, "on")
    manifest = {
        "plan_name": PLAN,
        "repo_root": str(plan_dir),
        "role_config": {},
        "stories": {
            STORY: {
                "summary": "do the thing",
                "agent_instructions": "instructions",
                "dependencies": [],
                "persona": "engineer",
                "model": None,
                "acceptance": ["it works"],
                "risk": "low",
                "backend": "claude",
                "tdd_split": True,
                "files": ["a.py"],
                "blocked_by": [],
                "status": "parked",
                "retry_count": 1,
                "parked_reason": "x",
            },
        },
    }
    manifest["approval"] = {
        "status": "pending_approval",
        "digest": plan_approval.canonical_digest(manifest),
        "digest_version": plan_approval.APPROVAL_DIGEST_VERSION,
        "warnings_seen": [],
    }
    FileStore().save_manifest(PLAN, manifest)
    return plan_dir


@pytest.fixture
def events(monkeypatch):
    """Record ``("load" | "save", transaction_held)`` for every manifest read and write."""
    recorded: list[tuple[str, bool]] = []
    held = {"depth": 0}
    original_transaction = FileStore.transaction
    original_get = FileStore.get_manifest
    original_get_or_none = FileStore.get_manifest_or_none
    original_save = FileStore.save_manifest

    @contextlib.contextmanager
    def tracked_transaction(self, plan_name, wait_seconds=0.0):
        with original_transaction(self, plan_name, wait_seconds) as acquired:
            held["depth"] += 1
            try:
                yield acquired
            finally:
                held["depth"] -= 1

    def tracked_get(self, plan_name):
        recorded.append(("load", held["depth"] > 0))
        return original_get(self, plan_name)

    def tracked_get_or_none(self, plan_name):
        recorded.append(("load", held["depth"] > 0))
        return original_get_or_none(self, plan_name)

    def tracked_save(self, plan_name, manifest):
        recorded.append(("save", held["depth"] > 0))
        return original_save(self, plan_name, manifest)

    monkeypatch.setattr(FileStore, "transaction", tracked_transaction)
    monkeypatch.setattr(FileStore, "get_manifest", tracked_get)
    monkeypatch.setattr(FileStore, "get_manifest_or_none", tracked_get_or_none)
    monkeypatch.setattr(FileStore, "save_manifest", tracked_save)
    return recorded


def _every_save_is_based_on_a_load_under_the_transaction(recorded) -> bool:
    last_load_held = None
    for kind, held in recorded:
        if kind == "load":
            last_load_held = held
        elif last_load_held is not True or not held:
            return False
    return True


def _pause(_plan_dir):
    return PipelineService().pause_plan(PLAN)


def _patch(_plan_dir):
    return PipelineService().patch_story(PLAN, STORY, {"model": "opus"})


def _approve(_plan_dir):
    return PipelineService().approve_plan(PLAN)


def _unpark(_plan_dir):
    return unpark.unpark_story(PLAN, STORY, ["rework_attempts"])


@pytest.mark.parametrize(
    "operator_write",
    [_pause, _patch, _approve, _unpark],
    ids=["pause", "story-patch", "plan-approval", "unpark"],
)
def test_operator_write_loads_its_manifest_under_the_transaction(seeded_plan, events, operator_write):
    operator_write(seeded_plan)

    assert any(kind == "save" for kind, _ in events), "the operation must save, or the spy proves nothing"
    assert _every_save_is_based_on_a_load_under_the_transaction(events), events


def test_a_save_with_no_load_under_the_transaction_is_detected():
    recorded = [("load", False), ("save", True)]

    assert not _every_save_is_based_on_a_load_under_the_transaction(recorded)
