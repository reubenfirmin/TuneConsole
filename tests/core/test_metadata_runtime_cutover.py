"""Catalog metadata serving after a fresh install and restart."""
import pytest

from yt_playlist.composition.store import Store
from yt_playlist.repos import metadata_runtime, track_sources
from tests.core.test_metadata_runtime import entry as current_entry


@pytest.mark.parametrize('restart', [False, True])
def test_catalog_metadata_writes_after_install_or_restart(restart, tmp_path):
    path = tmp_path / 'fresh.db'
    store = Store(path)
    if restart:
        store.init_schema()
        store.conn.close()
        store = Store(path)
    try:
        store.init_schema()
        track, recording = current_entry(store)
        store.metadata_choices.choose(track, 'title', 'Listener title', now=10)
        store.metadata_choices.choose(track, 'album', 'Listener album', now=11)
        store.tracks.upsert_track('video', 'Provider title', 'Artist', 'Provider album', 210)
        assert tuple(store.conn.execute('SELECT title,album,duration_s '
            'FROM catalog_tracks WHERE id=?', (track,)).fetchone()) == ('Listener title', 'Listener album', 210)

        # Exercise recording refresh, source reassignment and source deletion
        # through the owning repository operations.
        with store.conn:
            metadata_runtime.select(store.conn, track, 'bpm', 120, 'provider-a', now=12)
        assert store.conn.execute('SELECT effective_bpm FROM recordings WHERE id=?', (recording,)).fetchone()[0] == 120
        _, other_recording = current_entry(store, 'other')
        with store.conn:
            other = track_sources.create(
                store.conn, other_recording, 'other-video', None, 'Other', 'Artist'
            )
            track_sources.reassign(store.conn, 'other-video', recording)
            track_sources.delete(store.conn, other)
        assert store.conn.execute('SELECT effective_title FROM recordings WHERE id=?', (recording,)).fetchone()[0] == 'Listener title'
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
    finally:
        store.conn.close()
