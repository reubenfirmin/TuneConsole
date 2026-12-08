"""Playback admission must precede slow local/provider playlist work."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.test_playlist_mirroring import MirrorClient, _playlist, _video, _local, settle_mirror
from yt_playlist.web.app import create_app
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN


@pytest.mark.parametrize('feature', ['mix-tape', 'on-air'])
def test_saved_play_dispatches_while_full_native_queue_is_unconfirmed(store, monkeypatch, feature):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'first', 'second')
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    entered, release = threading.Event(), threading.Event()
    reconcile = store.playlists.reconcile_mirror

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return reconcile(*args, **kwargs)

    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        if feature == 'on-air':
            started = ctx.radio.start(playlist_id=playlist)
            playlist = started['local_id']
        saved = store.playlists.device_playlist(playlist)
        monkeypatch.setattr(store.playlists, 'reconcile_mirror', held)
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
            try:
                response = client.post('/play', json={
                    'url': 'https://music.youtube.com/watch?v=first', 'mixed': True, 'generated': True,
                    'playlistId': playlist, 'occurrenceId': saved['entries'][0]['id'],
                }).json()
                assert response['ok'] and response['playback_id']
                frame = extension.receive_json()
                while frame['type'] == 'ping':
                    frame = extension.receive_json()
                assert frame['type'] == 'navigate'
                assert frame['playbackId'] == response['playback_id']
                assert 'v=first' in frame['url']
                if feature == 'on-air':
                    # A generated playlist opens from its provider playlist: one
                    # create holding only the first song preceded navigation.
                    assert 'list=PL_MIRROR_1' in frame['url'] and 'index=0' in frame['url']
                    assert remote.creations == 1
                if feature == 'on-air':
                    # The provider copy already exists, so nothing reads or
                    # confirms YouTube's playlist at all.
                    assert not entered.wait(.5)
                else:
                    assert entered.wait(5)
                # A waiting provider runs on a reader worker, leaving the
                # actual FIFO frontend writer free to admit the next action.
                assert ctx.work.submit(lambda: 'next action').result(2) == 'next action'
                assert remote.creations == (1 if feature == 'on-air' else 0)
            finally:
                release.set()
            assert ctx.work.wait(10)
            # Independent maintenance completes the same full saved order.
            assert ctx.work.start_worker(settle_mirror,
                args=(store.playlists, playlist, {account: remote})).result(5) == 'confirmed'
            assert remote.creations == 1
            assert [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']] == ['first', 'second']
            assert store.playlists.device_playlist(playlist) == saved


def test_mix_save_runs_off_frontend_queue_and_rejoins_one_launch(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('first', 'First', 'Artist', duration_s=180, available=True)
    store.tracks.upsert_track('second', 'Second', 'Artist', duration_s=180, available=True)
    app = create_app(store, lambda: {account: FakeClient()}, background_work=False)
    entered, release = threading.Event(), threading.Event()
    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        commands = ctx.generated_playlists()
        save = commands.save_playlist

        def held(*args, **kwargs):
            entered.set()
            assert release.wait(10)
            return save(*args, **kwargs)

        monkeypatch.setattr(commands, 'save_playlist', held)
        monkeypatch.setattr(ctx, 'generated_playlists', lambda: commands)
        tracks = [{'video_id': video} for video in ('first', 'second')]
        seed = client.post('/home/generate/seed', json={'tracks': tracks}).json()
        assert seed['ok'] and seed['entry']['videoId'] == 'first'
        assert not store.playlists.get_playlists()
        data = {'name': 'One mix', 'tracks': json.dumps(tracks), 'mix_card': '1', 'launch_id': 'same-launch'}
        with ThreadPoolExecutor(2) as pool:
            saving = pool.submit(client.post, '/home/generate', data=data, headers={'HX-Request': 'true'})
            try:
                assert entered.wait(5)
                repeated = pool.submit(client.post, '/home/generate', data=data, headers={'HX-Request': 'true'})
                assert ctx.work.submit(lambda: 'next action').result(2) == 'next action'
                assert client.post('/home/generate/reconcile', data={'launch_id': 'same-launch'}).json() == {'pending': True}
            finally:
                release.set()
            first, second = saving.result(10), repeated.result(10)
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json()
        assert [entry['videoId'] for entry in first.json()['entries']] == ['first', 'second']
        assert client.post('/home/generate', data=data, headers={'HX-Request': 'true'}).json() == first.json()
        assert client.post('/home/generate/reconcile', data={'launch_id': 'same-launch'}).json() == first.json()
        saved, = store.playlists.get_playlists()
        assert saved.track_count == 2


def test_obsolete_queue_worker_cannot_dispatch_after_another_play(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'first', 'second')
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    entered, release = threading.Event(), threading.Event()
    reconcile = store.playlists.reconcile_mirror

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return reconcile(*args, **kwargs)

    monkeypatch.setattr(store.playlists, 'reconcile_mirror', held)
    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        frames = []
        monkeypatch.setattr(ctx.bridge, '_queue_control', frames.append)
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}):
            occurrence = store.playlists.device_playlist(playlist)['entries'][0]['id']
            try:
                assert client.post('/play', json={'url': 'https://music.youtube.com/watch?v=first',
                    'mixed': True, 'playlistId': playlist, 'occurrenceId': occurrence}).json()['ok']
                assert entered.wait(5)
                assert client.post('/play', json={'url': 'https://music.youtube.com/watch?v=new'}).json()['ok']
            finally:
                release.set()
            assert ctx.work.wait(10)
            assert [frame['type'] for frame in frames] == ['navigate', 'navigate']
            assert frames[-1]['url'].endswith('v=new')


def test_saved_native_boundaries_preserve_a_local_successor(store, monkeypatch, tmp_path):
    account = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.create_device_playlist('Mixed queue', [
        _video(store, 'first'), _video(store, 'second'), _local(store, tmp_path),
        _video(store, 'third'), _video(store, 'fourth')], account_id=account)
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        ctx, frames = app.state.ctx, []
        queued = threading.Event()

        def capture(frame):
            frames.append(frame)
            if frame['type'] == 'radio-session':
                queued.set()

        monkeypatch.setattr(ctx.bridge, '_queue_control', capture)
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}):
            first = store.playlists.device_playlist(playlist)['entries'][0]['id']
            assert client.post('/play', json={'url': 'https://music.youtube.com/watch?v=first',
                'mixed': True, 'playlistId': playlist, 'occurrenceId': first}).json()['ok']
            assert queued.wait(10)
            assert ctx.work.wait(10)
            queues = [frame for frame in frames if frame['type'] == 'radio-session']
            assert queues
            assert all(frame['videoIds'] == ['first', 'second', 'third', 'fourth'] for frame in queues)
            assert all(frame['advanceFrom'] == {'indices': [0, 2], 'localAfter': [1], 'brandId': ''}
                       for frame in queues)


@pytest.mark.parametrize('addition', ['related', 'song', 'recording'])
def test_create_from_explicit_song_delivers_related_queue_without_extension_replies(
        store, monkeypatch, addition):
    account = store.accounts.upsert_account('main', None, True)
    _video(store, 'first')
    _video(store, 'second')
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    first_queue, expanded_queue, release = (threading.Event() for _ in range(3))
    frames = []

    def capture(frame):
        frames.append(frame)
        if frame['type'] == 'radio-session':
            (expanded_queue if len(frame['videoIds']) == 2 else first_queue).set()

    def no_completion(*args, **kwargs):
        raise AssertionError('Queue delivery must not request extension completion')

    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        monkeypatch.setattr(ctx.bridge, '_queue_control', capture)
        monkeypatch.setattr(ctx.bridge, 'request_control', no_completion)
        monkeypatch.setattr(ctx.bridge, 'request_control_sync', no_completion)
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}):
            started = client.post('/play', json={
                'url': 'https://music.youtube.com/watch?v=first', 'mixed': True}).json()
            assert started['ok']
            created = client.post('/songs/create-playlist', json={'name': 'From this song',
                'song': {'video_id': 'first', 'title': 'first', 'artist': 'first', 'duration': 180}})
            assert created.status_code == 200
            pid = int(created.json()['url'].rsplit('/', 1)[-1])
            assert first_queue.wait(10)
            assert ctx.work.wait(10)
            assert not ctx.bridge.now_playing and not hasattr(ctx.bridge, 'radio_observation')

            try:
                if addition == 'related':
                    added = client.post(f'/playlist/{pid}/add-tracks', data={
                        'suggestion': '1', 'track': json.dumps({
                            'videoId': 'second', 'title': 'second', 'artist': 'second', 'duration': 180})})
                else:
                    song = ({'recording_id': store.tracks.recording_for_source('second'), 'title': 'second'}
                            if addition == 'recording' else
                            {'video_id': 'second', 'title': 'second', 'artist': 'second', 'duration': 180})
                    added = client.post('/songs/add-to-playlist', json={'playlist_id': pid, 'song': song})
                assert added.status_code == 200
                assert expanded_queue.wait(5)
                # Desired queue delivery follows the local append and never
                # reads YouTube back or waits on the frontend FIFO.
                assert ctx.work.submit(lambda: 'next action').result(2) == 'next action'
                # The one-way add has already reached the provider copy.
                assert [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']] == ['first', 'second']
                queue = [frame for frame in frames if frame['type'] == 'radio-session'][-1]
                assert queue['playlist'] == 'PL_MIRROR_1'
                assert queue['videoIds'] == ['first', 'second']
                assert queue['seedPlayback'] == {'videoId': 'first', 'playbackId': started['playback_id']}
                assert [item['primary_video_id'] for item in
                        store.playlists.device_playlist(pid)['entries']] == ['first', 'second']
            finally:
                release.set()
            assert ctx.work.wait(10)
            # No sensor frames or command replies were delivered. Completing
            # provider work must not replay either the Play or desired queue.
            assert len([frame for frame in frames if frame['type'] == 'navigate']) == 1
            assert len([frame for frame in frames if frame['type'] == 'radio-session']) == 2
            assert not ctx.bridge.now_playing and not hasattr(ctx.bridge, 'radio_observation')


@pytest.mark.parametrize('playing', [None, 'other', 'superseded'])
def test_saving_and_adding_without_matching_explicit_play_never_starts_audio(store, monkeypatch, playing):
    account = store.accounts.upsert_account('main', None, True)
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        ctx, frames = app.state.ctx, []
        monkeypatch.setattr(ctx.bridge, '_queue_control', frames.append)
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}):
            if playing:
                selected = 'first' if playing == 'superseded' else 'other'
                assert client.post('/play', json={
                    'url': f'https://music.youtube.com/watch?v={selected}', 'mixed': True}).json()['ok']
                if playing == 'superseded':
                    assert client.post('/play', json={
                        'url': 'https://music.youtube.com/watch?v=new-choice', 'mixed': True}).json()['ok']
            created = client.post('/songs/create-playlist', json={'name': 'Just save',
                'song': {'video_id': 'first', 'title': 'first', 'duration': 180}})
            assert created.status_code == 200
            pid = int(created.json()['url'].rsplit('/', 1)[-1])
            assert client.post(f'/playlist/{pid}/add-tracks', data={'track': json.dumps({
                'videoId': 'second', 'title': 'second', 'duration': 180})}).status_code == 200
            assert ctx.work.wait(5)
            assert not [frame for frame in frames if frame['type'] == 'radio-session']
            assert len([frame for frame in frames if frame['type'] == 'navigate']) == (
                2 if playing == 'superseded' else 1 if playing else 0)
            assert remote.creations == 0


def test_mix_tape_sends_full_saved_queue_without_any_extension_reply(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    for video in ('first', 'second', 'third'):
        store.tracks.upsert_track(video, video, video, duration_s=180, available=True)
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    delivered, frames = threading.Event(), []

    def capture(frame):
        frames.append(frame)
        if frame['type'] == 'radio-session':
            delivered.set()

    def no_completion(*args, **kwargs):
        raise AssertionError('Mix Tape must not request extension completion')

    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        monkeypatch.setattr(ctx.bridge, '_queue_control', capture)
        monkeypatch.setattr(ctx.bridge, 'request_control', no_completion)
        monkeypatch.setattr(ctx.bridge, 'request_control_sync', no_completion)
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}):
            tracks = [{'video_id': video} for video in ('first', 'second', 'third')]
            seed = client.post('/home/generate/seed', json={'tracks': tracks}).json()
            assert seed['ok'] and not store.playlists.get_playlists()
            play = client.post('/play', json={
                'url': 'https://music.youtube.com/watch?v=first', 'mixed': True, 'generated': True}).json()
            assert play['ok']
            saved = client.post('/home/generate', data={
                'name': 'Complete mix', 'tracks': json.dumps(tracks), 'mix_card': '1',
                'launch_id': 'one-way-mix', 'seed_playback_id': play['playback_id']},
                headers={'HX-Request': 'true'})
            assert saved.status_code == 200
            assert [item['videoId'] for item in saved.json()['entries']] == ['first', 'second', 'third']
            assert delivered.wait(10) and ctx.work.wait(10)
            queue, = [frame for frame in frames if frame['type'] == 'radio-session']
            assert queue['playlist'] == 'PL_MIRROR_1'
            assert queue['videoIds'] == ['first', 'second', 'third']
            assert queue['seedPlayback'] == {'videoId': 'first', 'playbackId': play['playback_id']}
            playlist, = store.playlists.get_playlists()
            assert [item['primary_video_id'] for item in
                    store.playlists.device_playlist(playlist.id)['entries']] == ['first', 'second', 'third']
            assert len([frame for frame in frames if frame['type'] == 'navigate']) == 1
            assert not ctx.bridge.now_playing and not hasattr(ctx.bridge, 'radio_observation')


def test_mix_card_opens_its_created_playlist_and_the_save_adopts_it(store):
    account = store.accounts.upsert_account('main', None, True)
    for video in ('first', 'second', 'third'):
        store.tracks.upsert_track(video, video.title(), 'Artist', duration_s=180, available=True)
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    tracks = [{'video_id': video} for video in ('first', 'second', 'third')]
    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        seed = client.post('/home/generate/seed',
                           json={'tracks': tracks, 'launch_id': 'mix-one', 'name': 'Night Mix'}).json()
        entry = seed['entry']
        # The first song opens its own playlist: one create holding only it.
        assert (entry['nativePlaylist'], entry['nativeIndex']) == ('PL_MIRROR_1', 0)
        assert remote.creations == 1 and remote.writes == 0
        assert remote.playlists['PL_MIRROR_1']['title'] == 'Night Mix'
        assert [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']] == ['first']
        data = {'name': 'Night Mix', 'tracks': json.dumps(tracks), 'mix_card': '1', 'launch_id': 'mix-one'}
        saved_reply = client.post('/home/generate', data=data, headers={'HX-Request': 'true'})
        assert saved_reply.status_code == 200
        saved, = store.playlists.get_playlists()
        assert store.playlists.mirror_state(saved.id)['provider_playlist_id'] == 'PL_MIRROR_1'
        # Independent maintenance appends the rest to the same provider playlist.
        assert ctx.work.start_worker(settle_mirror,
            args=(store.playlists, saved.id, {account: remote})).result(10) == 'confirmed'
        assert remote.creations == 1
        assert [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']] == ['first', 'second', 'third']


def test_mix_card_plays_bare_song_when_playlist_creation_fails(store):
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('first', 'First', 'Artist', duration_s=180, available=True)
    remote = MirrorClient()
    remote.create_playlist = lambda *args, **kwargs: (_ for _ in ()).throw(OSError('create unavailable'))
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        seed = client.post('/home/generate/seed', json={'tracks': [{'video_id': 'first'}],
                                                        'launch_id': 'mix-two', 'name': 'Mix'}).json()
        assert seed['ok'] and seed['entry']['videoId'] == 'first'
        assert 'nativePlaylist' not in seed['entry']
