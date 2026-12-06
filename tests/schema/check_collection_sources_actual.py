"""Collection aggregation with a controlled local source in a managed library."""
from contextlib import closing
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.repos import track_sources


def test_collection_deduplicates_local_copy_in_actual_library():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        repository = store.collection.repository
        track = store.conn.execute(
            'SELECT t.identity_key key,t.artist FROM catalog_tracks t JOIN playlist_tracks p ON p.track_id=t.id '
            'JOIN recordings r ON r.id=t.recording_id JOIN album_tracks a ON a.entry_id=t.id '
            "WHERE r.has_saved_source AND t.artist<>'' ORDER BY t.id LIMIT 1").fetchone()
        if track is None:
            pytest.skip('No playlist albums in this library')
        before = {kind: getattr(store.collection, 'collection_' + kind)()
                  for kind in ('albums', 'artists')}
        recording = store.conn.execute('SELECT id FROM recordings WHERE identity_key=?',
                                       (track['key'],)).fetchone()[0]
        with store.conn:
            source = track_sources.create(store.conn, recording, None,
                None, 'Controlled local copy', track['artist'],
                local={'local_id': 'collection-audit', 'local_root': '/controlled',
                       'local_path': '/controlled/copy.wav', 'local_revision': '[1,2,3,4]',
                       'local_details': '{}', 'local_present': 1})
            track_sources.save_to_library(store.conn, (source,), 1, origin='local_music')
            store.conn.execute('UPDATE track_sources SET available=1 WHERE id=?', (source,))
        assert repository.local_collection_recordings()['collection-audit']['key'] == track['key']
        for kind in ('albums', 'artists'):
            rows = getattr(store.collection, 'collection_' + kind)()
            assert rows == before[kind]
            report[kind + '_rows'] = len(rows)
        report.update(controlled_local_recording=recording)
        report_file('collection-sources.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2))
