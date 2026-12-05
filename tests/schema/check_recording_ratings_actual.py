"""Opt-in recording-rating checks on a private managed actual-library copy."""
from contextlib import closing
import json
import platform
import time

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.library import ratings
from yt_playlist.core import updatecheck
from yt_playlist.web.app import create_app


def test_actual_confirmed_sources_share_recording_rating(monkeypatch):
    evidence = {'python': platform.python_version(), 'provider': 'controlled FakeClient'}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        account = store.accounts.get_master_account()
        candidates = store.conn.execute('''
            SELECT r.id recording_id,s.local_id,s.local_root,y.video_id,r.title,r.artist
            FROM track_sources s JOIN recordings origin ON origin.id=s.recording_id
            JOIN recordings r ON r.id=COALESCE(origin.redirect_recording_id,origin.id)
            JOIN recordings yo ON COALESCE(yo.redirect_recording_id,yo.id)=r.id
            JOIN track_sources y ON y.recording_id=yo.id AND y.source_type='youtube'
            WHERE s.source_type='local' AND s.library_origin='local_music' AND y.video_id IS NOT NULL
            ORDER BY r.id,s.id,y.id
        ''').fetchall()
        selected = None
        for row in candidates:
            other = store.conn.execute('''
                SELECT ir.video_id FROM item_ratings ir JOIN track_sources s ON s.video_id=ir.video_id
                JOIN recordings r ON r.id=s.recording_id
                WHERE COALESCE(r.redirect_recording_id,r.id)=? AND ir.account_id<>?
                  AND ir.status IN ('LIKE','DISLIKE')
            ''', (row['recording_id'], account.id)).fetchall()
            if not other:
                selected = dict(row)
                break
        assert selected is not None, 'Requires a confirmed local/YouTube pair without another account rating'
        remote = FakeClient()
        now = time.time()
        app = create_app(store, lambda: {account.id: remote}, now_fn=lambda: now, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            music = app.state.local_music
            source = music.catalog['tracks'][selected['local_id']]
            url = f'/track/recording/{selected["recording_id"]}/rating'
            outcomes = []
            for initial, desired in (('LIKE', 'INDIFFERENT'), ('DISLIKE', 'LIKE')):
                ratings.record_observations(store, account.id, {selected['video_id']: initial},
                                            source='api', now=now)
                assert music.rate(selected['local_id'], source['recordingReference'], initial, now)
                assert client.get(url).json()['status'] == initial
                response = client.post(url, data={'status': desired, 'advance': 'false'}).json()
                assert response['ok'] and client.get(url).json()['status'] == desired
                assert store.tracks.repository.device_rating(selected['local_id']) == desired
                assert store.tracks.item_rating(account.id, selected['video_id'])['status'] == desired
                outcomes.append({'initial': initial, 'requested': desired, 'returned': desired})
            assert client.post('/setup/local-music/remove', data={'folder': selected['local_root']},
                               follow_redirects=False).status_code == 303
            assert store.tracks.recording_detail(selected['recording_id'])['rating_local_id'] is None
            for desired in ('INDIFFERENT', 'LIKE'):
                assert client.post(url, data={'status': desired, 'advance': 'false'}).json()['ok']
                assert client.get(url).json()['status'] == desired
                assert store.tracks.repository.device_rating(selected['local_id']) == desired
            evidence.update(selected=selected, outcomes=outcomes, removed_folder_rating='LIKE',
                            provider_writes=remote.rated)
            report_file('recording-ratings.json').write_text(json.dumps(evidence, indent=2))
