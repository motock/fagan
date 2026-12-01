"""Refuse a manifest save that would overwrite a newer copy.

Every manifest carries an integer ``revision``. A writer's copy keeps the
revision it loaded; a save writes ``stored + 1`` only while that copy still
matches the stored revision, and is refused otherwise, so a change another
writer committed after the load is never silently discarded. A manifest with
no ``revision`` key is revision 0, so existing data needs no migration.

The compare and the write belong inside the plan's store transaction; each
store's ``save_manifest`` takes it. This module holds only the rule.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

REVISION_FIELD = "revision"


class StaleManifestError(Exception):
    """A save was refused because the plan changed after the writer loaded it.

    The message names the plan and the two revisions only. The manifest's
    content never appears in it, so the error is safe to log.
    """

    def __init__(self, plan_name: str, loaded_revision: int | None, stored_revision: int | None) -> None:
        super().__init__(
            f"manifest for plan {plan_name!r} changed: the save was based on "
            f"revision {loaded_revision}, the stored revision is {stored_revision}"
        )
        self.plan_name = plan_name
        self.loaded_revision = loaded_revision
        self.stored_revision = stored_revision


class ManifestWriteBusyError(StaleManifestError):
    """A save was refused because another writer holds the plan's transaction.

    The save is not queued. The caller treats it like any stale save: the
    writer re-reads on its next attempt.
    """

    def __init__(self, plan_name: str) -> None:
        Exception.__init__(self, f"plan {plan_name!r} is being written by another writer")
        self.plan_name = plan_name
        self.loaded_revision = None
        self.stored_revision = None


def revision_of(manifest: Mapping[str, Any]) -> int:
    """Return the revision a manifest carries; a manifest with none is revision 0."""
    revision = manifest.get(REVISION_FIELD, 0)
    if type(revision) is not int or revision < 0:
        raise ValueError("manifest revision must be a non-negative integer")
    return revision


def next_document(plan_name: str, stored: Mapping[str, Any] | None, manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Return the copy of ``manifest`` to write, stamped with the next revision.

    ``stored`` is the document the store holds now, or ``None`` when the plan
    has none. Raises :class:`StaleManifestError` when the writer's copy is not
    at the stored revision; nothing is returned, so nothing can be written.
    """
    stored_revision = 0 if stored is None else revision_of(stored)
    loaded_revision = revision_of(manifest)
    if loaded_revision != stored_revision:
        raise StaleManifestError(plan_name, loaded_revision, stored_revision)
    return {**manifest, REVISION_FIELD: stored_revision + 1}


def mark_saved(manifest: dict[str, Any], document: Mapping[str, Any]) -> None:
    """Move the writer's own copy to the revision its save wrote.

    Called only after the write succeeded, so a failed write leaves the copy
    at the revision the store still holds.
    """
    manifest[REVISION_FIELD] = document[REVISION_FIELD]
