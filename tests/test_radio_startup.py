"""Saved app queues remain authoritative across startup and playback supersession."""
from copy import deepcopy
import json
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from tests.radio_session_support import (
    completed_poc as poc, completed_radio_schema, completed_radio_store,
)
from tests.test_radio_session import saved, settled, rotate
from yt_playlist.web.radio_session import PlaylistRadio
from yt_playlist.web.routes import radio_session


def test_clustered_saved_seed_grid_is_rebuilt_after_upgrade(poc):
    c, *_ = poc
    tracks = [{'key': f'tycho-{i}', 'video_id': f'tycho-{i}', 'artist': 'Tycho'} for i in range(4)] + [
        {'key': f'artist-{i}', 'video_id': f'artist-{i}', 'artist': f'Artist {i}'} for i in range(12)]
    c.ctx.store.settings.set_setting('radio_seed_offer', json.dumps({'menu_id': 'old-grid', 'tracks': tracks}))
    assert c._seed_offer(c.ctx.store) == (None, ())
    c.ctx.store.settings.set_setting('radio_seed_offer', json.dumps({
        'menu_id': 'new-grid', 'tracks': tracks, 'artist_diversity': 1}))
    assert c._seed_offer(c.ctx.store) == ('new-grid', tracks)


def test_newer_direct_play_survives_older_radio_preparation(poc, monkeypatch):
    c, _, frames, *_ = poc
    prepare, saved_ids = c.recordings.start, []
    direct = {'type': 'navigate', 'url': 'https://music.youtube.com/watch?v=newer'}

    def prepared_after_direct(*args, **kwargs):
        result = prepare(*args, **kwargs)
        saved_ids.append(result.local_id)
        assert c.ctx.bridge.send_control(direct, intent=c.ctx.bridge.begin_playback_intent())
        return result

    monkeypatch.setattr(c.recordings, 'start', prepared_after_direct)
    assert not c.start()['ok']
    assert c.session is None and frames == [direct]
    assert c.ctx.store.playlists.device_playlist(saved_ids[0])['entries']


def test_newer_direct_play_survives_saved_queue_maintenance(poc):
    c, _, frames, *_ = poc
    assert c.start()['ok']
    settled(c)
    queue = deepcopy(saved(c)['entries'])
    direct = {'type': 'navigate', 'url': 'https://music.youtube.com/watch?v=newer'}
    assert c.ctx.bridge.send_control(direct, intent=c.ctx.bridge.begin_playback_intent())
    before = len(frames)
    c.session.delivery.last_request = None  # A changed desired projection still lacks playback ownership.
    c.work.coordinator.submit(lambda: c.playback.sync(c._delivery(c.session))).result(10)
    assert frames[before:] == [] and saved(c)['entries'] == queue


def test_radio_route_reserves_playback_before_its_worker_starts(poc, monkeypatch):
    c, _, frames, *_ = poc
    c.ctx.store.settings.set_setting('onboard_listening_format', 'radio')
    offer = c.seeds()
    direct = {'type': 'navigate', 'url': 'https://music.youtube.com/watch?v=newer'}
    dispatch, starts = c.work.start_worker, []

    def delayed(target, **kwargs):
        if kwargs.get('worker') == 'radio_launch':
            intent = kwargs['args'][1]
            assert c.ctx.bridge.playback_intent_current(intent)
            assert c.ctx.bridge.send_control(direct, intent=c.ctx.bridge.begin_playback_intent())
            starts.append(intent)
        return dispatch(target, **kwargs)

    monkeypatch.setattr(c.work, 'start_worker', delayed)
    app = FastAPI()
    app.include_router(radio_session.build(c.ctx))
    with TestClient(app) as client:
        response = client.post('/radio/start', json={'recording_key': offer['tracks'][0]['key'],
            'menu_id': offer['menu_id'], 'seed_playback_id': 'f' * 32})
    assert response.status_code == 200 and not response.json()['ok']
    assert len(starts) == 1 and c.session is None and frames == [direct]


@pytest.mark.parametrize('presence', ['missing', 'stale', 'disconnected', 'paused', 'other_playlist'])
def test_restored_app_queue_never_replays_audio_from_player_presentation(poc, presence):
    c, _, frames, *_ = poc
    c.start()
    settled(c)
    rotate(c, 0)
    rows, episode = deepcopy(saved(c)['entries']), c.session.episode_id
    c.stop_workers()
    c.session.stop.set()
    assert c.work.wait(5)
    bridge = c.ctx.bridge
    bridge.now_playing = {'video_id': 'v1', 'playlist_ytm_id': 'PLSESSION', 'paused': False}
    bridge.now_playing_seen_at = time.monotonic()
    if presence == 'missing':
        bridge.now_playing = None
    elif presence == 'stale':
        bridge.now_playing_seen_at -= 20
    elif presence == 'disconnected':
        bridge.disconnect()
    elif presence == 'paused':
        bridge.now_playing['paused'] = True
    else:
        bridge.now_playing['playlist_ytm_id'] = 'MIXTAPE'
    restored = PlaylistRadio(c.ctx)
    c.ctx.radio = restored
    before = len(frames)
    bootstrap = restored.bootstrap()['state']
    assert not bootstrap.get('resolving')
    assert restored.join()['episode_id'] == episode
    assert saved(restored)['entries'] == rows
    assert not any(frame['type'] == 'navigate' for frame in frames[before:])


@pytest.mark.parametrize('detail', [
    {'tracks': [], 'trackCount': 0},
    {'tracks': [{'videoId': 'v1'}], 'trackCount': 1},
    {'tracks': [{'videoId': 'v1'}], 'trackCount': 3, 'continuation': 'next'},
    {'tracks': [{'videoId': 'unrelated'}], 'trackCount': 1},
    {'tracks': [{'videoId': 'v2'}, {'videoId': 'v1'}], 'trackCount': 2},
])
def test_incomplete_or_different_provider_snapshot_cannot_replace_the_app_queue(poc, monkeypatch, detail):
    c, remote, frames, *_ = poc
    read = remote.get_playlist
    monkeypatch.setattr(remote, 'get_playlist', lambda *args, **kwargs: deepcopy(detail))
    assert c.start()['ok']
    settled(c)
    rows = deepcopy(saved(c)['entries'])
    assert len(rows) == 3 and len({row['identity_key'] for row in rows}) == 3
    assert c.session.position == -1 and c.session.heard == []
    assert c.persistence.load()['tracks'] == c.session.tracks
    assert not any(frame['type'] == 'navigate' for frame in frames)
    monkeypatch.setattr(remote, 'get_playlist', read)
    c.work.coordinator.submit(lambda: c.playback.sync(c._delivery(c.session))).result(10)
    assert saved(c)['entries'] == rows
    assert not c.ctx.store.history.play_events_since(0)
