"""Read the named Phoenix metadata and retained provider evidence without changes."""
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import metadata_runtime_files
from yt_playlist.repos import metadata_file_writes, metadata_history, metadata_native, metadata_writes


def test_observe_phoenix_metadata_provenance():
    report = {'observed_at': datetime.now(timezone.utc).isoformat(),
              'actions': 'Read-only source, selection and retained provider evidence; no provider calls'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    before = path.stat()
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        source = dict(conn.execute('SELECT * FROM catalog_tracks WHERE video_id=?', ('ADdaooPZG50',)).fetchone())
        assert source['recording_id'] == 1444 and source['title'] == 'Phoenix'
        fields = ('title', 'artist', 'album', 'mb_year', 'genre', 'duration_s',
                  'bpm', 'music_key', 'music_scale', 'danceability')
        report['source'] = source
        report['selected_sources'] = metadata_writes.selected_sources(conn, source['id'], fields)
        report['selection_history'] = metadata_history.selections(conn, source['recording_id'])
        report['corrections'] = json.loads(conn.execute(
            'SELECT metadata_corrections FROM recordings WHERE id=?', (source['recording_id'],)).fetchone()[0])
        files = metadata_runtime_files.RuntimeMetadataFiles(metadata_runtime_files.directory(conn))
        report['provider_answers'] = []
        for row in conn.execute('''
            SELECT s.*,p.metadata_provider_id provider_id FROM enrichment_provider_state s
            JOIN enrichment_provider_config p ON p.provider=s.provider
            WHERE s.recording_id=? AND s.status<>'queued' ORDER BY s.provider
        ''', (source['recording_id'],)):
            reference = metadata_file_writes.reference(conn, 'alternatives',
                (source['recording_id'], row['provider_id']), float(row['at']))
            answer = files.read('alternatives', (source['recording_id'], row['provider_id']),
                float(row['at']), missing=True, reference=reference)
            report['provider_answers'].append({'state': dict(row), 'answer': answer})
        report['native_sources'] = []
        for row in conn.execute('''
            SELECT s.* FROM rec_musical_sources s JOIN rec_musical_links l ON l.source_key=s.source_key
            WHERE l.recording_id=? ORDER BY s.provider,s.scope,s.entity_id
        ''', (source['recording_id'],)):
            report['native_sources'].append({'source': dict(row),
                'values': metadata_native.source_values(conn, row['source_key'])})
        report['database_changes'] = conn.total_changes
        conn.rollback()
    after = path.stat()
    report['database_size_and_mtime_unchanged'] = (
        after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    report_file('phoenix-metadata-provenance.json').write_text(json.dumps(report, indent=2, default=str))
    assert report['database_changes'] == 0
    assert report['database_size_and_mtime_unchanged']
