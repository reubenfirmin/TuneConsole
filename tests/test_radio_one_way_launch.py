"""Explicit On Air launch prepares and sends its queue without player feedback."""
import asyncio
from copy import deepcopy
import json
from threading import Event, Thread
import time
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from tests.home_fixture_support import returning_listener
from tests.test_playlist_mirroring import MirrorClient
from yt_playlist.core.bridge import Bridge
from yt_playlist.web.app import create_app


@pytest.fixture
def silent_extension():
    """Replace only transport; deliberately send no observations or replies."""
    bridge, frames = Bridge(), []
    loop, running = asyncio.new_event_loop(), Event()

    async def receive(frame):
        frames.append(deepcopy(frame))

    def serve():
        asyncio.set_event_loop(loop)
        loop.call_soon(running.set)
        loop.run_forever()

    thread = Thread(target=serve, name='one-way-extension-test')
    thread.start()
    assert running.wait(3)
    connection = bridge.connect(receive, loop)
    try:
        yield bridge, frames
    finally:
        bridge.disconnect(connection)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        assert not thread.is_alive()
        loop.close()


def _wait_for(predicate, message, *, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.01)
    assert predicate(), message


def test_seed_post_prepares_all_streams_and_native_queue_without_feedback(
        store, monkeypatch, silent_extension):
    returning_listener(store, 'radio')
    account = store.accounts.upsert_account('Main', None, True)
    for index in range(24):
        store.tracks.upsert_track(f'one-way-{index:02d}', f'Song {index}',
            f'Artist {index}', duration_s=180, available=True)
    pool = store.radio_catalog.starter_library_tracks(600)
    seed, token = pool[0], 'a' * 32
    provider = MirrorClient()
    bridge, frames = silent_extension
    app = create_app(store, lambda: {account: provider}, bridge=bridge, background_work=False)

    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        # Keep queue membership deterministic while exercising the real
        # candidate model, four stream workers, playlist saves and dispatch.
        def next_recording(view):
            selected = {track['key'] for track in view.selected}
            return next((track for track in pool if track['key'] not in selected), None)

        monkeypatch.setattr(radio.policy, 'next_track', next_recording)
        transitions, acknowledgements = Mock(), Mock()
        monkeypatch.setattr(radio, 'recording_transition', transitions)
        monkeypatch.setattr(bridge, 'request_control', acknowledgements)
        monkeypatch.setattr(bridge, 'request_control_sync', acknowledgements)
        assert bridge.now_playing is None and bridge.now_playing_seen_at is None

        response = client.post('/radio/start', json={
            'recording_key': seed['key'], 'seed_playback_id': token,
            'launch_id': 'one-way-launch'})
        assert response.status_code == 200
        started = response.json()
        assert started['ok'] and started['app_owned'], started
        session = radio.session

        def useful_output():
            playlist = store.playlists.device_playlist(started['local_id'])
            branches = radio.status()['directions']
            return (len(playlist['entries']) == 3 and len(branches) == 4
                    and all(branch['tracks'] for branch in branches)
                    and any(frame.get('type') == 'radio-session'
                            and len(frame.get('videoIds', ())) == 3 for frame in frames))

        _wait_for(useful_output, 'Launch did not publish four streams and current plus two without feedback')
        saved = store.playlists.device_playlist(started['local_id'])
        assert [entry['identity_key'] for entry in saved['entries']] == [track['key'] for track in pool[:3]]
        expected_videos = [track['video_id'] for track in pool[:3]]
        queue_frames = [frame for frame in frames if frame.get('type') == 'radio-session']
        complete = next(frame for frame in queue_frames if frame['videoIds'] == expected_videos)
        mirror = store.youtube.mirror_state(started['local_id'])
        assert complete['playlist'] == mirror['provider_playlist_id']
        assert complete['seedPlayback'] == {'videoId': seed['video_id'], 'playbackId': token}
        assert 'id' not in complete
        assert all(frame.get('type') != 'navigate' for frame in frames), 'Attaching the queue replayed the seed'

        # Exercise repeated real maintenance turns after publication. An absent
        # reply cannot cause the application to resend the same desired queue.
        for _ in range(3):
            radio.work.coordinator.submit(lambda: radio.playback.sync(radio._delivery(session))).result(5)
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), bridge._loop).result(3)
        queue_frames = [frame for frame in frames if frame.get('type') == 'radio-session']
        signatures = [json.dumps(frame, sort_keys=True) for frame in queue_frames]
        assert len(signatures) == len(set(signatures)), queue_frames
        assert sum(frame['videoIds'] == expected_videos for frame in queue_frames) == 1
        transitions.assert_not_called()
        acknowledgements.assert_not_called()
        assert bridge.now_playing is None and bridge.now_playing_seen_at is None
        assert bridge._pending == {}
        assert session.heard == [] and session.position == -1
        assert store.history.play_events_since(0) == []


def _seed_app(store, silent_extension, provider):
    returning_listener(store, 'radio')
    account = store.accounts.upsert_account('Main', None, True)
    for index in range(24):
        store.tracks.upsert_track(f'one-way-{index:02d}', f'Song {index}',
            f'Artist {index}', duration_s=180, available=True)
    pool = store.radio_catalog.starter_library_tracks(600)
    bridge, frames = silent_extension
    app = create_app(store, lambda: {account: provider}, bridge=bridge, background_work=False)
    return app, bridge, frames, pool


def test_seed_opens_its_own_created_playlist_and_start_adopts_it(store, silent_extension):
    provider = MirrorClient()
    app, bridge, frames, pool = _seed_app(store, silent_extension, provider)
    seed = pool[0]
    with TestClient(app, base_url='http://localhost') as client:
        playlists = store.youtube
        reply = client.post('/radio/seed', json={'recording_key': seed['key']}).json()
        assert reply['ok'], reply
        entry, local_id = reply['entry'], reply['seed_playlist_id']
        # The one create already holds the seed; no readback or ack happened.
        assert provider.creations == 1 and provider.writes == 0
        assert [t['videoId'] for t in provider.playlists['PL_MIRROR_1']['tracks']] == [seed['video_id']]
        assert entry['playlistId'] == local_id and type(entry['occurrenceId']) is int
        context = playlists.occurrence_playback_context(local_id, entry['occurrenceId'], seed['video_id'])
        assert context == {'provider_id': 'PL_MIRROR_1', 'index': 0}
        # A different song cannot borrow that playlist context.
        assert playlists.occurrence_playback_context(local_id, entry['occurrenceId'], 'someone-else') is None

        started = client.post('/radio/start', json={
            'recording_key': seed['key'], 'seed_playback_id': 'b' * 32, 'launch_id': 'seed-first',
            'seed_playlist_id': local_id}).json()
        assert started['ok'] and started['local_id'] == local_id, started
        _wait_for(lambda: len(store.playlists.device_playlist(local_id)['entries']) == 3,
                  'Current plus two did not reach the same saved playlist')
        _wait_for(lambda: any(frame.get('type') == 'radio-session' and len(frame.get('videoIds', ())) == 3
                              for frame in frames), 'The three-song queue was not sent to the extension')
        assert provider.creations == 1, 'Launch created a second provider playlist'
        queue = next(f for f in frames if f.get('type') == 'radio-session' and len(f.get('videoIds', ())) == 3)
        assert queue['playlist'] == 'PL_MIRROR_1' and queue['videoIds'][0] == seed['video_id']
        assert all(frame.get('type') != 'navigate' for frame in frames)


def test_lost_create_response_plays_bare_seed_and_never_creates_twice(store, silent_extension):
    provider = MirrorClient()
    provider.fail_after_create = True
    app, bridge, frames, pool = _seed_app(store, silent_extension, provider)
    seed = pool[0]
    with TestClient(app, base_url='http://localhost') as client:
        reply = client.post('/radio/seed', json={'recording_key': seed['key']}).json()
        assert reply['ok'], reply
        local_id, entry = reply['seed_playlist_id'], reply['entry']
        # Audio is never blocked: the saved local playlist exists and the entry
        # simply carries no native context until a provider ID is known.
        assert store.youtube.occurrence_playback_context(local_id, entry['occurrenceId'], seed['video_id']) is None
        assert provider.creations == 1
        # The ordinary mirror pass adopts the marked create instead of creating again.
        outcome = store.youtube.reconcile_mirror(local_id, {store.accounts.get_accounts()[0].id: provider})
        assert provider.creations == 1, outcome
        started = client.post('/radio/start', json={
            'recording_key': seed['key'], 'seed_playback_id': 'c' * 32, 'launch_id': 'lost-create',
            'seed_playlist_id': local_id}).json()
        assert started['ok'] and started['local_id'] == local_id
        assert provider.creations == 1


def test_start_ignores_a_seed_playlist_that_is_not_the_clicked_song(store, silent_extension):
    provider = MirrorClient()
    app, bridge, frames, pool = _seed_app(store, silent_extension, provider)
    with TestClient(app, base_url='http://localhost') as client:
        other = client.post('/radio/seed', json={'recording_key': pool[1]['key']}).json()
        started = client.post('/radio/start', json={
            'recording_key': pool[0]['key'], 'seed_playback_id': 'd' * 32, 'launch_id': 'wrong-seed',
            'seed_playlist_id': other['seed_playlist_id']}).json()
        assert started['ok'], started
        assert started['local_id'] != other['seed_playlist_id']
