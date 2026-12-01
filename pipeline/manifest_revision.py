"""Refuse a manifest save that would overwrite a newer copy.

Every manifest carries an integer ``revision``. Every load stamps the stored
revision into the copy it returns (0 when the stored copy has none), so a
writer that loaded a manifest holds the revision it read. A save of such a copy
writes ``stored + 1`` only while the stored revision still matches the one the
writer loaded, and is refused otherwise, so a change another writer committed
after the load is never silently discarded.

A save of a dict that carries no revision is an unconditional write, as it was
before revisions existed: creates, ingest overwrites and imports do not hold a
copy to compare. Such a write still stores ``stored + 1`` so later loaders see a
newer copy.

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


def manifest_content(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Return the plan content of ``manifest``: everything but the store-owned revision.

    Compare or fingerprint manifests through this, never the raw dict: two copies
    of the same plan at different revisions are the same content.
    """
    return {key: value for key, value in manifest.items() if key != REVISION_FIELD}


def with_revision(stored: dict[str, Any]) -> dict[str, Any]:
    """Return the copy a load hands out, carrying the revision it was stored at."""
    return {**stored, REVISION_FIELD: revision_of(stored)}


def next_document(plan_name: str, stored: Mapping[str, Any] | None, manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Return the copy of ``manifest`` to write, stamped with the next revision.

    ``stored`` is the document the store holds now, or ``None`` when the plan
    has none. With no stored copy the save is a create and is accepted whatever
    revision the dict carries. Otherwise a ``manifest`` that carries a revision
    must still be at the stored revision, or :class:`StaleManifestError` is
    raised and nothing is returned. A ``manifest`` with no revision key is
    written unconditionally.
    """
    if stored is None:
        return {**manifest, REVISION_FIELD: 1}
    stored_revision = revision_of(stored)
    if REVISION_FIELD in manifest:
        loaded_revision = revision_of(manifest)
        if loaded_revision != stored_revision:
            raise StaleManifestError(plan_name, loaded_revision, stored_revision)
    return {**manifest, REVISION_FIELD: stored_revision + 1}


def mark_saved(manifest: dict[str, Any], document: Mapping[str, Any]) -> None:
    """Move the writer's own copy to the revision its save wrote.

    Only a copy that carries a revision follows its save: a dict with no revision
    key stays as the caller built it, so reusing it is still an unconditional
    write. Called only after the write succeeded, so a failed write leaves the
    copy at the revision the store still holds.
    """
    if REVISION_FIELD in manifest:
        manifest[REVISION_FIELD] = document[REVISION_FIELD]
