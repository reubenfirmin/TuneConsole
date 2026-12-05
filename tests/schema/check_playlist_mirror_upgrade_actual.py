"""Replay the playlist mirror upgrade against a private installed-library snapshot."""

import json
from contextlib import closing

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import collection_recovery
from yt_playlist.core.store import Store


def test_playlist_mirror_upgrade_preserves_installed_entries():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn) as conn:
        report['before_change'] = conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0]
        # Legacy Road Trip links must be accounted for before removing their
        # runtime fallbacks; count identities without exposing playlist names.
        references = [row[0] for row in conn.execute(
            'SELECT last_playlist_id FROM road_trip_recipes WHERE last_playlist_id IS NOT NULL')]
        report['road_trip_playlist_references'] = {
            'local': sum(value.startswith('playlist:') for value in references),
            'device': sum(value.startswith('device:') for value in references),
            'provider': sum(not value.startswith(('playlist:', 'device:')) for value in references),
        }
        report['road_trip_provider_reference_matches'] = [conn.execute('''
            SELECT count(*) FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
            WHERE p.is_current=1 AND s.provider_playlist_id=?
        ''', (value,)).fetchone()[0] for value in references
            if not value.startswith(('playlist:', 'device:'))]
        report['road_trip_provider_reference_history'] = [conn.execute('''
            SELECT count(*) FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
            WHERE s.provider_playlist_id=?
        ''', (value,)).fetchone()[0] for value in references
            if not value.startswith(('playlist:', 'device:'))]
        draft_references = []
        for owner, filename, digest, size in conn.execute('''
            SELECT draft_id,recovery_filename,recovery_digest,recovery_bytes
            FROM road_trip_recipes WHERE draft_id IS NOT NULL
        '''):
            state = collection_recovery.read(filename, digest, size, kind='road-trip-draft', owner=owner)
            if state.get('saved_playlist_id'):
                draft_references.append(state['saved_playlist_id'])
        report['road_trip_draft_references'] = {
            'local': sum(value.startswith('playlist:') for value in draft_references),
            'device': sum(value.startswith('device:') for value in draft_references),
            'provider': sum(not value.startswith(('playlist:', 'device:')) for value in draft_references),
        }
        columns = 'id,playlist_id,position,track_source_id,recording_reference'
        before = [tuple(row) for row in conn.execute(f'SELECT {columns} FROM playlist_items ORDER BY id')]
        history = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]
        account_and_history = [tuple(row) for row in conn.execute('''
            SELECT i.id,i.recording_id FROM playlist_items i
            JOIN playlists p ON p.id=i.playlist_id
            JOIN playlist_scopes s ON s.id=p.playlist_scope_id
            WHERE p.is_current=0 OR s.kind='account' ORDER BY i.id
        ''')]
        store.init_schema()
        assert [tuple(row) for row in conn.execute(f'SELECT {columns} FROM playlist_items ORDER BY id')] == before
        assert [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')][:len(history)] == history
        assert [tuple(row) for row in conn.execute('''
            SELECT i.id,i.recording_id FROM playlist_items i
            JOIN playlists p ON p.id=i.playlist_id
            JOIN playlist_scopes s ON s.id=p.playlist_scope_id
            WHERE p.is_current=0 OR s.kind='account' ORDER BY i.id
        ''')] == account_and_history
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        report['after_change'] = conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0]
        report['preserved_entries'] = len(before)
        report['account_and_historical_entries'] = len(account_and_history)
        store.init_schema()
    report_file('playlist-mirror-upgrade.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))
