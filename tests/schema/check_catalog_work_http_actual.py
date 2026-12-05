"""Exercise the installed catalog's blocked work position on a private snapshot."""
from contextlib import closing
import json
from time import time
from types import SimpleNamespace

import pytest
from ytmusicapi import YTMusic

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming, catalog_work_grooming
from yt_playlist.repos import catalog_grooming, worker_settings


def test_sdk_credit_miss_advances_actual_work_position_after_restart(monkeypatch):
    evidence = {'transport': 'actual SDK HTTP 404 decoder with controlled song metadata',
                'independent_stages': 'source and artist stage spies; no vendor requests'}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    now, stages, requests, sources = time(), [], [], {}
    response = SimpleNamespace(status_code=404, reason='Error',
        text=json.dumps({'error': {'message': 'Requested entity was not found.'}}))
    sdk = SimpleNamespace(context={}, params='', headers={}, proxies=None, cookies=None,
        _session=SimpleNamespace(post=lambda *_, **__: response))

    def song(video):
        source = sources[video]
        return {'videoDetails': {'videoId': video, 'title': source['orig_title'],
            'channelId': source['artist_browse_id'], 'musicVideoType': source['video_type'],
            'lengthSeconds': str(int(source['duration_s']))}}

    def credits(reference):
        requests.append(reference)
        return YTMusic._send_request(sdk, 'browse', {'browseId': reference})

    clients = lambda: {1: SimpleNamespace(get_song=song, get_song_credits=credits)}
    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', lambda *_, **__: [])
    monkeypatch.setattr(catalog_source_grooming, 'run_one', lambda *_: stages.append('source') or False)
    monkeypatch.setattr(catalog_artist_grooming, 'run_one', lambda *_: stages.append('artist') or False)
    with closing(store.conn):
        store.init_schema()
        first = store.tracks.next_catalog_work_subject(now)
        assert first is not None and first['recording_id'] == 129
        assert any(row['video_id'] == 'HZlofxCghnQ' for row in first['sources'])
        sources.update((row['video_id'], row) for row in first['sources'])
        before = [dict(row) for row in store.conn.execute(
            'SELECT id,recording_id,video_id FROM track_sources WHERE recording_id=?', (first['recording_id'],))]
        assert catalog_work_grooming.run_one(store, now, clients=clients)
        checkpoint = worker_settings.read(store.conn, catalog_grooming.WORK_STATE)
        assert json.loads(checkpoint)['cursor'] == first['recording_id']
        assert requests and requests[0] == 'MPTCHZlofxCghnQ'
        assert stages == ['source', 'artist']
        evidence.update(first_recording=first['recording_id'], first_sources=first['sources'],
                        checkpoint=json.loads(checkpoint))

    restarted = Store(path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert worker_settings.read(restarted.conn, catalog_grooming.WORK_STATE) == checkpoint
        following = restarted.tracks.next_catalog_work_subject(now + 1)
        assert following is not None and following['recording_id'] > first['recording_id']
        sources.update((row['video_id'], row) for row in following['sources'])
        assert catalog_work_grooming.run_one(restarted, now + 1, clients=clients)
        assert json.loads(worker_settings.read(restarted.conn, catalog_grooming.WORK_STATE))['cursor'] == following['recording_id']
        assert [dict(row) for row in restarted.conn.execute(
            'SELECT id,recording_id,video_id FROM track_sources WHERE recording_id=?', (first['recording_id'],))] == before
        assert stages == ['source', 'artist'] * 2
        evidence.update(next_recording=following['recording_id'], credits_requests=requests,
                        stages=stages, reopened=True, exact_source_identities_preserved=True)
    report_file('catalog-sdk404-progress.json').write_text(json.dumps(evidence, indent=2) + '\n')
