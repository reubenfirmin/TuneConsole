"""Check album identity and published order through HTTP on a private library."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json

import pytest
from fastapi.testclient import TestClient

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


def test_actual_album_queue_keeps_selected_release_and_published_order(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        available = {row[0] for row in store.conn.execute('''
            SELECT DISTINCT t.recording_id FROM catalog_tracks t
            JOIN track_sources s ON s.id=t.id
            WHERE s.source_type='youtube' AND t.video_id IS NOT NULL
                AND COALESCE(t.available,1)=1''')}
        albums = {}
        for row in store.conn.execute('''
            SELECT a.id,a.title,a.artist,a.thumbnail,t.expected_count,
                o.id occurrence_id,o.position,o.recording_id,r.effective_title track_title
            FROM albums a JOIN album_tracklists t ON t.id=a.current_tracklist_id
            JOIN album_track_occurrences o ON o.tracklist_id=t.id
            LEFT JOIN recordings r ON r.id=o.recording_id
            WHERE t.status='complete' AND t.order_status='known'
            ORDER BY a.id,o.position,o.id'''):
            album = albums.setdefault(row['id'], {
                'id': row['id'], 'title': row['title'], 'artist': row['artist'],
                'thumbnail': row['thumbnail'], 'expected_count': row['expected_count'],
                'occurrences': []})
            album['occurrences'].append({key: row[key] for key in (
                'occurrence_id', 'position', 'recording_id', 'track_title')})
        candidates = [album for album in albums.values()
                      if album['expected_count'] == len(album['occurrences'])
                      and all(row['recording_id'] in available for row in album['occurrences'])]
        # A recording on two different releases challenges accidental use of
        # source-level album metadata as the identity of the selected release.
        seen = {}
        pair = None
        for album in candidates:
            order = [row['recording_id'] for row in album['occurrences']]
            for recording in order:
                previous = seen.get(recording)
                if previous and previous['title'] != album['title']:
                    prior_order = [row['recording_id'] for row in previous['occurrences']]
                    if prior_order != order:
                        pair = [previous, album]
                        report['shared_recording_id'] = recording
                        break
                seen.setdefault(recording, album)
            if pair:
                break
        assert pair, 'The real library must supply a non-vacuous contrasting release case'
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, dict, background_work=False)
        observed = []
        with TestClient(app, base_url='http://127.0.0.1') as client:
            with client.websocket_connect('ws://127.0.0.1/api/music/player') as player, \
                    ThreadPoolExecutor(max_workers=1) as worker:
                for album in pair:
                    request = {'kind': 'album', 'id': album['id'], 'source': 'youtube'}
                    task = worker.submit(client.post, '/api/music/play', json=request)
                    command = player.receive_json()
                    entries = command['entries']
                    expected = [row['recording_id'] for row in album['occurrences']]
                    assert [entry['recordingId'] for entry in entries] == expected
                    assert all(entry['albumId'] == album['id'] for entry in entries)
                    assert all(entry['source'] == 'youtube' and entry['videoId'] for entry in entries)
                    player.send_json({'id': command['id'], 'status': 'playing', 'source': 'youtube'})
                    response = task.result(timeout=45)
                    assert response.status_code == 200
                    assert response.json()['status'] == 'playing'
                    observed.append({'album': album, 'request': request,
                                     'entries': entries, 'result': response.json()})
        report.update(cases=observed, eligible_albums=len(candidates),
                      audio_confirmation='controlled websocket acknowledgement; no audio started')
        report_file('album-playback-release-identity.json').write_text(
            json.dumps(report, indent=2) + '\n')
