"""Manifest reads with the store's reserved ``revision`` key removed.

Every store stamps ``revision`` into the manifests it returns (see
``pipeline.manifest_revision``). A test that compares a stored manifest with the
plan content that was saved compares the content, so it drops the reserved key
here; a test about the revision asserts the key directly.
"""

from __future__ import annotations

from typing import Any

from pipeline.manifest_revision import manifest_content


def without_revision(manifest: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return ``manifest`` without its reserved revision key; ``None`` passes through."""
    if manifest is None:
        return None
    return manifest_content(manifest)


class WithoutRevisionRecords:
    """A records view whose manifest reads omit the reserved revision key.

    Every other attribute is the wrapped view's own, so a shared behaviour
    suite drives the real store and only the compared content changes.
    """

    def __init__(self, records: Any) -> None:
        self._records = records

    def __getattr__(self, name: str) -> Any:
        return getattr(self._records, name)

    def get_manifest(self, namespace: str, plan_name: str) -> dict[str, Any] | None:
        return without_revision(self._records.get_manifest(namespace, plan_name))

    def get_manifests(self, namespace: str) -> dict[str, dict[str, Any]]:
        return {
            name: without_revision(manifest)
            for name, manifest in self._records.get_manifests(namespace).items()
        }
