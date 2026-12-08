"""Exact-video player lengths are useful immediately and become ordinary metadata."""
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from yt_playlist.controllers.playback_observations import player_snapshot
from yt_playlist.core.bridge import Bridge
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN, build


@pytest.mark.parametrize('change', [
    {'durationVideoId': 'previous'}, {'durationVideoId': None}, {'videoVerified': False},
    {'bindingConflict': True}, {'duration': 0}, {'duration': -1}, {'duration': True},
    {'duration': float('inf')}, {'duration': float('nan')}, {'duration': '180'},
])
def test_unbound_or_invalid_duration_cannot_become_player_metadata(change):
    body = dict(videoId='current', videoVerified=True, durationVideoId='current', duration=180)
    assert player_snapshot({**body, **change})['duration'] is None
    assert player_snapshot(body)['duration'] == 180


@pytest.mark.parametrize('kind', ['play', 'now-heartbeat'])
@pytest.mark.parametrize('chosen', [None, 201])
def test_verified_player_duration_persists_on_exact_source_without_replacing_user_choice(store, kind, chosen):
    store.accounts.upsert_account('main', None, True)
    entry = store.tracks.upsert_track('current', 'Song', 'Artist', library=False)
    store.tracks.upsert_track('other-video', 'Song', 'Artist', duration_s=400, library=False)
    if chosen is not None:
        store.metadata_choices.choose(entry, 'duration_s', chosen)
    from yt_playlist.composition import playback_feedback

    bridge = Bridge()
    ctx = SimpleNamespace(bridge=bridge, store=store, now_fn=lambda: 10)
    app = FastAPI()
    app.include_router(build(ctx))
    with TestClient(app) as client, client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
        ws.send_json(dict(type=kind, title='Song', artist='Artist', videoId='current',
                          videoVerified=True, durationVideoId='current', duration=180,
                          position=12, paused=False, brandKnown=True, brandId=''))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            playback_feedback.drain(store)
            playing = client.get('/bridge/status').json()['now_playing']
            if playing and store.tracks.duration_for_video('current') == (chosen or 180):
                break
            time.sleep(.01)
        assert playing['duration'] == (chosen or 180)
        assert playing['position'] == 12
        assert store.tracks.duration_for_video('current') == (chosen or 180)
        assert store.tracks.duration_for_video('other-video') == 400
        # A late response still describing the previous video cannot set the new one's length.
        store.tracks.upsert_track('next', 'Next', 'Artist', library=False)
        ws.send_json(dict(type='now-heartbeat', title='Next', videoId='next', videoVerified=True,
                          durationVideoId='current', duration=180, position=0))
        deadline = time.monotonic() + 5
        while (bridge.now_playing or {}).get('video_id') != 'next' and time.monotonic() < deadline:
            time.sleep(.01)
        assert client.get('/bridge/status').json()['now_playing']['duration'] is None
        assert store.tracks.duration_for_video('next') is None


@pytest.mark.parametrize('catalog_duration', [None, 240])
@pytest.mark.parametrize('chosen', [None, 201])
def test_verified_length_is_available_before_catalog_write(store, catalog_duration, chosen):
    entry = store.tracks.upsert_track('current', 'Song', 'Artist', duration_s=catalog_duration, library=False)
    if chosen is not None:
        store.metadata_choices.choose(entry, 'duration_s', chosen)
    bridge = Bridge()
    bridge.now_playing = player_snapshot(dict(videoId='current', videoVerified=True,
                                             durationVideoId='current', duration=180, position=0))
    bridge.now_playing_seen_at = time.monotonic()
    app = FastAPI()
    app.include_router(build(SimpleNamespace(bridge=bridge, store=store)))
    assert TestClient(app).get('/bridge/status').json()['now_playing']['duration'] == (chosen or 180)
    assert store.tracks.duration_for_video('current') == (chosen or catalog_duration)
