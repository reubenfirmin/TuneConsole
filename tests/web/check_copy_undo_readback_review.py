"""Keep the existing copy Undo outcomes while observing asynchronous membership."""
import json

import pytest

from tests import test_undo_conflicts as original


@pytest.mark.parametrize('case', [
    'add', 'remove', 'reorder', 'rename', 'description', 'replace',
    'unchanged', 'local-edit', 'lost-delete',
])
def test_existing_copy_undo_outcomes_after_independent_readback(
        store, monkeypatch, tmp_path, record_property, case):
    reconcile = store.playlists.reconcile_mirror
    observations = []

    def readback(playlist, clients, **options):
        statuses = [reconcile(playlist, clients, **options)]
        # MirrorClient finishes its extension requirement immediately, but the
        # backend dispatch returns without treating it as an acknowledgement.
        # Make a separate ordinary observation before the original Undo checks.
        if statuses[-1] == 'pending_update':
            statuses.append(reconcile(playlist, clients, **options))
        observations.append(statuses)
        return statuses[-1]

    monkeypatch.setattr(store.playlists, 'reconcile_mirror', readback)
    if case in {'add', 'remove', 'reorder', 'rename', 'description', 'replace'}:
        original.test_edited_copy_destination_is_never_deleted(
            store, monkeypatch, tmp_path, change=case, move=False)
    elif case == 'unchanged':
        original.test_local_copy_undo_removes_only_the_unchanged_copy(
            store, monkeypatch, tmp_path, mirrored=True)
    elif case == 'local-edit':
        original.test_local_copy_undo_preserves_later_local_edits(
            store, monkeypatch, tmp_path, mirrored=True)
    else:
        original.test_unknown_copy_delete_is_not_replayed_or_recreated_by_mirroring(
            store, monkeypatch, tmp_path)
    record_property('mirror_observations', json.dumps(observations))
    assert observations[0] == ['pending_update', 'confirmed']
