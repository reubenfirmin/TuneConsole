"""Read-only evidence for a duplicate On Air row in the actual library."""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import collection_recovery, radio_checkpoint_policy
from yt_playlist.web.radio_projection import history_tracks


def test_dan_deacon_radio_occurrences():
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        evidence['occurrences'] = [dict(row) for row in conn.execute('''
            SELECT i.id occurrence_id,i.playlist_id,i.position,i.recording_id,
                   i.track_source_id,r.title,r.artist,s.video_id,s.local_id,
                   p.title playlist_title
            FROM playlist_items i
            JOIN recordings r ON r.id=i.recording_id
            JOIN playlists p ON p.id=i.playlist_id
            LEFT JOIN track_sources s ON s.id=i.track_source_id
            WHERE lower(r.title) LIKE 'change your life%'
              AND lower(r.artist) LIKE '%dan deacon%'
            ORDER BY i.id DESC LIMIT 20
        ''')]
        evidence['selected_sessions'] = [dict(row) for row in conn.execute('''
            SELECT id,status,revision,account_id,playlist_scope_id,
                   recovery_filename,recovery_digest,recovery_bytes
            FROM radio_sessions WHERE selected=1
        ''')]
        evidence['selected_queue'] = [dict(row) for row in conn.execute('''
            SELECT q.*,r.identity_key,r.title,r.artist
            FROM radio_queue_items q JOIN radio_sessions s ON s.id=q.session_id
            JOIN recordings r ON r.id=q.recording_id
            WHERE s.selected=1 ORDER BY q.position
        ''')]
        if evidence['selected_sessions']:
            session = evidence['selected_sessions'][0]
            state = collection_recovery.read(session['recovery_filename'],
                session['recovery_digest'], session['recovery_bytes'],
                kind='radio-session', owner=session['id'])
            heard = deepcopy(state.get('heard', []))
            evidence['heard'] = [{key: track.get(key) for key in ('key', 'recording_id', 'video_id', 'title')}
                                 for track in state.get('heard', [])]
            radio_checkpoint_policy.project_queue(state, session, evidence['selected_queue'])
            evidence['projected_tracks'] = [{key: track.get(key) for key in ('key', 'recording_id', 'video_id', 'title')}
                                            for track in state.get('tracks', [])]
            history = history_tracks(state['tracks'], state['heard'], state['position'], state['furthest'])
            evidence['projected_history'] = [{key: track.get(key) for key in (
                'key', 'recording_id', 'video_id', 'title', 'liked', 'radio_position')} for track in history]
            video = 'pKF0Rh-7GmY'
            actual, = [track for track in history if track.get('video_id') == video]
            queued, = [track for track in state['tracks'] if track.get('video_id') == video]
            assert actual['recording_id'] == queued['recording_id']
            assert actual['key'] == queued['key']
            assert actual.get('liked') == queued.get('liked')
            assert actual['radio_position'] == 0
            assert state['heard'] == heard, 'Display projection must not rewrite listening evidence'
            assert len(history) == 2, 'One Dan Deacon play and one Typhoon play, without an invented row'
        assert evidence['occurrences'], 'The capture must include the reported Dan Deacon song'
        assert conn.total_changes == 0
    report_file('dan-deacon-radio-occurrences.json').write_text(json.dumps(evidence, indent=2))
