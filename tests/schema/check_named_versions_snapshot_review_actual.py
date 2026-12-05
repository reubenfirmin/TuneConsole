"""Inspect saved named-record outcomes without invoking migrations or work."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.native_metadata_policy import source_key
from yt_playlist.repos import catalog_grooming, metadata_native, recording_relationships
from yt_playlist.util.matching import normalize
from yt_playlist.util.song_versions import song_family, song_title


@pytest.mark.parametrize('family,recordings', [
    ('offshore', (1418, 16734, 16741)),
    ('columbia', (854, 5807)),
    ('gala', (1429, 2091)),
])
def test_named_recordings_have_their_required_persisted_version_peers(family, recordings):
    report = {'family': family, 'recordings': recordings,
              'actions': 'Read-only snapshot observation; no migration, provider or worker'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires the managed actual-library baseline')
    for module in (catalog_grooming, metadata_native, recording_relationships):
        report.setdefault('source_hashes', {})[module.__name__] = sha256(
            Path(module.__file__).read_bytes()).hexdigest()
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.create_function('groom_song_title', 1,
                             lambda value: song_title(value or '')[0], deterministic=True)
        conn.create_function('groom_song_family', 1,
                             lambda value: song_family(value or ''), deterministic=True)
        conn.create_function('tastenorm', 1, normalize, deterministic=True)
        conn.execute('BEGIN')
        sources, credits = catalog_grooming._official_album_track_inputs(conn, recordings)
        report.update(sources=sources, performing_credits=credits)
        report['song_credits'] = {row['video_id']: metadata_native.source_values(conn,
            source_key('youtube', 'item', row['video_id'])).get('song_credits') for row in sources}
        report['versions_reader'] = {row['video_id']: recording_relationships.detail(
            conn, row['video_id'])['group_members'] for row in sources}
        report['proposed_groups'] = {key: {'members': sorted(members), 'evidence': proof}
            for key, (members, proof) in
            catalog_grooming._official_album_track_groups(conn, recordings).items()}
        placeholders = ','.join('?' for _ in recordings)
        identities = dict(conn.execute(
            f'SELECT id,identity_key FROM recordings WHERE id IN ({placeholders})', recordings))
        memberships = recording_relationships.policy(conn)['confirmed_memberships']
        report['selection_memberships'] = {str(key): memberships.get(value, [])
            for key, value in identities.items()}
        report['served_relationships'] = [dict(row) for row in conn.execute(f'''
            SELECT l.* FROM recording_relationships l WHERE recording_id IN ({placeholders})
            AND NOT EXISTS(SELECT 1 FROM recording_relationships n WHERE n.previous_id=l.id)
            ORDER BY recording_id,id''', recordings)]
        report['worker_state'] = []
        for key, value in conn.execute('SELECT key,value FROM settings WHERE key IN (?,?)',
                                      (catalog_grooming.STATE, catalog_grooming.WORK_STATE)):
            state = json.loads(value)
            retries = state.pop('retries', {})
            report['worker_state'].append({'key': key, 'state': state,
                'retry_count': len(retries), 'named_retries': {
                    str(recording): retries[str(recording)] for recording in recordings
                    if str(recording) in retries}})
        report['database_changes'] = conn.total_changes
        conn.rollback()
    report_file(f'named-versions-{family}.json').write_text(json.dumps(report, indent=2) + '\n')
    assert report['database_changes'] == 0
    assert {row['recording_id'] for row in sources} == set(recordings)
    missing = {}
    for row in sources:
        served = {peer['id'] for peers in report['versions_reader'][row['video_id']].values()
                  for peer in peers}
        absent = set(recordings) - {row['recording_id']} - served
        if absent:
            missing[row['video_id']] = sorted(absent)
    assert not missing, f'Required peers absent from persisted Versions reader: {missing}'
