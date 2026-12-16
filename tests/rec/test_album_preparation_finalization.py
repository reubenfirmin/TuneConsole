"""Completed Album calculations publish before incorporating later evidence."""
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.core.worker_coordinator import URGENT, WorkerCoordinator
from yt_playlist.rec import album_choices, choice_evidence


def test_album_preparation_keeps_completed_inputs_then_grooms_new_evidence(
        file_backed_store, monkeypatch):
    store = file_backed_store
    first = {'browse': 'first-release', 'artist': 'First artist', 'title': 'First release'}
    later = {'browse': 'later-release', 'artist': 'Later artist', 'title': 'Later release'}
    store.collection.add_saved_album(first)
    coordinator = WorkerCoordinator(store)
    original_context = choice_evidence.model_context
    commands = []

    def capture_context(reader, now, **kwargs):
        context = original_context(reader, now, **kwargs)
        assert reader._read_only and reader.conn is not store._connection
        with pytest.raises(sqlite3.DatabaseError, match='readonly|not authorized'):
            reader.conn.execute('UPDATE settings SET value=value WHERE 0')
        if not commands:
            commands.append(coordinator.submit(
                lambda: store.collection.add_saved_album(later), priority=URGENT))
            coordinator.checkpoint()
            commands[0].result(5)
        return context

    monkeypatch.setattr(choice_evidence, 'model_context', capture_context)
    try:
        prepared = coordinator.submit(lambda: album_choices.prepare_cached(store, 2000.)).result(15)
        assert prepared is not None
        assert [item['browse_id'] for item in prepared['items']] == [first['browse']]
        assert album_choices.load(store, 2000.) == prepared
        assert {row['browse'] for row in store.collection.get_saved_albums()} == {
            first['browse'], later['browse']}
        assert choice_evidence.resolve_context(store, prepared['context'])['at'] == 2000.

        updated = coordinator.submit(lambda: album_choices.prepare_cached(store, 2000.)).result(15)
        assert updated is not None
        assert {item['browse_id'] for item in updated['items']} == {first['browse'], later['browse']}
        assert album_choices.load(store, 2000.) == updated
        assert updated['album_pool'] != prepared['album_pool']
        assert store.rec_ledger.evidence().get('artifact', prepared['album_pool']) is not None
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)
