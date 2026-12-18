import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import threading
import time
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from fastapi import FastAPI
from yt_playlist.core.bridge import Bridge
from yt_playlist.web.routes.bridge import build as build_bridge_route, EXTENSION_ORIGIN


def _library_app(store, *, bridge=None, clients=dict, now_fn=lambda: 1234.0):
    """Persistence checks use the same journal, coordinator and drain as the app."""
    from yt_playlist.web.app import create_app

    return create_app(store, clients, bridge=bridge, now_fn=now_fn, background_work=False)


def _wait_for(predicate, *, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.002)
    assert predicate()


def _ws_barrier(ws, bridge, *, timeout=3):
    """Synchronize with the WS receiver loop via an ordered bridge.execute round-trip."""
    done = threading.Event()
    errors = []

    def probe():
        try:
            bridge.execute('GET', 'https://music.youtube.com/youtubei/v1/browse', None, timeout=timeout)
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    worker = threading.Thread(target=probe, daemon=True)
    worker.start()
    request = _receive_json(ws, timeout=timeout)
    # Queue updates and Stop are one-way controls. They can arrive before
    # the probe on a joined radio session and need no reply.
    while request.get('type') == 'radio-session' and 'id' not in request:
        request = _receive_json(ws, timeout=timeout)
    ws.send_json({'id': request['id'], 'status': 200, 'body': '{}'})
    assert done.wait(timeout), 'WS barrier did not complete'
    assert not errors, errors[0]


def _fake_bridge_clock(monkeypatch, start=100.0):
    from types import SimpleNamespace
    from yt_playlist.core import bridge as core_bridge
    from yt_playlist.web.routes import bridge as route

    clock = [start]
    fake = SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0])
    monkeypatch.setattr(route, 'time', fake)
    monkeypatch.setattr(core_bridge, 'time', fake)
    return clock


def _receive_json(ws, *, timeout=3):
    # Starlette's public receive_json has no deadline. Bound the same receive
    # operation so a missing command fails without leaving this test waiting
    # for the keepalive frame or requiring an interrupted pytest process.
    pending = ws.portal.start_task_soon(ws._send_rx.receive)
    try:
        message = pending.result(timeout)
    finally:
        pending.cancel()
    ws._raise_on_close(message)
    return json.loads(message['text'])


def _send_at(ws, bridge, clock, at, frame, sequence):
    # An ordered bridge barrier proves the receiver loop consumed `frame` under
    # `clock[0]` before advancing the test clock. Worker accounting also reads
    # the app clock, so consuming a timestamp iterator in now_fn would assign
    # observation times according to unrelated worker scheduling.
    if at is not None:
        clock[0] = at
    ws.send_json(frame)
    _ws_barrier(ws, bridge)


@pytest.fixture(autouse=True)
def _close_standalone_bridge_workers(monkeypatch):
    """Bare transport routers still own and must join their connection worker."""
    contexts = []
    original = build_bridge_route

    def build(ctx, **kwargs):
        contexts.append(ctx)
        return original(ctx, **kwargs)

    monkeypatch.setattr(__name__ + '.build_bridge_route', build)
    yield
    for ctx in contexts:
        if (work := getattr(ctx, 'work', None)) is not None:
            work.close_admission()
            if (stop_workers := getattr(getattr(ctx, 'radio', None), 'stop_workers', None)) is not None:
                stop_workers()
            work.coordinator.shutdown()
            assert work.wait(5), work.active
            assert work.coordinator.join(5)


class _FakeSettings:
    """Minimal store stub: just enough get_setting/set_setting for the WS route's pairing flag."""
    def __init__(self):
        self.settings = {}

    def get_setting(self, key, default=None):
        return self.settings.get(key, default)

    def set_setting(self, key, value):
        self.settings[key] = value


class _FakeStore:
    activity_paused = False

    def __init__(self):
        self._lock = threading.RLock()
        self.settings = _FakeSettings()

    def read_view(self):
        return nullcontext(self)


def _app(bridge):
    app = FastAPI()
    ctx = type("C", (), {"bridge": bridge, "store": _FakeStore()})()
    app.include_router(build_bridge_route(ctx))
    return app


def test_native_output_end_from_running_receiver_reaches_queue_observer():
    bridge = Bridge()
    with TestClient(_app(bridge)).websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
        video = 'a1234567890'
        bridge.send_control({'type': 'navigate', 'url': f'https://music.youtube.com/watch?v={video}',
                             'playbackId': 'current-playback'})
        assert ws.receive_json()['type'] == 'navigate'
        bridge.now_playing = {'video_id': video, 'playback_id': None, 'output_ready': True}
        bridge.now_playing_seen_at = time.monotonic()
        ws.send_json({'type': 'pevent', 'kind': 'ended', 'videoId': video, 'outputEnded': True})
        _ws_barrier(ws, bridge)
        assert bridge.last_track_end == {'sequence': 1, 'video_id': video, 'playback_id': 'current-playback'}


@pytest.mark.parametrize('latest_video', ['a1234567890', 'b1234567890'])
def test_native_end_survives_the_final_presence_update(latest_video):
    bridge = Bridge()
    with TestClient(_app(bridge)).websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
        video = 'a1234567890'
        bridge.send_control({'type': 'navigate', 'url': f'https://music.youtube.com/watch?v={video}',
                             'playbackId': 'current-playback'})
        assert ws.receive_json()['type'] == 'navigate'
        ws.send_json({'type': 'now-heartbeat', 'title': 'First song', 'videoId': video,
                      'outputReady': True, 'videoVerified': True, 'paused': False})
        _ws_barrier(ws, bridge)
        assert bridge.now_playing['video_id'] == video and bridge.now_playing['output_ready']
        # The final heartbeat can reach the server before the native ended event.
        # That snapshot describes stopped output or YouTube's next song.
        ws.send_json({'type': 'now-heartbeat', 'title': 'Final presence', 'videoId': latest_video,
                      'outputReady': False, 'videoVerified': True, 'paused': True})
        ws.send_json({'type': 'pevent', 'kind': 'ended', 'videoId': video, 'outputEnded': True})
        _ws_barrier(ws, bridge)
        assert bridge.last_track_end == {'sequence': 1, 'video_id': video, 'playback_id': 'current-playback'}


@pytest.mark.parametrize('event', ['now-heartbeat', 'state'])
def test_player_status_distinguishes_completion_from_pause(event):
    bridge = Bridge()
    with TestClient(_app(bridge)) as client, client.websocket_connect(
            '/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
        ws.send_json({'type': 'now-heartbeat', 'title': 'First song', 'videoId': 'a1234567890',
                      'outputReady': True, 'videoVerified': True, 'paused': False, 'ended': False})
        frame = {'title': 'First song', 'videoId': 'a1234567890', 'paused': True}
        if event == 'state':
            frame.update(type='pevent', kind='state', state='paused')
        else:
            frame.update(type='now-heartbeat', outputReady=False, videoVerified=True)
        for ended in (True, False):
            ws.send_json({**frame, 'ended': ended})
            _ws_barrier(ws, bridge)
            playing = client.get('/bridge/status').json()['now_playing']
            assert playing['ended'] is ended and playing['paused']
            assert client.get('/bridge/status').json()['last_end'] is None


def test_terminal_resumable_player_survives_the_short_active_presence_window(monkeypatch):
    clock = _fake_bridge_clock(monkeypatch, 500.0)
    bridge = Bridge()
    with TestClient(_app(bridge)) as client, client.websocket_connect(
            '/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
        ws.send_json({'type': 'now-heartbeat', 'title': 'Second song', 'videoId': 'a1234567890',
                      'playbackId': 'a' * 32, 'outputReady': False,
                      'videoVerified': True, 'paused': True, 'ended': True})
        _ws_barrier(ws, bridge)
        assert bridge.resumable_player['ended'] is True
        bridge.now_playing = None
        bridge.now_playing_seen_at = None
        clock[0] += 10
        status = client.get('/bridge/status').json()
        assert status['now_playing'] is None
        assert status['resumable_player']['playback_id'] == 'a' * 32
        assert 10 <= status['resumable_player']['snapshot_age'] < 300
        assert status['last_end'] is None
        assert status['resumable_player']['ended'] is True

        clock[0] += 291
        assert client.get('/bridge/status').json()['resumable_player']['snapshot_age'] >= 300


@pytest.mark.parametrize("starting", [False, True])
def test_status_attributes_saved_radio_before_controller_reattaches(store, starting):
    from types import SimpleNamespace
    from yt_playlist.web.radio_session import PlaylistRadio

    from tests.test_playlist_mirroring import MirrorClient, settle_mirror

    bridge = Bridge()
    iid = store.accounts.upsert_account('main', None, True)
    tid = store.tracks.upsert_track('v1', 'Playing song', 'Artist', None, 200)
    rec = store.tracks.recording_for_source('v1')
    key = store.conn.execute('SELECT r.identity_key FROM recordings r JOIN track_sources s '
                             'ON s.recording_id=r.id WHERE s.video_id=?', ('v1',)).fetchone()[0]
    local_id = store.playlists.create_device_playlist(
        'Radio Session', [(tid, rec, None)], account_id=iid, generated=True, now=1)
    mirror = MirrorClient()
    assert settle_mirror(store.youtube, local_id, {iid: mirror}) == 'confirmed'
    remote_id = store.playlists.get_playlist(local_id).provider_playlist_id
    bridge.now_playing = {"title": "Playing song", "artist": "Artist", "video_id": "v1",
                          "playlist_ytm_id": remote_id, "paused": False}
    bridge.now_playing_seen_at = time.monotonic()
    track = {"video_id": "v1", "key": key, "recording_id": rec}
    state = {
        "episode_id": "saved-radio", "identity": None, "app_owned": True, "local_id": local_id,
        "version": 2, "phase": "preparing" if starting else "playing",
        "playlist": None, "title": "Radio Session", "tracks": [track],
        "initial_tracks": [track] if starting else [],
    }
    store.radio_checkpoints.save(json.dumps(state), expected=None)
    ctx = SimpleNamespace(bridge=bridge, store=store)
    ctx.radio = PlaylistRadio(ctx)
    assert ctx.radio.session is None and not ctx.radio.active
    app = FastAPI()
    app.include_router(build_bridge_route(ctx))
    with TestClient(app).websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}):
        report = TestClient(app).get("/bridge/status").json()
    assert report["radio"] is True
    assert report["radio_ready"] is (not starting)
    assert report["now_playing"]["source"]["kind"] == "radio"


def test_status_reuses_each_admitted_reader_for_radio_checkpoint(file_backed_store, monkeypatch):
    from types import SimpleNamespace

    from yt_playlist.core import db_reads
    from yt_playlist.web.radio_session import PlaylistRadio

    ctx = SimpleNamespace(bridge=Bridge(), store=file_backed_store)
    ctx.radio = PlaylistRadio(ctx)
    assert ctx.radio.session is None
    state = ctx.radio.state
    concurrent = 4
    admitted = threading.Barrier(concurrent, timeout=5)

    def concurrent_state(*, reader=None):
        assert reader is not None
        admitted.wait()
        return state(reader=reader)

    monkeypatch.setattr(ctx.radio, 'state', concurrent_state)
    monkeypatch.setattr(db_reads, 'READ_SECONDS', 1.5)
    app = FastAPI()
    app.include_router(build_bridge_route(ctx))
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=concurrent) as pool:
        calls = [pool.submit(client.get, '/bridge/status') for _ in range(concurrent)]
        responses = [call.result(timeout=5) for call in calls]
    assert all(response.status_code == 200 and response.json()['radio'] is False for response in responses)


def test_our_extension_origin_connects_and_round_trips():
    bridge = Bridge()
    client = TestClient(_app(bridge))
    with client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        # A worker thread calls execute(); the WS side (this test) plays the extension.
        out = {}

        def call():
            out["res"] = bridge.execute("POST", "https://music.youtube.com/youtubei/v1/browse", {"b": 1}, timeout=5)

        t = threading.Thread(target=call)
        t.start()
        frame = ws.receive_json()
        assert frame["body"] == {"b": 1}
        ws.send_json({"id": frame["id"], "status": 200, "body": json.dumps({"ok": True}),
                      "timeZone": "America/Costa_Rica",
                      "headers": {"retry-after": "120", "authorization": "secret", "set-cookie": "secret"}})
        t.join(timeout=5)
        assert out["res"] == (200, json.dumps({"ok": True}))
        assert out["res"].headers == {"Retry-After": "120"}
        assert bridge.source_timezone == "America/Costa_Rica"


def test_wrong_origin_rejected():
    # A web page cannot forge the Origin header, so a non-extension origin must be refused. This is
    # what keeps a random localhost-probing site from driving the bridge.
    bridge = Bridge()
    client = TestClient(_app(bridge))
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/bridge/ws", headers={"origin": "https://evil.example"}) as ws:
            ws.receive_json()


def test_extension_connection_wakes_sync_after_pairing_and_auth_reset(store):
    wake = threading.Event()
    account = store.accounts.upsert_account('Main', 'brand', True)
    app = _library_app(store)
    ctx = app.state.ctx
    ctx.flag_auth_expired(account, 'Main')
    with TestClient(app) as client:
        # Register an actual maintenance turn, initially not due. Connecting
        # must bring it forward through BackgroundJobs.wake, not a fake event.
        ctx.background_jobs.register('library sync', wake.set, 30, delay=30)
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}):
            assert wake.wait(3)
            assert store.settings.get_setting('bridge_paired') == '1'
            assert ctx.auth_expired == {}


def test_dev_extension_origin_accepted():
    # An unpacked load of extension/ derives a different id than the store build (manifest `key`
    # vs the store's signing key); both are first-party, so both origins must connect.
    from yt_playlist.web.routes.bridge import EXTENSION_ORIGINS
    dev = next(o for o in EXTENSION_ORIGINS if o != EXTENSION_ORIGIN)
    bridge = Bridge()
    client = TestClient(_app(bridge))
    with client.websocket_connect("/bridge/ws", headers={"origin": dev}):
        assert bridge.connected


def test_missing_origin_rejected():
    bridge = Bridge()
    client = TestClient(_app(bridge))
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/bridge/ws") as ws:
            ws.receive_json()


def test_play_frame_persists_event(store):
    # #75 a play frame updates now_playing AND lands in play_events with identity attribution
    s = store
    s.accounts.upsert_account("main", None, True)
    bridge = Bridge()
    app = _library_app(s, bridge=bridge)
    with TestClient(app) as client, client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        ws.send_json({"type": "play", "title": "Song", "artist": "Artist", "thumbnail": "",
                      "likeStatus": "INDIFFERENT", "videoId": "v1",
                      "playlist": "PLabc", "brandId": ""})
        _wait_for(lambda: bool(s.history.play_events_since(0)), timeout=5)
    evs = s.history.play_events_since(0)
    assert len(evs) == 1
    assert evs[0]["video_id"] == "v1" and evs[0]["playlist_ytm_id"] == "PLabc"


def test_state_pevent_updates_now_playing_paused_flag():
    # #97 a "state" pevent (posted on the video element's pause/play) flips now_playing["paused"]
    # without waiting for a fresh "play" frame.
    bridge = Bridge()
    client = _app(bridge)
    with TestClient(client).websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        ws.send_json({"type": "play", "title": "Song", "artist": "Artist", "thumbnail": "",
                      "likeStatus": "INDIFFERENT", "videoId": "v1"})
        _ws_barrier(ws, bridge)
        assert bridge.now_playing["paused"] is False

        ws.send_json({"type": "pevent", "kind": "state", "state": "paused", "videoId": "v1",
                      "position": 1.0, "duration": 2.0, "playlist": "", "brandId": ""})
        _ws_barrier(ws, bridge)
        assert bridge.now_playing["paused"] is True

        ws.send_json({"type": "pevent", "kind": "state", "state": "playing", "videoId": "v1",
                      "position": 1.0, "duration": 2.0, "playlist": "", "brandId": ""})
        _ws_barrier(ws, bridge)
        assert bridge.now_playing["paused"] is False

        # Defense-in-depth (review hardening): a state event stale-tagged with the PREVIOUS track's
        # videoId during a transition must not flip the current track's paused state.
        ws.send_json({"type": "pevent", "kind": "state", "state": "paused", "videoId": "vOLD",
                      "position": 1.0, "duration": 2.0, "playlist": "", "brandId": ""})
        ws.send_json({"type": "pevent", "kind": "state", "state": "paused", "videoId": "v1",
                      "position": 1.0, "duration": 2.0, "playlist": "", "brandId": ""})
        _ws_barrier(ws, bridge)
        # Re-check with only a mismatched frame: the barrier proves the socket
        # loop consumed the vOLD frame without applying it.
        ws.send_json({"type": "pevent", "kind": "state", "state": "playing", "videoId": "vOLD",
                      "position": 1.0, "duration": 2.0, "playlist": "", "brandId": ""})
        _ws_barrier(ws, bridge)
        assert bridge.now_playing["paused"] is True   # mismatched frame ignored, still paused


def test_bye_pevent_clears_now_playing():
    # #97 the YTM tab going away means nothing is playing anymore, same as a bridge disconnect.
    bridge = Bridge()
    with TestClient(_app(bridge)).websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        ws.send_json({"type": "play", "title": "Song", "artist": "Artist", "thumbnail": "",
                      "likeStatus": "INDIFFERENT", "videoId": "v1"})
        _ws_barrier(ws, bridge)
        assert bridge.now_playing is not None

        ws.send_json({"type": "pevent", "kind": "bye", "videoId": "v1",
                      "position": 1.0, "duration": 2.0, "playlist": "", "brandId": ""})
        _ws_barrier(ws, bridge)
        assert bridge.now_playing is None


def test_now_playing_heartbeat_refreshes_presence_without_replacing_track(monkeypatch):
    clock = _fake_bridge_clock(monkeypatch, 10.0)
    bridge = Bridge()
    with TestClient(_app(bridge)).websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        ws.send_json({"type": "play", "title": "Song", "artist": "Artist", "thumbnail": "",
                      "likeStatus": "INDIFFERENT", "videoId": "v1", "paused": True})
        _ws_barrier(ws, bridge)
        original = bridge.now_playing
        assert bridge.now_playing_seen_at == 10.0

        clock[0] = 15.0
        ws.send_json({"type": "now-heartbeat", "deck": "unknown"})
        _ws_barrier(ws, bridge)

        assert bridge.now_playing is original
        assert bridge.now_playing_seen_at == 15.0


def test_rich_now_playing_heartbeat_restores_expired_ui_without_recording_play(store):
    """A throttled YTM page may miss the eight-second presence window during an audio-device
    switch. Its next deduplicated heartbeat must rebuild Now Playing without entering the play
    persistence path."""
    store.accounts.upsert_account("main", None, True)
    bridge = Bridge()
    app = _library_app(store, bridge=bridge)
    with TestClient(app, base_url='http://localhost') as client, client.websocket_connect(
            "/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        assert bridge.now_playing is None
        ws.send_json({"type": "now-heartbeat", "deck": "unknown", "title": "Recovered",
                      "artist": "Artist", "thumbnail": "art", "likeStatus": "LIKE",
                      "videoId": "v-recovered", "playlist": "OLAK5uy_album",
                      "albumBrowseId": "MPRE_album", "paused": False})
        _ws_barrier(ws, bridge)
        assert bridge.now_playing == {
            "title": "Recovered", "artist": "Artist", "thumbnail": "art",
            "likeStatus": "LIKE", "video_id": "v-recovered", "paused": False,
            "metadata_verified": None,
            "position": None, "duration": None, "duration_verified": False,
            "playlist_ytm_id": "OLAK5uy_album", "album_browse_id": "MPRE_album",
        }
        assert store.history.play_events_since(0) == []


@pytest.mark.parametrize('restart,targeted', [(False, True), (True, False), (True, True)],
                         ids=['joined', 'before-join', 'before-join-episode'])
def test_native_radio_only_counts_reports_received_before_stop(
        file_backed_store, monkeypatch, restart, targeted):
    from contextlib import ExitStack
    from tests.radio_session_support import wait_for_preparation
    from tests.test_playlist_mirroring import MirrorClient, _playlist, settle_mirror
    from yt_playlist.library import live_plays

    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    videos = ['radioSong01', 'radioSong02', 'radioSong03']
    source = _playlist(store, account, *videos)
    clients, clock = {account: MirrorClient()}, [1000.]
    entered, release = threading.Event(), threading.Event()
    handle = live_plays.handle_play_event

    def open_radio(stack):
        app = _library_app(store, clients=lambda: clients, now_fn=lambda: clock[0])
        return stack.enter_context(TestClient(app, base_url='http://127.0.0.1:8123')), app.state.ctx

    def hold_first(context, body, at):
        if body['videoId'] == videos[0]:
            entered.set()
            assert release.wait(20)
        return handle(context, body, at)

    monkeypatch.setattr(live_plays, 'handle_play_event', hold_first)
    with ExitStack() as stack:
        client, ctx = open_radio(stack)
        radio = ctx.radio
        monkeypatch.setattr(radio.policy, 'next_track', lambda _: None)
        info = radio.start(playlist_id=source)
        assert radio.rotate_recording(info['episode_id'], info['entries'][0]['occurrenceId'])['ok']
        wait_for_preparation(radio)
        assert settle_mirror(store.youtube, info['local_id'], clients) == 'confirmed'
        provider = store.playlists.get_playlist(info['local_id']).provider_playlist_id
        assert provider in store.radio_checkpoints.protected_app_mirrors()
        assert provider not in store.playlists.radio_playlist_ids()
        if restart:
            stack.close()
            client, ctx = open_radio(stack)
            assert ctx.radio.session is None
        native = dict(type='pevent', kind='native-playing', playlist='RDAMPL' + provider,
                      activePlayback=True, brandKnown=True, brandId='', playingSource='media-event')
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
            try:
                ws.send_json(dict(type='play', videoId=videos[0], title=videos[0], artist='Artist',
                                  playlist=provider, brandKnown=True, brandId=''))
                assert entered.wait(5)
                _send_at(ws, ctx.bridge, clock, 1050., dict(native, videoId=videos[1], playingAt=1050000), 1)
                clock[0] = 1080.
                stop = {'episode_id': info['episode_id']} if targeted else {}
                stopped = client.post('/radio/stop', json=stop).json()
                assert stopped['ok'] and not stopped['active']
                _send_at(ws, ctx.bridge, clock, 1090., dict(native, videoId=videos[2], playingAt=1090000), 2)
                ctx.work.command(lambda: None)
                assert provider not in store.radio_checkpoints.protected_app_mirrors()
            finally:
                release.set()
        _wait_for(lambda: not store.playback_feedback.pending(), timeout=15)
        assert [(row['video_id'], row['played_at']) for row in store.history.play_events_since(0)] == [
            (videos[0], 1000.), (videos[1], 1050.)]


@pytest.mark.parametrize('on_air', [True, False], ids=['on-air', 'mix-tape'])
def test_native_radio_starts_fill_gaps_in_continuous_listening(store, monkeypatch, on_air):
    from yt_playlist.composition import listening_composition as layers

    monkeypatch.setenv('TZ', 'UTC')
    account = store.accounts.upsert_account('main', None, True)
    playlist = 'PL_session'
    playlist_id = store.playlists.upsert_playlist(account, playlist, 'On Air' if on_air else 'Mix Tape',
                                                  11, 'queue', 10000.)
    store.playlists.mark_generated_playlist(playlist)
    if on_air:
        store.radio_checkpoints.remember_playlists([playlist], account)

    frames, members = [], []
    for index in range(11):
        at = 10000. + 210 * index
        video = f'v{index:010d}'
        title = f'Song {index}'
        members.append(store.tracks.upsert_track(video, title, 'Artist', None, 200))
        shared = {'videoId': video, 'playlist': 'RDAMPL' + playlist, 'brandKnown': True}
        play = {**shared, 'type': 'play', 'title': title, 'artist': 'Artist', 'timeZone': 'UTC'}
        native = {**shared, 'type': 'pevent', 'kind': 'native-playing', 'activePlayback': True,
                  'playingAt': int(at * 1000), 'playingSource': 'media-event'}
        if not on_air or index not in (6, 7):
            frames.append((at, play))
        else:
            frames.append((at, native))
            if index == 7:
                frames.append((at + 5, play))
        if index < 10:
            frames.append((at + 30, {**shared, 'type': 'pevent', 'kind': 'tick',
                                     'position': 30., 'duration': 200.}))
            frames.append((at + 200, {**shared, 'type': 'pevent', 'kind': 'bye',
                                      'position': 200., 'duration': 200., 'continuation': True}))

    # A provider URL alone supplies no saved membership. Retain the actual
    # generated queue so attribution can validate every observed occurrence.
    store.playlists.set_playlist_tracks(playlist_id, members)

    # A native start is only evidence when the reporting tab owns playback and is audible.
    for index, changes in enumerate(({'activePlayback': False}, {'muted': True}, {'brandKnown': False},
                                     {'playlist': 'PL_unrelated'}), 11):
        video = f'v{index:010d}'
        store.tracks.upsert_track(video, f'Song {index}', 'Artist', None, 200)
        timestamp = at + 5 if 'playlist' in changes else None
        frames.append((timestamp, {**native, 'videoId': video, **changes}))

    clock = [10000.0]
    app = _library_app(store, now_fn=lambda: clock[0])
    bridge = app.state.ctx.bridge
    with TestClient(app) as client:
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
            for sequence, (timestamp, frame) in enumerate(frames, 1):
                _send_at(ws, bridge, clock, timestamp, frame, sequence)
        # Socket shutdown joins the history writer. Keep the app running until
        # the worker has applied every record, including any five-second retry.
        _wait_for(lambda: not store.playback_feedback.pending(), timeout=15)
        assert len(store.history.play_events_since(0)) == 11

    now = at + 10
    observed = layers.observed_layer_plays(store, now)
    assert len(observed.current) == len(observed.today) == 11
    assert observed.current == observed.today
    history = store.history.listening_window_plays(10000., now)
    assert [row['video_id'] for row in history] == [f'v{index:010d}' for index in range(11)]
    assert all(row['live'] and row['generated'] for row in history), [
        (row['video_id'], row['playlist_ytm_id'], row['live'], row['generated']) for row in history]
    eligible = layers.layer_plays(store, now)
    if on_air:
        assert eligible.current == eligible.today == {}
        assert eligible.current_weights == eligible.today_weights == {}
    else:
        assert len(eligible.current) == 10
        assert eligible.today == eligible.today_weights == {}
        assert set(eligible.current_weights.values()) == {.5}


def test_bridge_keeps_two_confirmed_same_song_occurrences_in_now_and_today(store, monkeypatch):
    from types import SimpleNamespace

    from yt_playlist.composition import listening_composition as layers
    from yt_playlist.rec.group_viz import listening_windows

    monkeypatch.setenv('TZ', 'UTC')
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('replay-id', 'Replay song', 'Artist', None, 200)
    store.playlists.set_playlist_group('PL_REPLAY', 'Generated')
    store.playlists.mark_generated_playlist('PL_REPLAY')
    clock = [1000.0]
    app = _library_app(store, now_fn=lambda: clock[0])
    bridge = app.state.ctx.bridge
    play = {'type': 'play', 'title': 'Replay song', 'artist': 'Artist',
            'videoId': 'replay-id', 'playlist': 'PL_REPLAY', 'brandKnown': True,
            'brandId': '', 'videoVerified': True, 'metadataVerified': True, 'timeZone': 'UTC'}
    ended = {'type': 'pevent', 'kind': 'ended', 'videoId': 'replay-id',
             'playlist': 'PL_REPLAY', 'position': 200, 'duration': 200,
             'outputEnded': True, 'brandKnown': True, 'brandId': ''}
    with TestClient(app) as client, client.websocket_connect(
            '/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
        for sequence, (timestamp, frame) in enumerate(zip(
                (1000.0, 1030.0, 1200.0, 1205.0, 1230.0), (play, play, ended, play, play)), 1):
            _send_at(ws, bridge, clock, timestamp, frame, sequence)
        _wait_for(lambda: len(store.history.play_events_since(0)) >= 2, timeout=2)

    events = store.history.play_events_since(0)
    assert [(row['played_at'], row['playlist_ytm_id']) for row in events] == [
        (1000.0, 'PL_REPLAY'), (1205.0, 'PL_REPLAY')]
    assert [row['generated'] for row in store.history.listening_window_plays(0, 1230.0)] == [True, True]
    assert [(row['kind'], row['at']) for row in store.player_events.player_events_since(0)] == [
        ('listen_start', 1000.0), ('ended', 1200.0), ('listen_start', 1205.0)]
    observed = layers.observed_layer_plays(store, 1230.0)
    assert (observed.current_count, observed.today_count) == (2, 2)
    assert len(observed.current) == len(observed.today) == 1  # Scoring still uses one recording.
    display = listening_windows(store, 1230.0, None)
    assert (display['now']['heard'], display['session']['heard']) == (2, 2)


def test_native_queue_restart_keeps_both_sources_but_metadata_change_merges(store, monkeypatch):
    from types import SimpleNamespace

    from yt_playlist.composition import listening_composition as layers

    monkeypatch.setenv('TZ', 'UTC')
    account = store.accounts.upsert_account('main', None, True)
    video = 'q1234567890'
    store.tracks.upsert_track(video, 'Replay song', 'Artist', None, 200)
    store.playlists.set_playlist_group('PL2', 'Generated')
    store.playlists.mark_generated_playlist('PL2')
    clock = [1000.0]
    app = _library_app(store, now_fn=lambda: clock[0])
    bridge = app.state.ctx.bridge
    start = {'type': 'play', 'title': 'Replay song', 'artist': 'Artist',
             'videoId': video, 'playlist': 'PL1', 'brandKnown': True,
             'brandId': '', 'videoVerified': True, 'metadataVerified': True, 'timeZone': 'UTC'}
    native = {'type': 'pevent', 'kind': 'native-playing', 'videoId': video,
              'brandKnown': True, 'brandId': '', 'activePlayback': True,
              'playingAt': 1_000_000, 'playingSource': 'media-event'}
    with TestClient(app) as client, client.websocket_connect(
            '/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
        for sequence, (timestamp, frame) in enumerate(zip((1000.0, 1205.0, 1230.0), (
                start, {**native, 'playlist': 'PL2', 'newQueueStart': True},
                {**native, 'playlist': 'PL3', 'newQueueStart': False})), 1):
            _send_at(ws, bridge, clock, timestamp, frame, sequence)
        _wait_for(lambda: len(store.history.play_events_since(0)) == 2)

    assert [(row['playlist_ytm_id'], row['is_generated']) for row in store.conn.execute(
        'SELECT playlist_ytm_id,is_generated FROM play_events ORDER BY played_at'
    )] == [('PL1', 0), ('PL2', 1)]
    observed = layers.observed_layer_plays(store, 1230.0)
    assert (observed.current_count, observed.today_count) == (2, 2)


@pytest.mark.parametrize("kind", ["play", "now-heartbeat"])
def test_playback_context_survives_sensor_frames_and_legacy_heartbeats(kind):
    bridge = Bridge()
    with TestClient(_app(bridge)) as client, client.websocket_connect(
            "/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        ws.send_json({"type": kind, "title": "Song", "videoId": "v1", "paused": True,
                      "playlist": "PL_source", "albumBrowseId": "MPRE_album", "correctingQueue": True})
        _ws_barrier(ws, bridge)
        assert bridge.now_playing['correcting_queue']
        assert bridge.now_playing["playlist_ytm_id"] == "PL_source"
        assert bridge.now_playing["album_browse_id"] == "MPRE_album"

        ws.send_json({"type": "now-heartbeat", "title": "Legacy refresh", "videoId": "v1", "paused": True})
        _ws_barrier(ws, bridge)
        assert 'correcting_queue' not in bridge.now_playing
        assert bridge.now_playing["playlist_ytm_id"] == "PL_source"
        assert client.get("/bridge/status").json()["now_playing"]["source"] is None

        ws.send_json({"type": "now-heartbeat", "title": "New queue", "videoId": "v1", "paused": True,
                      "playlist": "", "albumBrowseId": ""})
        _ws_barrier(ws, bridge)
        assert client.get("/bridge/status").json()["now_playing"]["source"] is None


def test_legacy_heartbeat_for_another_video_does_not_inherit_source():
    from yt_playlist.web.routes.bridge import _now_playing_snapshot
    previous = {"video_id": "old", "playlist_ytm_id": "PL_old", "album_browse_id": "MPRE_old"}
    snapshot = _now_playing_snapshot({"videoId": "new", "title": "New"}, previous)
    assert "playlist_ytm_id" not in snapshot
    assert "album_browse_id" not in snapshot


def test_native_counterpart_preserves_planned_item_without_replacing_playing_identity():
    from yt_playlist.web.routes.bridge import _now_playing_snapshot
    frame = {'videoId': 'actual', 'title': 'Different version', 'playlist': 'PL',
             'queueItem': {'videoId': 'planned', 'playlist': 'PL', 'index': 6}}
    snapshot = _now_playing_snapshot(frame)
    assert snapshot['video_id'] == 'actual'
    assert snapshot['queue_item'] == {'video_id': 'planned', 'playlist': 'PL', 'index': 6}
    assert 'queue_item' not in _now_playing_snapshot({'videoId': 'actual'}, snapshot)
    assert 'queue_item' not in _now_playing_snapshot({**frame, 'playlist': 'OTHER'}, snapshot)
    assert 'queue_item' not in _now_playing_snapshot({**frame, 'queueItem': []})


@pytest.mark.parametrize('field,key', [('muted', 'muted'), ('tabMuted', 'tab_muted')])
def test_status_preserves_native_muting_for_playback_ownership(field, key):
    from yt_playlist.web.routes.bridge import _now_playing_snapshot
    bridge = Bridge()
    bridge.now_playing_seen_at = time.monotonic()
    client = TestClient(_app(bridge))
    for muted in (True, False):
        bridge.now_playing = _now_playing_snapshot({
            'videoId': 'native-song', 'title': 'Native song', 'paused': False, field: muted})
        playing = client.get('/bridge/status').json()['now_playing']
        assert playing[key] is muted
        assert playing['paused'] is False


@pytest.mark.parametrize('value', [None, '12', True, -1, float('inf'), float('nan')])
def test_playback_progress_rejects_invalid_sensor_values_and_never_inherits_position(value):
    from yt_playlist.web.routes.bridge import _now_playing_snapshot
    previous = {'video_id':'old','position':120,'duration':200}
    snapshot = _now_playing_snapshot({'videoId':'new','position':value,'duration':value},previous)
    assert snapshot['position'] is None and snapshot['duration'] is None
    assert _now_playing_snapshot({'videoId':'old'},previous)['position'] is None


def test_status_carries_progress_and_heartbeat_age_for_authoritative_interpolation(monkeypatch):
    from types import SimpleNamespace
    from yt_playlist.web.routes import bridge as route
    bridge = Bridge()
    bridge.now_playing = route._now_playing_snapshot({'videoId':'v','position':0,'duration':200,'paused':False})
    bridge.now_playing_seen_at = 100
    monkeypatch.setattr(route, 'time', SimpleNamespace(monotonic=lambda: 102))
    client = TestClient(_app(bridge))
    playing = client.get('/bridge/status').json()['now_playing']
    assert playing['position']==0 and playing['duration'] is None and playing['snapshot_age']==2
    monkeypatch.setattr(route, 'time', SimpleNamespace(monotonic=lambda: 109))
    assert client.get('/bridge/status').json()['now_playing'] is None


def test_status_uses_stored_video_length_despite_growing_buffer_and_track_changes(store):
    from types import SimpleNamespace
    from yt_playlist.web.routes.bridge import _now_playing_snapshot

    store.tracks.upsert_track('qceBpFDA3U4', 'Time Hurts', 'Aurora Night', None, 258)
    store.tracks.upsert_track('other-video', 'Time Hurts', 'Aurora Night', None, 400)
    store.tracks.upsert_track('next-song', 'Next', 'Artist', None, 180)
    bridge = Bridge()
    app = FastAPI()
    app.include_router(build_bridge_route(SimpleNamespace(bridge=bridge, store=store)))
    client = TestClient(app)

    # Actual live samples: elapsed time was right, while the reported total grew
    # from 0:50 through 1:50 and 2:50 before eventually reaching the real 4:18.
    for position, buffered in ((11.554541, 49.886619), (37.554125, 109.794102),
                               (61.552216, 169.701585), (199.548035, 257.999999)):
        bridge.now_playing = _now_playing_snapshot({
            'videoId':'qceBpFDA3U4', 'position':position, 'duration':buffered})
        assert bridge.now_playing['duration'] is None, 'legacy buffer totals are discarded at ingress'
        bridge.now_playing_seen_at = time.monotonic()
        playing = client.get('/bridge/status').json()['now_playing']
        assert playing['duration'] == 258
        assert playing['position'] == position
        assert bridge.now_playing['duration'] is None, 'catalog enrichment does not alter sensor state'

    # A changeover immediately uses the next video's length, independent of old totals.
    bridge.now_playing = _now_playing_snapshot({'videoId':'next-song', 'position':0, 'duration':258})
    bridge.now_playing_seen_at = time.monotonic()
    playing = client.get('/bridge/status').json()['now_playing']
    assert playing['position'] == 0 and playing['duration'] == 180

    # Neither matching credits nor an old sensor's total can supply an unknown video's length.
    bridge.now_playing = _now_playing_snapshot({
        'videoId':'unknown-video', 'title':'Time Hurts', 'artist':'Aurora Night',
        'position':12, 'duration':50})
    bridge.now_playing_seen_at = time.monotonic()
    assert client.get('/bridge/status').json()['now_playing']['duration'] is None
    store.tracks.upsert_track('unknown-video', 'Time Hurts', 'Aurora Night', None, 270)
    assert client.get('/bridge/status').json()['now_playing']['duration'] == 270


@pytest.mark.parametrize("value, expected", [(True, True), (False, False), (None, None),
                                           (1, None), ("true", None)])
def test_playback_verification_is_observed_without_inheriting_previous_state(value, expected):
    from yt_playlist.web.routes.bridge import _now_playing_snapshot

    previous = {"video_id": "same", "metadata_verified": True}
    snapshot = _now_playing_snapshot({"videoId": "same", "metadataVerified": value}, previous)
    assert snapshot["metadata_verified"] is expected
    assert _now_playing_snapshot({"videoId": "same"}, previous)["metadata_verified"] is None


def test_capture_diagnostics_retain_only_bounded_structural_fields():
    from yt_playlist.web.routes.bridge import _capture_diagnostics

    result = _capture_diagnostics({
        "metadataVerified": False, "accountKnown": True, "hasVideo": "true",
        "barCandidates": 0, "ratingCandidates": 10**6,
        "title": "private song", "brandId": "private account",
        "sources": [{"source": "bar.polymerController.data", "present": True,
                     "keys": ["x" * 100] * 12, "targetKeys": ["videoId"],
                     "data": {"title": "private song"}},
                    {"source": "private source", "present": True}, {"source": []}],
    })
    assert result["metadataVerified"] is False
    assert result["accountKnown"] is True
    assert result["hasVideo"] is None
    assert result["barCandidates"] == 0
    assert result["ratingCandidates"] is None
    assert result["sources"] == [{"source": "bar.polymerController.data", "present": True,
                                  "keys": ["x" * 32] * 8, "targetKeys": ["videoId"]}]
    assert "private" not in repr(result)
    assert _capture_diagnostics(None) is None


@pytest.mark.parametrize("thumbnail", [None, "", "https://example.com/live-art.jpg"])
@pytest.mark.parametrize("video_id", ["v_art", "unknown", None])
def test_bridge_status_falls_back_to_artwork_for_the_exact_video(store, thumbnail, video_id):
    cached_art = "https://example.com/cached-art.jpg"
    store.tracks.upsert_track("v_art", "Song", "Artist", "Album", 200, thumbnail=cached_art)
    bridge = Bridge()
    bridge.now_playing = {"title": "Song", "artist": "Artist", "video_id": video_id,
                          "thumbnail": thumbnail}
    app = FastAPI()
    app.include_router(build_bridge_route(type("C", (), {"bridge": bridge, "store": store})()))

    playing = TestClient(app).get("/bridge/status").json()["now_playing"]
    expected = thumbnail or (cached_art if video_id == "v_art" else thumbnail)
    assert playing["thumbnail"] == expected
    # Enrich the HTTP response without turning the fallback into a sensor observation.
    assert bridge.now_playing["thumbnail"] == thumbnail


@pytest.mark.parametrize("playlist, album, expected", [
    ("PL_source", "MPRE_other", {"kind": "playlist", "title": "Source", "url": "/playlist/1", "external": False}),
    ("OLAK5uy_album", "", {"kind": "album", "title": "Release", "url": "/album?browse=MPRE_album", "external": False}),
    ("", "MPRE_other", {"kind": "album", "title": "Other release", "url": "/album?browse=MPRE_other", "external": False}),
    ("PL_unknown", "MPRE_album", None),
    ("RDCLAK5uy_curated", "MPRE_album", None),
    ("RDAMVMv1", "MPRE_album", None),
    ("RDAMPLsource", "MPRE_album", None),
    ("RDEMautoplay", "", None),
    ("RDQMmix", "MPRE_album", None),
    ("", "", {"kind": "album", "title": "Release", "url": "/album?browse=MPRE_album", "external": False}),
])
def test_bridge_status_links_to_playing_source(store, playlist, album, expected):
    iid = store.accounts.upsert_account("main", None, True)
    source = store.playlists.upsert_playlist(iid, "PL_source", "Source", 1, "h", 0)
    track = store.tracks.upsert_track("v1", "Song", "Artist", "Release", 200, album_browse_id="MPRE_album")
    store.playlists.set_playlist_tracks(source, [track])
    store.collection.add_saved_album({"browse": "MPRE_other", "title": "Other release"})
    bridge = Bridge()
    bridge.now_playing = {"title": "Song", "video_id": "v1", "playlist_ytm_id": playlist,
                          "album_browse_id": album}
    app = FastAPI()
    app.include_router(build_bridge_route(type("C", (), {"bridge": bridge, "store": store})()))
    assert TestClient(app).get("/bridge/status").json()["now_playing"]["source"] == expected


@pytest.mark.parametrize("active,playing,kind,url", [
    (True, "PL_radio", "radio", "/?panel=radio#radio"),
    (True, "PL_other", "playlist", "/playlist/2"),
    (False, "PL_radio", "playlist", "/playlist/1"),
])
def test_active_radio_links_to_specialist_view(store, active, playing, kind, url):
    from types import SimpleNamespace

    iid = store.accounts.upsert_account("main", None, True)
    radio_id = store.playlists.upsert_playlist(iid, "PL_radio", "Radio Session", 1, "", 1)
    other_id = store.playlists.upsert_playlist(iid, "PL_other", "Another mix", 1, "", 1)
    track = store.tracks.upsert_track('v1', 'Song', 'Artist', duration_s=200)
    store.playlists.set_playlist_tracks(radio_id, [track])
    store.playlists.set_playlist_tracks(other_id, [track])
    bridge = Bridge()
    bridge.now_playing = {"title": "Song", "video_id": "v1", "playlist_ytm_id": playing}
    radio = SimpleNamespace(active=active, state=lambda *, reader=None: {
        "active": active, "playlist_id": radio_id, "local_id": radio_id, "title": "Radio Session",
        "tracks": [{"video_id": "v1", "title": "Song", "artist": "Artist"}]})
    app = FastAPI()
    app.include_router(build_bridge_route(SimpleNamespace(bridge=bridge, store=store, radio=radio)))
    source = TestClient(app).get("/bridge/status").json()["now_playing"]["source"]
    assert source["kind"] == kind
    assert source["url"] == url


def test_sensor_health_is_observable_and_clears_on_disconnect():
    bridge = Bridge()
    client = TestClient(_app(bridge))
    with client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        ws.send_json({"type": "sensor-health", "healthy": False, "ytmTabs": 1,
                      "respondingTabs": 0, "reinjectedTabs": 1,
                      "recovering": True, "reloadedTabs": 1,
                      "versions": [{"tabId": 1, "ok": False, "receiverRevision": 1,
                                    "mainVersion": 4, "mainRevision": 2, "mainAgeMs": 0}],
                      "error": "content sensor did not answer"})
        _ws_barrier(ws, bridge)
        assert client.get("/bridge/status").json()["sensor_health"] == {
            "healthy": False, "ytm_tabs": 1, "responding_tabs": 0,
            "reinjected_tabs": 1, "recovering": True, "reloaded_tabs": 1,
            "error": "content sensor did not answer",
            "versions": [{"tabId": 1, "ok": False, "receiverRevision": 1,
                          "mainVersion": 4, "mainRevision": 2, "mainAgeMs": 0, "capture": None}],
        }
    assert bridge.sensor_health is None


def test_unsolicited_rating_completion_does_not_change_api_or_playback_state(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="yt_playlist.web.routes.bridge")
    bridge = Bridge()
    bridge.now_playing = {"video_id": "rated-song", "likeStatus": "LIKE"}
    evidence = {"receiverRevision": 1, "mainRevision": 3,
                "binding": {"renderer": True, "targetIds": [], "barIds": []}}
    with TestClient(_app(bridge)).websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        for state in ("pending", "failed"):
            ws.send_json({"type": "rating-reconciliation", "state": state, "ratingId": "one",
                          "videoId": "rated-song", "attempts": 12, "elapsedMs": 30000,
                          "error": "No rating binding", "first": evidence, "last": evidence})
        # A subsequent request's response proves both preceding frames were consumed in order.
        out = {}
        worker = threading.Thread(target=lambda: out.update(result=bridge.execute(
            "GET", "https://music.youtube.com/youtubei/v1/browse", None, timeout=2)))
        worker.start()
        request = ws.receive_json()
        ws.send_json({"id": request["id"], "status": 200, "body": "{}"})
        worker.join(timeout=2)
        assert not worker.is_alive()
        assert bridge.now_playing["likeStatus"] == "LIKE"
    records = [record for record in caplog.records if "native rating reconciliation" in record.message]
    assert records == []


def test_ws_disconnect_preserves_application_radio():
    bridge = Bridge()
    store = _FakeStore()
    class Radio:
        active = True

        def stop(self):
            self.active = False

    radio = Radio()
    app = FastAPI()
    ctx = type("C", (), {"bridge": bridge, "store": store, "radio": radio})()
    app.include_router(build_bridge_route(ctx))
    client = TestClient(app)
    with client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}):
        assert radio.active is True   # still active while the socket is up
    # Socket closed on exiting the `with` block; the route's `finally` block has run.
    assert radio.active is True


def test_play_frame_includes_paused_false():
    bridge = Bridge()
    with TestClient(_app(bridge)).websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        ws.send_json({"type": "play", "title": "Song", "artist": "Artist", "thumbnail": "",
                      "likeStatus": "INDIFFERENT", "videoId": "v1"})
        _ws_barrier(ws, bridge)
        assert bridge.now_playing["paused"] is False


def test_play_frame_carries_true_paused_state():
    # #97 a play frame taken while the tab is actually paused (e.g. right after a server restart)
    # must report paused: true, not the old hardcoded False.
    bridge = Bridge()
    with TestClient(_app(bridge)).websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        ws.send_json({"type": "play", "title": "Song", "artist": "Artist", "thumbnail": "",
                      "likeStatus": "INDIFFERENT", "videoId": "v1", "paused": True})
        _ws_barrier(ws, bridge)
        assert bridge.now_playing["paused"] is True


def test_repeated_paused_play_frames_only_refresh_presence(store, caplog, monkeypatch):
    clock = _fake_bridge_clock(monkeypatch, 100.0)
    store.accounts.upsert_account("main", None, True)
    bridge = Bridge()
    app = _library_app(store, bridge=bridge)
    with TestClient(app, base_url='http://localhost') as client, client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        for step in range(2):
            clock[0] = 100.0 + step
            previous_seen_at = bridge.now_playing_seen_at
            ws.send_json({"type": "play", "deck": "live", "title": "Song", "artist": "Artist",
                          "thumbnail": "", "likeStatus": "INDIFFERENT", "videoId": "v1",
                          "playlist": "PLabc", "paused": True})
            _ws_barrier(ws, bridge)
            assert bridge.now_playing_seen_at == clock[0] and bridge.now_playing_seen_at != previous_seen_at
            assert bridge.now_playing["video_id"] == "v1"
            assert bridge.now_playing["paused"] is True
            assert store.history.play_events_since(0) == []
        assert "Received play notification" not in caplog.text


def test_now_playing_toggle_sends_playpause_control_frame():
    # Mirrors the /now-playing/rate route: POST and WS must share the same app/bridge instance.
    bridge = Bridge()
    app = _app(bridge)
    client = TestClient(app)
    with client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        bridge.now_playing = {'video_id': 'displayed', 'paused': False}
        r = client.post("/now-playing/toggle")
        assert r.json() == {"ok": True}
        frame = ws.receive_json()
        assert frame == {'type': 'playpause', 'action': 'pause', 'videoId': 'displayed'}


def test_untargeted_toggle_resolves_live_state_track_advance_and_resumable_fallback(monkeypatch):
    from types import SimpleNamespace
    from yt_playlist.web.routes import bridge as route

    clock = [100.0]
    monkeypatch.setattr(route, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0]))
    bridge = Bridge()
    client = TestClient(_app(bridge))
    with client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        ws.send_json({"type": "now-heartbeat", "title": "Song 1", "videoId": "v1",
                      "paused": False, "metadataVerified": True,
                      "playlist": "PL1", "queueItem": {"index": 2, "videoId": "v1", "playlist": "PL1"}})
        _ws_barrier(ws, bridge)
        assert client.post("/now-playing/toggle?action=toggle").json() == {"ok": True}
        assert ws.receive_json() == {
            "type": "playpause", "action": "pause", "videoId": "v1",
            "playlist": "PL1", "queueIndex": 2,
        }

        # Live WS pause event updates server state; next untargeted toggle immediately resumes.
        ws.send_json({"type": "pevent", "kind": "state", "state": "paused",
                      "videoId": "v1", "position": 10, "duration": 180})
        _ws_barrier(ws, bridge)
        assert client.post("/now-playing/toggle?action=toggle").json() == {"ok": True}
        assert ws.receive_json() == {
            "type": "playpause", "action": "play", "videoId": "v1",
            "playlist": "PL1", "queueIndex": 2,
        }

        # Native track advance updates live videoId without requiring a fresh client poll.
        ws.send_json({"type": "now-heartbeat", "title": "Song 2", "videoId": "v2",
                      "paused": False, "metadataVerified": True})
        _ws_barrier(ws, bridge)
        assert client.post("/now-playing/toggle?action=toggle").json() == {"ok": True}
        assert ws.receive_json() == {"type": "playpause", "action": "pause", "videoId": "v2"}

        # Targeted toggle still rejects a stale videoId mismatch.
        assert client.post("/now-playing/toggle?action=toggle&videoId=v1").json() == {"ok": False}

        # Expired paused now_playing falls back to resumable_player with resumeOnly=True.
        ws.send_json({"type": "now-heartbeat", "title": "Song 2", "videoId": "v2",
                      "paused": True, "metadataVerified": True})
        _ws_barrier(ws, bridge)
        clock[0] += 16 * 60
        assert client.post("/now-playing/toggle?action=toggle").json() == {"ok": True}
        assert ws.receive_json() == {
            "type": "playpause", "action": "play", "videoId": "v2", "resumeOnly": True,
        }

        # Ended resumable_player is not resumed by untargeted toggle.
        bridge.resumable_player["ended"] = True
        assert client.post("/now-playing/toggle?action=toggle").json() == {"ok": False}


def test_now_playing_toggle_returns_ok_false_when_not_connected():
    bridge = Bridge()
    client = TestClient(_app(bridge))
    r = client.post("/now-playing/toggle")
    assert r.json()["ok"] is False


@pytest.mark.parametrize("closed", ["player-closed", "bye", "no-tabs", "disconnect"])
def test_long_paused_player_remains_resumable_after_display_expires(monkeypatch, closed):
    from types import SimpleNamespace
    from yt_playlist.web.routes import bridge as route

    clock = [100.0]
    monkeypatch.setattr(route, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0]))
    bridge = Bridge()
    client = TestClient(_app(bridge))
    with client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        ws.send_json({"type": "now-heartbeat", "title": "Paused song", "videoId": "paused-song",
                      "paused": True, "metadataVerified": True})
        _ws_barrier(ws, bridge)
        assert bridge.resumable_player["video_id"] == "paused-song"
        clock[0] += 16 * 60
        status = client.get("/bridge/status").json()
        assert status["now_playing"] is None
        assert status["resumable_player"]["video_id"] == "paused-song"
        response = client.post("/now-playing/toggle?action=play&resume=true&videoId=paused-song")
        assert response.json() == {"ok": True}
        assert ws.receive_json() == {"type": "playpause", "action": "play", "resumeOnly": True,
                                     "videoId": "paused-song"}
        assert client.post("/now-playing/toggle?resume=true&videoId=other").json()["ok"] is False
        if closed == "disconnect":
            bridge.disconnect()
        else:
            frame = {"type": closed} if closed == "player-closed" else (
                {"type": "pevent", "kind": "bye"} if closed == "bye" else
                {"type": "sensor-health", "ytmTabs": 0})
            ws.send_json(frame)
            _ws_barrier(ws, bridge)
        assert bridge.resumable_player is None
        assert client.get("/bridge/status").json()["resumable_player"] is None
        assert client.post("/now-playing/toggle?resume=true&videoId=paused-song").json()["ok"] is False


@pytest.mark.parametrize('brand_id', [None, 'main-brand'])
def test_next_dispatches_exact_context_without_waiting_for_player_reply(brand_id):
    bridge = Bridge()
    client = TestClient(_app(bridge))
    with client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        bridge.now_playing = {'video_id': 'displayed', 'playlist_ytm_id': 'PL_exact',
                              'queue_item': {'index': 4}}
        if brand_id is not None:
            bridge.now_playing.update(brand_known=True, brand_id=brand_id)
        # The response confirms dispatch while the extension has not replied.
        # Actual Next observations are independent of this transport receipt.
        assert client.post('/now-playing/next', json={'videoId': 'displayed'}).json() == {'ok': True}
        frame = ws.receive_json()
        expected = {'type': 'next', 'videoId': 'displayed', 'playlist': 'PL_exact', 'queueIndex': 4}
        if brand_id is not None:
            expected['brandId'] = brand_id
        assert frame == expected
        # A delayed observation cannot block the explicit target. Chrome
        # validates the requested video; no unrelated snapshot guards leak in.
        bridge.now_playing = {'video_id': 'newer'}
        assert client.post('/now-playing/next', json={'videoId': 'displayed'}).json() == {'ok': True}
        assert ws.receive_json() == {'type': 'next', 'videoId': 'displayed'}


@pytest.mark.parametrize("payload", [{}, {"videoId": ""}, {"videoId": "song"}])
def test_next_rejects_missing_song_or_disconnected_player(payload):
    client = TestClient(_app(Bridge()))
    assert client.post("/now-playing/next", json=payload).json()["ok"] is False


@pytest.mark.parametrize("like_status", ["LIKE", "DISLIKE", "INDIFFERENT"])
@pytest.mark.parametrize('observation', ['absent', 'stale', 'matching'])
def test_saved_rating_dispatches_exact_native_intent_without_a_reply(store, like_status, observation):
    from tests.conftest import FakeClient

    main = store.accounts.upsert_account("Main", "main-brand", True)
    store.tracks.upsert_track('radio-song', 'Radio song', 'Artist', duration_s=200)
    remote = FakeClient()
    bridge = Bridge()
    app = _library_app(store, bridge=bridge, clients=lambda: {main: remote})
    with TestClient(app, base_url='http://localhost') as client, client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        bridge.now_playing = (None if observation == 'absent' else {
            'video_id': 'radio-song' if observation == 'matching' else 'newer-song',
            'playlist_ytm_id': 'PLRADIO', 'brand_id': 'main-brand', 'brand_known': True})
        result = []
        action = "dislike" if like_status == "DISLIKE" else "like"
        worker = threading.Thread(target=lambda: result.append(client.post("/now-playing/rate", json={
            "action": action, "videoId": "radio-song", "likeStatus": like_status}).json()))
        worker.start()
        if like_status == "DISLIKE":
            frame = _receive_json(ws)
            expected = {"type": "next", "videoId": "radio-song", "brandId": "main-brand", "ratingAdvance": True}
            if observation == 'matching':
                expected['playlist'] = 'PLRADIO'
            assert frame == expected
        worker.join(timeout=5)
        assert not worker.is_alive()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and remote.rated != [("radio-song", like_status)]:
            time.sleep(0.01)
        assert remote.rated == [("radio-song", like_status)]
        assert store.tracks.item_rating(main, "radio-song")["status"] == like_status
        assert result[0]["ok"] is True
        assert result[0]['status'] == like_status
        assert bridge._pending == {}
        assert store.tracks.item_rating(main, "radio-song")["status"] == like_status
        if like_status != "DISLIKE":
            # Non-advancing ratings use rate-song directly and emit no native DOM rate control frame.
            bridge.now_playing = {'video_id': 'radio-song', 'brand_known': True,
                                  'brand_id': 'main-brand', 'playlist_ytm_id': 'PLRADIO'}
            assert client.post("/now-playing/next", json={"videoId": "radio-song"}).json() == {"ok": True}
            assert _receive_json(ws) == {'type': 'next', 'videoId': 'radio-song', 'brandId': 'main-brand',
                                         'playlist': 'PLRADIO'}
        if like_status == "DISLIKE":
            bridge.now_playing = {'video_id': 'radio-song', 'brand_known': True,
                                  'brand_id': 'main-brand', 'playlist_ytm_id': 'PLRADIO'}
            ordinary_next = []
            worker = threading.Thread(target=lambda: ordinary_next.append(client.post(
                "/now-playing/next", json={"videoId": "radio-song"}).json()))
            worker.start()
            frame = _receive_json(ws)
            assert frame == {'type': 'next', 'videoId': 'radio-song', 'brandId': 'main-brand',
                             'playlist': 'PLRADIO'}
            worker.join(timeout=5)
            assert not worker.is_alive() and ordinary_next == [{"ok": True}]


@pytest.mark.parametrize("outcome", ["connected", "disconnected"])
@pytest.mark.parametrize("like_status", [None, "LIKE", "INDIFFERENT", "DISLIKE"])
def test_rate_uses_library_api_for_exact_target_without_blocking_socket(store, monkeypatch, outcome, like_status):
    from tests.conftest import FakeClient
    from yt_playlist.core.config import AccountConfig
    from yt_playlist.controllers.youtube.accounts import build_client
    from yt_playlist.library import ratings

    bridge = Bridge()
    other = store.accounts.upsert_account("Other", "other-brand", False)
    main = store.accounts.upsert_account("Main", "main-brand", True)
    remote_other = FakeClient()
    remote_main = build_client(AccountConfig("Main", "main-brand", True), bridge)
    app = _library_app(store, bridge=bridge, clients=lambda: {other: remote_other, main: remote_main})
    monkeypatch.setattr(ratings, "with_retry", lambda fn: fn())
    with TestClient(app, base_url='http://localhost') as client:
        # Playback has already advanced and neither player-bar identity nor rating is available.
        # The API must still rate A, the song the user clicked, rather than the new playing song.
        bridge.now_playing = {"video_id": "B", "likeStatus": "LIKE"}
        payload = {"action": "like", "videoId": "A"}
        if like_status is not None:
            payload["likeStatus"] = like_status
        status = like_status or "LIKE"
        if outcome == "connected":
            with client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
                bridge.now_playing = {"video_id": "B", "likeStatus": "LIKE"}
                result = client.post("/now-playing/rate", json=payload).json()
                frame = _receive_json(ws)
                assert frame["type"] == "rate-song"
                assert frame["videoId"] == "A"
                assert frame["rating"] == status
                assert frame["context"]["user"]["onBehalfOfUser"] == "main-brand"
                assert result["ok"] and result["status"] == status
                assert remote_other.rated == []
                rating = store.tracks.item_rating(main, "A")
                assert rating["status"] == status
                assert bridge.now_playing == {"video_id": "B", "likeStatus": "LIKE"}
                _wait_for(lambda: not list(store.choice_capture.file.rows(kind="recording_rating")))
        else:
            # When the extension is disconnected, the local action still commits
            # and retains its captured delivery until reconnect.
            result = client.post("/now-playing/rate", json=payload).json()
            assert result["ok"] and result["status"] == status
            assert remote_other.rated == []
            assert store.tracks.item_rating(main, "A")["status"] == status
            _wait_for(lambda: any(row.get("projected")
                                  for row in store.choice_capture.file.rows(kind="recording_rating")))
            pending, = store.choice_capture.file.rows(kind="recording_rating")
            assert pending["account_id"] == main
            assert pending["body"]["data"]["videos"] == ["A"]
            assert pending["body"]["data"]["status"] == status
            assert pending.get("projected")
            with client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
                bridge.now_playing = {"video_id": "B", "likeStatus": "LIKE"}
                app.state.ctx.background_jobs.wake("rating delivery")
                retried = _receive_json(ws)
                assert retried["type"] == "rate-song"
                assert retried["videoId"] == "A"
                assert retried["rating"] == status
                assert retried["context"]["user"]["onBehalfOfUser"] == "main-brand"
                _wait_for(lambda: not list(store.choice_capture.file.rows(kind="recording_rating")))
                assert bridge.now_playing == {"video_id": "B", "likeStatus": "LIKE"}


def test_rate_requires_displayed_target():
    client = TestClient(_app(Bridge()))
    assert client.post("/now-playing/rate", json={"action": "like"}).json()["ok"] is False


def test_pevent_frame_persists_raw_event(store):
    # #91 a pevent frame lands in player_events; a stub store still cannot kill the socket
    s = store
    s.accounts.upsert_account("main", None, True)
    bridge = Bridge()
    app = _library_app(s, bridge=bridge)
    with TestClient(app) as client, client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        ws.send_json({"type": "pevent", "kind": "track_exit", "videoId": "v1",
                      "position": 20.0, "duration": 400.0, "playlist": "PL1", "brandId": ""})
        _wait_for(lambda: bool(s.player_events.player_events_since(0)), timeout=5)
    evs = s.player_events.player_events_since(0)
    assert len(evs) == 1 and evs[0]["kind"] == "track_exit" and evs[0]["at"] == 1234.0


def test_live_play_frame_is_processed(store):
    # Regression: the same frame tagged deck:"live" must still set now_playing and persist, exactly
    # as an untagged frame did before deck attribution existed (see test_play_frame_persists_event).
    s = store
    s.accounts.upsert_account("main", None, True)
    bridge = Bridge()
    app = _library_app(s, bridge=bridge)
    with TestClient(app) as client, client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        ws.send_json({"type": "play", "deck": "live", "title": "Song", "artist": "Artist",
                      "thumbnail": "", "likeStatus": "INDIFFERENT", "videoId": "v1",
                      "playlist": "PLabc", "brandId": ""})
        _wait_for(lambda: bool(s.history.play_events_since(0)), timeout=5)
        # Assert while the socket is still open: on disconnect the route's `finally` block resets
        # bridge.now_playing to None regardless, which would mask what we're testing here.
        assert bridge.now_playing is not None and bridge.now_playing["video_id"] == "v1"
    evs = s.history.play_events_since(0)
    assert len(evs) == 1 and evs[0]["video_id"] == "v1" and evs[0]["playlist_ytm_id"] == "PLabc"


def test_live_and_unknown_deck_pevent_still_processed():
    # Regression + interface: "live" and "unknown" tags (not just an absent tag) must still flip
    # now_playing, matching untagged frames (see test_state_pevent_updates_now_playing_paused_flag).
    bridge = Bridge()
    with TestClient(_app(bridge)).websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        ws.send_json({"type": "play", "deck": "live", "title": "Song", "artist": "Artist",
                      "thumbnail": "", "likeStatus": "INDIFFERENT", "videoId": "v1"})
        _ws_barrier(ws, bridge)
        assert bridge.now_playing["paused"] is False

        ws.send_json({"type": "pevent", "deck": "unknown", "kind": "state", "state": "paused",
                      "videoId": "v1", "position": 1.0, "duration": 2.0, "playlist": "", "brandId": ""})
        _ws_barrier(ws, bridge)
        assert bridge.now_playing["paused"] is True


def test_next_resolves_desired_state_for_on_air_and_saved_playlist(store):
    account = store.accounts.upsert_account("Main", "main-brand", True)
    src1 = store.tracks.upsert_track("v_orig_1", "Song One", "Artist One", duration_s=180, available=True)
    store.tracks.upsert_track("v_alt_1", "Song One (Alt)", "Artist One", duration_s=180, available=True)
    store.tracks.edit_recording_relationships("v_alt_1", "link", other_video="v_orig_1", now=10)
    src2 = store.tracks.upsert_track("v_orig_2", "Song Two", "Artist Two", duration_s=200, available=True)
    playlist_id = store.playlists.upsert_playlist(account, "PL_MIRROR_1", "Saved Mix", 2, "h", account)
    store.playlists.set_playlist_tracks(playlist_id, [src1, src2])
    entries = store.playlists.device_playlist(playlist_id)["entries"]
    occ1, occ2 = entries[0]["id"], entries[1]["id"]
    # Saved playlist resolution (even when playing a substituted upload for Song One):
    bridge = Bridge()
    app = _library_app(store, bridge=bridge)
    with TestClient(app, base_url="http://localhost") as client, client.websocket_connect(
            "/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        bridge.now_playing = {
            "video_id": "v_alt_1",
            "playlist_ytm_id": "RDAMPLPL_MIRROR_1",
            "brand_known": True,
            "brand_id": "main-brand",
            "queue_item": {"index": 0},
        }
        assert client.post("/now-playing/next", json={"videoId": "v_alt_1"}).json() == {"ok": True}
        frame = _receive_json(ws)
        assert frame["type"] == "next"
        assert frame["videoId"] == "v_alt_1"
        assert frame["targetVideoId"] == "v_orig_2"
        assert frame["targetPlaylist"] == "PL_MIRROR_1"
        assert frame["targetIndex"] == 1
        assert frame["videoIds"] == ["v_orig_1", "v_orig_2"]

        # Active On Air session also resolves desired target & videoIdGroups:
        session = type("Session", (), {
            "local_id": playlist_id,
            "stop": threading.Event(),
            "stopped_by_user": False,
            "observed_slot_videos": {occ1: ("v_alt_1",), occ2: ()},
        })()
        app.state.ctx.radio = type("RadioStub", (), {
            "session": session,
            "state": staticmethod(lambda reader=None: {"active": False}),
            "recordings": type("RecStub", (), {"owns_output": staticmethod(lambda s, p, a: True)})(),
        })()
        assert client.post("/now-playing/next", json={"videoId": "v_alt_1"}).json() == {"ok": True}
        radio_frame = _receive_json(ws)
        assert radio_frame["targetVideoId"] == "v_orig_2"
        assert radio_frame["targetPlaylist"] == "PL_MIRROR_1"
        assert radio_frame["targetIndex"] == 1
        assert radio_frame["videoIds"] == ["v_orig_1", "v_orig_2"]
        assert radio_frame["videoIdGroups"][0] == ["v_orig_1", "v_alt_1"]
