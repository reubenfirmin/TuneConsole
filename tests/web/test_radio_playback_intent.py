"""Explicit On Air selections retain queue ownership without provider reports."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from tests.radio_session_support import (
    uncontended_poc as poc, completed_radio_schema, completed_radio_store,
    play, wait_for_preparation,
)
from yt_playlist.web.routes.bridge import build
from yt_playlist.web.routes.radio_session import build as radio_routes
from yt_playlist.web.radio_persistence import decode, encode, restore
from yt_playlist.rec.radio_restored import RestoredCandidates
from yt_playlist.web import radio_session
from yt_playlist.controllers.playback_commands import PlaybackCommands


def _app(controller):
    app = FastAPI()
    app.include_router(build(controller.ctx))
    app.include_router(radio_routes(controller.ctx))
    return app


def _play(client, entry, token, **changes):
    request = {'url': f'https://music.youtube.com/watch?v={entry["videoId"]}',
               'mixed': True, 'generated': True, 'playbackId': token,
               'playlistId': entry['playlistId'], 'occurrenceId': entry['occurrenceId']}
    request.update(changes)
    response = client.post('/play', json=request).json()
    assert response['ok'], response
    return response


def test_explicit_later_occurrence_rebinds_append_to_its_requested_source(poc):
    radio, _, frames, *_ = poc
    assert radio.start('v1')['ok']
    wait_for_preparation(radio)
    session = radio.session
    entries = radio.recordings.entries(session)
    chosen, token = entries[1], 'b' * 32
    previous_intent = session.playback_intent
    with TestClient(_app(radio)) as client:
        _play(client, chosen, token)
        wait_for_preparation(radio)
        assert session.playback_intent != previous_intent
        assert session.playback_intent == radio.ctx.bridge.current_playback_intent()
        before = len(frames)
        play(radio, chosen['videoId'])

    appended = [frame for frame in frames[before:] if frame.get('type') == 'radio-session']
    assert appended and len(appended[-1]['videoIds']) >= 4
    assert appended[-1]['seedPlayback'] == {'videoId': chosen['videoId'], 'playbackId': token}
    assert all('id' not in frame for frame in frames)
    assert sum(frame['type'] == 'navigate' for frame in frames) == 1
    assert radio.ctx.bridge.now_playing is None and radio.ctx.bridge._pending == {}

    # The saved app request survives recovery without borrowing card metadata.
    state = decode(json.loads(encode(session)))
    candidates = RestoredCandidates(radio.ctx.store, radio.ctx.now_fn, state, radio_session.RadioCandidates)
    recovered = restore(state, None, None, candidates)
    try:
        assert (recovered.seed_video_id, recovered.seed_playback_id) == (chosen['videoId'], token)
    finally:
        candidates.close()


@pytest.mark.parametrize('outside', ['bare', 'foreign_occurrence', 'wrong_source'])
def test_unrelated_explicit_play_cannot_reclaim_old_on_air_append(poc, outside):
    radio, _, frames, *_ = poc
    assert radio.start('v1')['ok']
    wait_for_preparation(radio)
    session = radio.session
    entries = radio.recordings.entries(session)
    with TestClient(_app(radio)) as client:
        _play(client, entries[0], 'a' * 32)
        wait_for_preparation(radio)
        owned_intent = session.playback_intent
        if outside == 'bare':
            changes = {'playlistId': None, 'occurrenceId': None, 'generated': False}
        elif outside == 'foreign_occurrence':
            changes = {'occurrenceId': entries[0]['occurrenceId'] + 10000}
        else:
            changes = {'url': 'https://music.youtube.com/watch?v=v32'}
        _play(client, entries[0], 'c' * 32, **changes)
        wait_for_preparation(radio)
        assert session.playback_intent == owned_intent
        assert not radio.ctx.bridge.playback_intent_current(owned_intent)
        retained = radio.ctx.background_jobs.requested_playback('c' * 32,
            radio.ctx.bridge.current_playback_intent())
        assert retained is not None and retained.playlist_id is None
        before = len(frames)
        play(radio, entries[1]['videoId'])
        radio.ctx.background_jobs.changed(session.local_id)
        wait_for_preparation(radio)
    assert not any(frame.get('type') == 'radio-session' for frame in frames[before:])
    assert len(radio.recordings.entries(session)) >= 4
    assert radio.ctx.bridge.now_playing is None


def test_new_playlist_launch_uses_retained_explicit_seed_source(poc):
    radio, _, frames, *_ = poc
    store = radio.ctx.store
    account = store.accounts.get_master_account().id
    sources = store.tracks.track_ids_for_videos(['v1', 'v2', 'v3'])
    original = store.playlists.create_device_playlist('Start here', [
        (sources[video], store.tracks.recording_for_source(video), None)
        for video in ['v1', 'v2', 'v3']], account_id=account)
    saved = store.playlists.device_playlist(original)['entries']
    token = 'd' * 32
    store.onboarding_progress.record(1000, usable=(
        'first', 'foundation', 'albums', 'discover', 'listening', 'radio', 'tv'))
    with TestClient(_app(radio)) as client:
        _play(client, {'videoId': 'v2', 'playlistId': original, 'occurrenceId': saved[1]['id']}, token)
        intent = radio.ctx.bridge.current_playback_intent()
        started = client.post('/radio/start', json={'playlist_id': original,
            'seed_playback_id': token, 'launch_id': 'later-playlist-source'}).json()
        assert started['ok'], started
        wait_for_preparation(radio)
        assert radio.session.playback_intent == intent
    requests = [frame for frame in frames if frame.get('type') == 'radio-session']
    assert requests and requests[-1]['seedPlayback'] == {'videoId': 'v2', 'playbackId': token}
    assert radio.session.seed_video_id == 'v2'
    assert sum(frame['type'] == 'navigate' for frame in frames) == 1
    assert radio.ctx.bridge.now_playing is None


@pytest.mark.parametrize('held', ['play', 'preparation'])
def test_independent_seed_and_preparation_requests_share_intent_in_either_order(poc, monkeypatch, held):
    radio, _, frames, _, pool = poc
    radio.ctx.store.onboarding_progress.record(1000, usable=(
        'first', 'foundation', 'albums', 'discover', 'listening', 'radio', 'tv'))
    entered, release = Event(), Event()
    token = 'e' * 32
    if held == 'play':
        original = PlaybackCommands.play

        def hold_play(*args, **kwargs):
            entered.set()
            assert release.wait(10)
            return original(*args, **kwargs)

        monkeypatch.setattr(PlaybackCommands, 'play', hold_play)
    else:
        original = radio.recordings.start

        def hold_preparation(*args, **kwargs):
            entered.set()
            assert release.wait(10)
            return original(*args, **kwargs)

        monkeypatch.setattr(radio.recordings, 'start', hold_preparation)

    with TestClient(_app(radio)) as client, ThreadPoolExecutor(max_workers=1) as executor:
        def dispatch():
            return client.post('/play', json={'url': 'https://music.youtube.com/watch?v=v1',
                'mixed': True, 'generated': True, 'playbackId': token}).json()

        def prepare():
            return client.post('/radio/start', json={'recording_key': pool[0]['key'],
                'seed_playback_id': token, 'launch_id': f'independent-{held}'}).json()

        pending = executor.submit(dispatch if held == 'play' else prepare)
        try:
            assert entered.wait(3)
            other = (prepare if held == 'play' else dispatch)()
            assert other['ok'], other
        finally:
            release.set()
        completed = pending.result(timeout=10)
        assert completed['ok'], completed
        wait_for_preparation(radio)

    session = radio.session
    assert radio.ctx.bridge.playback_intent_current(session.playback_intent)
    requests = [frame for frame in frames if frame.get('type') == 'radio-session']
    assert requests and requests[-1]['seedPlayback'] == {'videoId': 'v1', 'playbackId': token}
    assert sum(frame['type'] == 'navigate' for frame in frames) == 1
    assert radio.ctx.bridge.now_playing is None and radio.ctx.bridge._pending == {}
