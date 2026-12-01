"""A manifest save must not overwrite a change committed after the writer loaded it.

Reproduction for the lost operator write: a scheduler tick loads the manifest,
an operator writes one story field through the store's transaction, and the
tick then saves its older copy. The file store's transaction is the host plan
lock, so the two exclude each other there; a plugin store's transaction is its
own lock, so the stale save lands. The in-memory record store behind
``PluginStore`` stands in for that plugin.
"""

from __future__ import annotations

import json

import pytest

# ``pipeline.server`` must be imported before the store modules: a pre-existing
# import cycle requires it.
from pipeline import bound_records, server
from pipeline.manifest_revision import StaleManifestError
from pipeline.store import FileStore
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_plugin import PluginStore
from pipeline.store_sqlite import SqliteStore

PLAN = "revision-plan"
STORY = "S1"


def _manifest(retry_count: int = 3) -> dict:
    return {"schema_version": 1, "stories": {STORY: {"status": "parked", "retry_count": retry_count}}}


@pytest.fixture(params=["file", "sqlite", "plugin"])
def store(request, tmp_path, plan_dir):
    """The legacy ``Store`` surface over each implementation under test."""
    if request.param == "file":
        yield FileStore()
    elif request.param == "sqlite":
        legacy = SqliteStore(str(tmp_path / "s.db"))
        yield legacy
        legacy.close()
    else:
        yield PluginStore(InMemoryRecordStore())


def _write_raw_manifest(store, manifest: dict) -> None:
    """Store ``manifest`` exactly as given, bypassing the save seam."""
    if isinstance(store, FileStore):
        path = server.PLAN_DIR / f"{PLAN}.manifest.json"
        path.write_text(json.dumps(manifest))
    elif isinstance(store, SqliteStore):
        store._write_row(PLAN, manifest)
    else:
        store._plugin.put_manifest("default", PLAN, manifest)


def test_operator_write_survives_a_tick_that_saved_a_stale_copy(store):
    store.save_manifest(PLAN, _manifest(retry_count=3))
    tick_copy = store.get_manifest(PLAN)
    with store.transaction(PLAN) as acquired:
        assert acquired
        store.update_story(PLAN, STORY, {"retry_count": 0})

    with pytest.raises(StaleManifestError):
        store.save_manifest(PLAN, tick_copy)

    assert store.get_manifest(PLAN)["stories"][STORY]["retry_count"] == 0


def test_refused_stale_save_leaves_the_stored_copy_byte_for_byte_unchanged(store):
    store.save_manifest(PLAN, _manifest(retry_count=3))
    tick_copy = store.get_manifest(PLAN)
    store.update_story(PLAN, STORY, {"retry_count": 0})
    before = store.get_manifest(PLAN)

    with pytest.raises(StaleManifestError):
        store.save_manifest(PLAN, tick_copy)

    assert store.get_manifest(PLAN) == before


def test_fresh_save_is_accepted_and_advances_the_revision_by_one(store):
    store.save_manifest(PLAN, _manifest())
    assert store.get_manifest(PLAN)["revision"] == 1

    fresh = store.get_manifest(PLAN)
    store.save_manifest(PLAN, fresh)

    assert store.get_manifest(PLAN)["revision"] == 2


def test_manifest_without_a_revision_loads_as_zero_and_saves_as_one(store):
    _write_raw_manifest(store, _manifest())
    loaded = store.get_manifest(PLAN)
    assert loaded["revision"] == 0

    store.save_manifest(PLAN, loaded)

    assert store.get_manifest(PLAN)["revision"] == 1


def test_unrevisioned_replace_of_a_stored_revision_five_stores_six_and_refuses_an_older_copy(store):
    _write_raw_manifest(store, {**_manifest(), "revision": 5})
    loaded_before_replace = store.get_manifest(PLAN)

    store.save_manifest(PLAN, {"schema_version": 1, "stories": {}})

    assert store.get_manifest(PLAN)["revision"] == 6
    with pytest.raises(StaleManifestError):
        store.save_manifest(PLAN, loaded_before_replace)
    assert store.get_manifest(PLAN)["stories"] == {}


def test_same_dict_saved_twice_in_a_row_succeeds_and_tracks_its_own_revision(store):
    store.save_manifest(PLAN, _manifest())
    manifest = store.get_manifest(PLAN)
    manifest["stories"][STORY]["retry_count"] = 1
    store.save_manifest(PLAN, manifest)

    manifest["stories"][STORY]["retry_count"] = 2
    store.save_manifest(PLAN, manifest)

    assert manifest["revision"] == 3
    assert store.get_manifest(PLAN)["stories"][STORY]["retry_count"] == 2


def test_new_plan_accepts_a_dict_carrying_a_revision_and_stores_revision_one(store):
    store.save_manifest(PLAN, {**_manifest(), "revision": 5})

    assert store.get_manifest(PLAN)["revision"] == 1


@pytest.fixture()
def plugin_store():
    return PluginStore(InMemoryRecordStore())


def test_bound_records_writer_refuses_a_stale_copy_on_a_plugin_store(plugin_store):
    plugin_store.save_manifest(PLAN, _manifest())
    tick_copy = plugin_store.get_manifest(PLAN)
    plugin_store.update_story(PLAN, STORY, {"retry_count": 0})

    with pytest.raises(StaleManifestError):
        bound_records.put_manifest(plugin_store, PLAN, tick_copy)

    assert plugin_store.get_manifest(PLAN)["stories"][STORY]["retry_count"] == 0
