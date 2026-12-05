"""Inspect the reported cross-source heart mismatch without changing library data."""
import json
import sqlite3
from contextlib import closing
from time import perf_counter, time
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database, report_file


def test_motorcycle_emptiness_recording_ratings():
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        recordings = [dict(row) for row in conn.execute('''
            SELECT DISTINCT r.id,r.identity_key,r.title,r.artist,r.effective_title,
                r.effective_artist,r.effective_duration_s,r.mb_recording_id,
                r.effective_mb_recording_id,r.redirect_recording_id,r.provisional
            FROM recordings r LEFT JOIN track_sources s ON s.recording_id=r.id
            WHERE lower(r.title) LIKE '%motorcycle%emptiness%'
               OR lower(r.effective_title) LIKE '%motorcycle%emptiness%'
               OR lower(s.title) LIKE '%motorcycle%emptiness%'
               OR lower(s.orig_title) LIKE '%motorcycle%emptiness%'
            ORDER BY r.id
        ''')]
        assert recordings, 'Capture must include the reported song'
        evidence['recordings'] = recordings
        ids = [row['id'] for row in recordings]
        slots = ','.join('?' for _ in ids)
        evidence['sources'] = [dict(row) for row in conn.execute(f'''
            SELECT s.id,s.recording_id,s.source_type,s.video_id,s.local_id,s.title,
                s.artist,s.orig_title,s.orig_artist,s.duration_s,s.effective_duration_s,
                s.available,s.library_origin,s.association_history,s.association_work,
                s.local_details,s.local_present
            FROM track_sources s WHERE s.recording_id IN ({slots}) ORDER BY s.id
        ''', ids)]
        evidence['ratings'] = [dict(row) for row in conn.execute(f'''
            SELECT ir.*,s.id AS track_source_id,s.recording_id AS source_recording_id
            FROM item_ratings ir LEFT JOIN track_sources s ON s.video_id=ir.video_id
            WHERE ir.recording_id IN ({slots}) OR s.recording_id IN ({slots})
            ORDER BY ir.observed_at
        ''', (*ids, *ids))]
        evidence['feedback'] = [dict(row) for row in conn.execute(f'''
            SELECT f.* FROM rec_feedback f JOIN recordings r ON r.identity_key=f.item_key
            WHERE r.id IN ({slots}) ORDER BY r.id,f.created_at
        ''', ids)]
        evidence['relationships'] = [dict(row) for row in conn.execute(f'''
            SELECT * FROM recording_relationships
            WHERE recording_id IN ({slots}) OR related_recording_id IN ({slots})
            ORDER BY id
        ''', (*ids, *ids))]
        evidence['identifiers'] = [dict(row) for row in conn.execute(f'''
            SELECT * FROM recording_identifiers WHERE recording_id IN ({slots})
            ORDER BY recording_id,id
        ''', ids)]
        evidence['liked_music'] = [dict(row) for row in conn.execute(f'''
            SELECT p.id AS playlist_id,t.id AS source_id,t.recording_id,t.video_id
            FROM active_playlists p JOIN playlist_tracks pt ON pt.playlist_id=p.id
            JOIN catalog_tracks t ON t.id=pt.track_id
            WHERE p.provider_playlist_id='LM' AND t.recording_id IN ({slots})
            ORDER BY p.id,pt.position
        ''', ids)]
    report_file('recording-heart-diagnosis.json').write_text(json.dumps(evidence, indent=2))


def test_motorcycle_emptiness_metadata_association_and_heart(monkeypatch):
    from fastapi.testclient import TestClient
    from tests.conftest import FakeClient
    from yt_playlist.core.store import Store
    from yt_playlist.core import updatecheck
    from yt_playlist.library.local_music import LocalMusic
    from yt_playlist.web.app import create_app

    evidence = {'provider': 'Controlled FakeClient for rating writes; unchanged actual metadata'}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        local_id = 'local-ba7680adf1dc55049e75e15dfbb841ae'
        recording = store.tracks.recording_for_source(local_id)
        assert recording is not None
        source_counts = tuple(store.conn.execute(
            'SELECT (SELECT COUNT(*) FROM track_sources),(SELECT COUNT(*) FROM item_ratings),'
            '(SELECT COUNT(*) FROM play_events)').fetchone())
        association_times = []
        associate = store.tracks.associate_youtube_item

        def timed_association(video, *args, **kwargs):
            began = perf_counter()
            result = associate(video, *args, **kwargs)
            association_times.append({'video': video, 'ms': (perf_counter() - began) * 1000})
            return result

        monkeypatch.setattr(store.tracks, 'associate_youtube_item', timed_association)
        started = perf_counter()
        store.tracks.associate_local_metadata(time())
        evidence['metadata_matching_ms'] = (perf_counter() - started) * 1000
        evidence['associations'] = association_times.copy()
        started = perf_counter()
        LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
        evidence['local_music_startup_ms'] = (perf_counter() - started) * 1000
        for video in ('wFgV7Jifq9k', '3uc2enHCVNc'):
            assert store.tracks.recording_for_source(video) == recording
        assert store.tracks.recording_for_source('m-wA7vZanWA') != recording
        assert store.tracks.recording_rating_status(recording) == 'LIKE'
        assert source_counts == tuple(store.conn.execute(
            'SELECT (SELECT COUNT(*) FROM track_sources),(SELECT COUNT(*) FROM item_ratings),'
            '(SELECT COUNT(*) FROM play_events)').fetchone())
        remote = FakeClient()
        account = store.accounts.get_master_account()
        app = create_app(store, lambda: {account.id: remote}, now_fn=time, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            url = f'/track/recording/{recording}/rating'
            assert client.get(f'/track/{local_id}/local-rating').json()['status'] == 'LIKE'
            for status in ('INDIFFERENT', 'LIKE', 'INDIFFERENT'):
                assert client.post(url, data={'status': status, 'advance': 'false'}).json()['ok']
                assert client.get(url).json()['status'] == status
                assert client.get(f'/track/{local_id}/local-rating').json()['status'] == status
                rows = store.charts.registered_album_tracks([local_id])
                assert len(rows) == 1 and rows[0]['liked'] == (status == 'LIKE')
            evidence.update(recording=recording, excluded_short_version='m-wA7vZanWA',
                            source_counts_preserved=source_counts, provider_writes=remote.rated,
                            final_status=client.get(url).json()['status'])
        report_file('recording-metadata-heart.json').write_text(json.dumps(evidence, indent=2))
