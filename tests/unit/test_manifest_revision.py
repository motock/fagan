"""The pure revision rules behind every manifest save.

Covers ``pipeline.manifest_revision``: what revision a manifest carries, when a
save is accepted, and what a refusal names. The store-level behaviour is in
``test_manifest_revision_store.py``.
"""

from __future__ import annotations

import pytest

from pipeline.manifest_revision import (
    REVISION_FIELD,
    StaleManifestError,
    mark_saved,
    next_document,
    revision_of,
    with_revision,
)

PLAN = "rev-plan"


def test_manifest_without_a_revision_field_is_revision_zero():
    assert revision_of({"stories": {}}) == 0


@pytest.mark.parametrize("bad", [-1, 1.5, "2", None, True])
def test_revision_that_is_not_a_non_negative_integer_is_refused(bad):
    with pytest.raises(ValueError):
        revision_of({REVISION_FIELD: bad})


def test_first_save_of_a_new_plan_is_stamped_revision_one():
    document = next_document(PLAN, None, {"stories": {}})
    assert document[REVISION_FIELD] == 1


def test_save_over_the_loaded_revision_is_stamped_one_higher():
    document = next_document(PLAN, {REVISION_FIELD: 4}, {REVISION_FIELD: 4})
    assert document[REVISION_FIELD] == 5


def test_save_based_on_an_older_revision_is_refused_with_both_revisions():
    with pytest.raises(StaleManifestError) as caught:
        next_document(PLAN, {REVISION_FIELD: 5}, {REVISION_FIELD: 4})
    assert caught.value.loaded_revision == 4
    assert caught.value.stored_revision == 5


def test_unrevisioned_save_is_unconditional_and_stamped_one_above_the_stored_revision():
    document = next_document(PLAN, {REVISION_FIELD: 5}, {"stories": {}})
    assert document[REVISION_FIELD] == 6


def test_load_stamps_the_stored_revision_into_the_copy_it_returns():
    assert with_revision({"stories": {}, REVISION_FIELD: 3}) == {"stories": {}, REVISION_FIELD: 3}


def test_load_of_a_document_without_a_revision_stamps_zero():
    assert with_revision({"stories": {}}) == {"stories": {}, REVISION_FIELD: 0}


def test_refusal_message_names_the_plan_and_never_the_manifest_content():
    with pytest.raises(StaleManifestError) as caught:
        next_document(PLAN, {REVISION_FIELD: 2, "secret": "tok-123"}, {REVISION_FIELD: 1, "secret": "tok-9"})
    message = str(caught.value)
    assert PLAN in message
    assert "tok-" not in message


def test_refused_save_does_not_change_the_writer_copy():
    manifest = {REVISION_FIELD: 1}
    with pytest.raises(StaleManifestError):
        next_document(PLAN, {REVISION_FIELD: 3}, manifest)
    assert manifest == {REVISION_FIELD: 1}


def test_mark_saved_moves_a_revisioned_writer_copy_to_the_written_revision():
    manifest = {REVISION_FIELD: 0, "stories": {}}
    document = next_document(PLAN, None, manifest)
    mark_saved(manifest, document)
    assert manifest[REVISION_FIELD] == 1


def test_mark_saved_leaves_an_unrevisioned_writer_copy_unstamped():
    manifest = {"stories": {}}
    document = next_document(PLAN, None, manifest)
    mark_saved(manifest, document)
    assert REVISION_FIELD not in manifest


def test_save_into_a_store_with_no_manifest_is_accepted_whatever_revision_it_carries():
    document = next_document(PLAN, None, {REVISION_FIELD: 7, "stories": {}})
    assert document[REVISION_FIELD] == 1


def test_save_of_a_carried_revision_is_refused_once_a_manifest_is_stored():
    with pytest.raises(StaleManifestError):
        next_document(PLAN, {REVISION_FIELD: 0}, {REVISION_FIELD: 7, "stories": {}})
