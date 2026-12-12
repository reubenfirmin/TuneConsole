"""Focused foreground playback contention regressions for #2080."""
from __future__ import annotations

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from yt_playlist.core import file_collection, file_paths
from yt_playlist.core.music_api_contract import TrackSelection
from yt_playlist.core.worker_coordinator import BACKGROUND, INTERACTIVE, finalizer
from yt_playlist.composition.music_api_composition import music_api
from yt_playlist.rec import access as rec_access
from yt_playlist.web.app import create_app
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN


class _CountingClient(FakeClient):
    def __init__(self, *, delay_s=0.0):
        super().__init__()
        self.delay_s = delay_s
        self._count = 0
        self._lock = threading.Lock()
        self.ensured = []
        self.ensured_event = threading.Event()

    def create_playlist(self, title, description, video_ids=()):
        if self.delay_s:
            time.sleep(self.delay_s)
        with self._lock:
            self._count += 1
            return f'PL_2080_{self._count}'

    def ensure_playlist_items(self, playlist_id, video_ids, *, exact=False):
        if self.delay_s:
            time.sleep(self.delay_s)
        items = list(video_ids)
        with self._lock:
            self.ensured.append((playlist_id, items, exact))
            self.ensured_event.set()
        return items


def _seed_tracks(store, count=12):
    now = 1_750_000_000.0
    account = store.accounts.upsert_account('main', '', True)
    videos = []
    for i in range(1, count + 1):
        vid = f'c2080v{i:05d}'
        store.tracks.upsert_track(vid, f'Song {i}', f'Artist {(i % 4) + 1}',
                                  album=f'Album {(i % 3) + 1}', duration_s=180,
                                  available=True, created_at=now - 3600)
        key = store.tracks.identity_key_for_video(vid)
        store.history.record_play_event(account, key, vid, now - 86400 * 10 - i * 60)
        videos.append(vid)
    return account, videos


def _setup_radio_session(ctx, videos):
    radio = ctx.radio
    started = radio.start(seed_video_id=videos[0])
    assert started['ok']
    s = radio.session
    radio.stop_workers()
    ctx.work.wait(2.0)
    details = list(ctx.store.radio_catalog.details(videos).values())
    with radio.lock:
        s.directions.menu_id = 'menu-2080'
        for slot in range(4):
            chunk = details[slot * 2 + 1: slot * 2 + 3]
            s.directions.slots[slot] = {
                'id': f'branch-{slot}',
                'label': f'Direction {slot}',
                'cluster_id': f'cluster-{slot}',
                'anchor': chunk[0],
                'tracks': chunk,
                'artists': [t['artist'] for t in chunk],
            }
    api = music_api(ctx)
    for track in details[1:3]:
        res = api.add_recording(s.local_id, TrackSelection(track_id=track['recording_id']))
        if res['added']:
            s.tracks.append(track)
    entries = ctx.store.playlists.device_playlist(s.local_id)['entries']
    assert radio.rotate_recording(s.episode_id, entries[0]['id'])['ok']
    radio.stop_workers()
    ctx.work.wait(2.0)
    return s, entries, details


def test_mix_tape_seed_and_save_do_not_deadlock_on_single_interactive_worker(file_backed_store):
    store = file_backed_store
    account, videos = _seed_tracks(store, count=4)
    remote = _CountingClient(delay_s=0.03)
    app = create_app(store, lambda: {account: remote}, now_fn=lambda: 1_750_000_000.0, background_work=False)
    mix_tracks = [{
        'video_id': videos[0], 'title': 'Song 1', 'artist': 'Artist 2',
        'key': store.tracks.identity_key_for_video(videos[0]),
    }]

    with TestClient(app, base_url='http://127.0.0.1:8000') as client:
        ctx = app.state.ctx
        headers = {'origin': 'http://127.0.0.1:8000'}
        # Hold the single INTERACTIVE slot briefly so /home/generate queues ahead of
        # /home/generate/seed's provisional YouTube create. Because the YouTube call
        # runs on the bounded non-DB pool rather than INTERACTIVE, there is no 3s deadlock.
        entered, release = threading.Event(), threading.Event()
        holder = ctx.work.start_worker(
            lambda: (entered.set(), release.wait(2.0)), name='hold-interactive', priority=INTERACTIVE)
        assert entered.wait(2.0)

        seed_out, gen_out = {}, {}

        def run_seed():
            t0 = time.perf_counter()
            r = client.post('/home/generate/seed', json={
                'launch_id': 'mix-2080-1', 'name': 'No Deadlock Mix', 'tracks': mix_tracks,
            }, headers=headers)
            seed_out['elapsed'] = time.perf_counter() - t0
            seed_out['body'] = r.json()

        def run_gen():
            t0 = time.perf_counter()
            r = client.post('/home/generate', data={
                'launch_id': 'mix-2080-1', 'name': 'No Deadlock Mix',
                'tracks': json.dumps(mix_tracks), 'mix_card': '1',
            }, headers={**headers, 'HX-Request': 'true'})
            gen_out['elapsed'] = time.perf_counter() - t0
            gen_out['status'] = r.status_code
            gen_out['header'] = r.headers.get('X-Mix-Playback')

        t_seed = threading.Thread(target=run_seed)
        t_gen = threading.Thread(target=run_gen)
        t_seed.start()
        time.sleep(0.02)
        t_gen.start()
        time.sleep(0.05)
        release.set()
        t_seed.join(timeout=5)
        t_gen.join(timeout=5)
        holder.result(timeout=5)

    assert seed_out['body']['ok'] is True
    assert seed_out['body']['entry'].get('nativePlaylist') == 'PL_2080_1'
    assert seed_out['elapsed'] < 1.5
    assert gen_out['status'] == 200 and gen_out['header'] == '1'
    assert gen_out['elapsed'] < 1.5


def test_first_song_youtube_create_does_not_wait_for_interactive_db_worker(file_backed_store):
    store = file_backed_store
    account, videos = _seed_tracks(store, count=4)
    remote = _CountingClient(delay_s=0.02)
    app = create_app(store, lambda: {account: remote}, now_fn=lambda: 1_750_000_000.0, background_work=False)

    with TestClient(app, base_url='http://127.0.0.1:8000') as client:
        ctx = app.state.ctx
        headers = {'origin': 'http://127.0.0.1:8000'}
        saved = ctx.radio.recordings.save_seed_playlist(video_id=videos[0])
        entered, release = threading.Event(), threading.Event()
        holder = ctx.work.start_worker(
            lambda: (entered.set(), release.wait(5.0)), name='hold-interactive', priority=INTERACTIVE)
        assert entered.wait(2.0)
        try:
            with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}):
                # Both /play (first_mirror) and /home/generate/seed (provisional) must
                # complete while INTERACTIVE is still held by a DB-centric worker.
                r_play = client.post('/play', json={
                    'url': f'https://music.youtube.com/watch?v={videos[0]}',
                    'mixed': True, 'generated': True,
                    'playlistId': saved['playlist_id'], 'occurrenceId': saved['occurrence_id'],
                }, headers=headers)
                assert r_play.status_code == 200 and r_play.json()['ok'] is True
                mirror = store.playlists.mirror_state(saved['playlist_id'])
                assert mirror['provider_playlist_id'] == 'PL_2080_1'

                r_mix = client.post('/home/generate/seed', json={
                    'launch_id': 'mix-non-int-1', 'name': 'Quick Mix',
                    'tracks': [{'video_id': videos[1], 'title': 'Song 2', 'artist': 'Artist 3'}],
                }, headers=headers)
                assert r_mix.status_code == 200 and r_mix.json()['ok'] is True
                assert r_mix.json()['entry'].get('nativePlaylist') == 'PL_2080_2'
            assert not holder.done()
        finally:
            release.set()
            holder.result(timeout=5)


def test_background_radio_publish_does_not_block_foreground_radio_start(file_backed_store, monkeypatch):
    monkeypatch.setattr(rec_access, 'check', lambda *a, **kw: True)
    store = file_backed_store
    account, videos = _seed_tracks(store, count=6)
    remote = _CountingClient()
    app = create_app(store, lambda: {account: remote}, now_fn=lambda: 1_750_000_000.0, background_work=False)

    with TestClient(app, base_url='http://127.0.0.1:8000') as client:
        ctx = app.state.ctx
        headers = {'origin': 'http://127.0.0.1:8000'}
        entered, release = threading.Event(), threading.Event()
        # Simulate a slow background radio-publish YouTube call (BACKGROUND parallel).
        pub = ctx.work.schedule(
            'radio-publish-test', lambda: (entered.set(), release.wait(5.0)),
            priority=BACKGROUND, parallel=True)
        assert entered.wait(2.0)
        try:
            r = client.post('/radio/start', json={'video_id': videos[0], 'launch_id': 'start-during-pub'},
                            headers=headers)
            assert r.status_code == 200 and r.json()['ok'] is True
            assert not pub.done()
        finally:
            release.set()
            pub.result(timeout=5)
            ctx.radio.stop_workers()


def test_non_writer_playback_endpoints_complete_while_sqlite_writer_is_held(file_backed_store, monkeypatch):
    monkeypatch.setattr(rec_access, 'check', lambda *a, **kw: True)
    # The scripted menu switches from branch-0 to branch-1 before testing
    # a second, unchanged selection. Starting on branch-1 skips the read.
    monkeypatch.setattr('yt_playlist.web.radio_recording_playback.randrange', lambda count: 0)
    store = file_backed_store
    account, videos = _seed_tracks(store, count=12)
    app = create_app(store, lambda: {account: _CountingClient()}, now_fn=lambda: 1_750_000_000.0,
                     background_work=False)

    with TestClient(app, base_url='http://127.0.0.1:8000') as client:
        ctx = app.state.ctx
        headers = {'origin': 'http://127.0.0.1:8000'}
        s, entries, details = _setup_radio_session(ctx, videos)

        # Verify version_policy is pre-read off the writer thread during a mutating /radio/select.
        writing_flags = []
        orig_version_policy = store.tracks.version_policy

        def tracked_version_policy(*args, **kwargs):
            writing_flags.append(ctx.work.coordinator.writing)
            return orig_version_policy(*args, **kwargs)

        monkeypatch.setattr(store.tracks, 'version_policy', tracked_version_policy)
        r_switch = client.post('/radio/select', json={
            'proposal_id': 'branch-1', 'menu_id': s.directions.menu_id,
        }, headers=headers)
        assert r_switch.status_code == 200 and r_switch.json()['ok'] is True
        assert writing_flags and all(flag is False for flag in writing_flags)
        ctx.radio.stop_workers()
        ctx.work.wait(2.0)

        # Re-populate a known queued song in active slot 1 so queued-song select has no playlist write.
        queued_key = s.tracks[1]['key']
        with ctx.radio.lock:
            s.directions.slots[1]['tracks'][0] = dict(s.tracks[1])

        entered, release = threading.Event(), threading.Event()

        @finalizer
        def hold_writer():
            entered.set()
            release.wait(5.0)

        writer_job = ctx.work.start_worker(hold_writer, name='hold-writer', priority=BACKGROUND)
        assert entered.wait(2.0)
        try:
            # All four of these must complete immediately without waiting on the SQLite writer thread.
            r_slot = client.post('/playlists/playing-slot',
                                 json={'playlist_id': s.local_id, 'occurrence_id': entries[0]['id']},
                                 headers=headers)
            assert r_slot.status_code == 200

            r_resume = client.post('/radio/resume', json={
                'playlist_id': s.local_id, 'episode_id': s.episode_id, 'position': 0,
            }, headers=headers)
            assert r_resume.status_code == 200 and r_resume.json()['ok'] is True

            r_seen = client.post('/radio/seen', json={'menu_id': s.directions.menu_id}, headers=headers)
            assert r_seen.status_code == 200 and r_seen.json()['ok'] is True

            r_unchanged = client.post('/radio/select', json={
                'proposal_id': 'branch-1', 'menu_id': s.directions.menu_id,
            }, headers=headers)
            assert r_unchanged.status_code == 200 and r_unchanged.json().get('unchanged') is True

            r_queued = client.post('/radio/select', json={
                'proposal_id': 'branch-1', 'menu_id': s.directions.menu_id, 'recording_key': queued_key,
            }, headers=headers)
            assert r_queued.status_code == 200 and r_queued.json()['ok'] is True
            assert r_queued.json()['entries'][0]['recordingKey'] == queued_key

            assert not writer_job.done()
        finally:
            release.set()
            writer_job.result(timeout=5)
            ctx.radio.stop_workers()


def test_playback_status_and_ws_observations_ignore_artifact_collector_lock_and_do_not_stall_loop(
        file_backed_store, monkeypatch):
    monkeypatch.setattr(rec_access, 'check', lambda *a, **kw: True)
    store = file_backed_store
    account, videos = _seed_tracks(store, count=12)
    app = create_app(store, lambda: {account: _CountingClient()}, now_fn=lambda: 1_750_000_000.0,
                     background_work=False)

    with TestClient(app, base_url='http://127.0.0.1:8000') as client:
        ctx = app.state.ctx
        headers = {'origin': 'http://127.0.0.1:8000'}
        s, entries, _ = _setup_radio_session(ctx, videos)
        ctx.bridge.observe_player({
            'video_id': videos[0], 'title': 'Song 1', 'artist': 'Artist 2',
            'paused': False, 'muted': False, 'tab_muted': False,
            'output_ready': True, 'brand_known': True, 'brand_id': '',
            'duration': 180, 'duration_verified': True, 'position': 10,
        })
        ctx.bridge.now_playing_seen_at = time.monotonic()

        # Hold an exclusive file-collector lock on an unrelated ML artifact domain ('profiles').
        col_entered, col_release = threading.Event(), threading.Event()
        root = file_paths.root_for_database(store._db_path, None, 'profiles')

        def run_collector():
            with file_collection.collector(root) as admitted:
                assert admitted
                col_entered.set()
                col_release.wait(5.0)

        col_thread = threading.Thread(target=run_collector, daemon=True)
        col_thread.start()
        assert col_entered.wait(2.0)
        try:
            assert client.get('/bridge/status').status_code == 200
            assert client.get('/radio/status').status_code == 200
            assert client.post('/radio/continue', json={
                'episode_id': s.episode_id, 'occurrence_id': entries[0]['id'],
            }, headers=headers).json()['ok'] is True
            assert client.post('/radio/rotate', json={
                'episode_id': s.episode_id, 'occurrence_id': entries[1]['id'],
            }, headers=headers).json()['ok'] is True

            # Extension play observation over WebSocket completes while collector holds
            # 'profiles', and pausing observations.receive must not freeze the event loop.
            obs_entered, obs_release = threading.Event(), threading.Event()
            obs_threads = []
            orig_observe = ctx.store.playback_feedback.queue.capture_record

            def blocked_capture(*args, **kwargs):
                obs_threads.append(threading.current_thread().name)
                obs_entered.set()
                obs_release.wait(5.0)
                return orig_observe(*args, **kwargs)

            monkeypatch.setattr(ctx.store.playback_feedback.queue, 'capture_record', blocked_capture)
            with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
                ws.send_json({
                    'type': 'play', 'videoId': videos[1], 'title': 'Song 2', 'artist': 'Artist 3',
                    'paused': False, 'muted': False, 'tabMuted': False,
                    'brandKnown': True, 'brandId': '', 'videoVerified': True,
                    'duration': 180, 'durationVideoId': videos[1],
                })
                assert obs_entered.wait(2.0), 'WebSocket play observation did not start'
                # Concurrent HTTP status succeeds while observations.receive is paused off-loop!
                assert client.get('/bridge/status').status_code == 200
                obs_release.set()
                # A second frame ensures the first frame's off-loop observation finished cleanly.
                ws.send_json({'type': 'sensor-health', 'ytmTabs': 1, 'respondingTabs': 1, 'healthy': True})
            assert obs_threads, 'WebSocket play observation was not captured'
            assert col_thread.is_alive()
        finally:
            col_release.set()
            col_thread.join(timeout=5)
            ctx.radio.stop_workers()


def test_mix_tape_queue_populates_immediately_while_background_lane_is_busy(file_backed_store):
    """Mix Tape playlist membership and native queue must not starve behind BACKGROUND work."""
    store = file_backed_store
    account, videos = _seed_tracks(store, count=4)
    remote = _CountingClient()
    app = create_app(store, lambda: {account: remote}, now_fn=lambda: 1_750_000_000.0, background_work=False)

    with TestClient(app, base_url='http://127.0.0.1:8000') as client:
        ctx = app.state.ctx
        headers = {'origin': 'http://127.0.0.1:8000'}
        bg1_entered, bg2_entered, release = threading.Event(), threading.Event(), threading.Event()
        # Saturate both BACKGROUND slots (serial sync + parallel work).
        bg1 = ctx.work.schedule('hold-bg-serial', lambda: (bg1_entered.set(), release.wait(5.0)),
                                priority=BACKGROUND, parallel=False)
        assert bg1_entered.wait(2.0)
        bg2 = ctx.work.schedule('hold-bg-parallel', lambda: (bg2_entered.set(), release.wait(5.0)),
                                priority=BACKGROUND, parallel=True)
        assert bg2_entered.wait(2.0)
        try:
            mix_tracks = [
                {'video_id': videos[i], 'title': f'Song {i + 1}', 'artist': f'Artist {(i % 4) + 1}'}
                for i in range(3)
            ]
            seed_playback_id = 'a' * 32
            with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
                r_seed = client.post('/home/generate/seed', json={
                    'launch_id': 'mix-2342-1', 'name': 'Immediate Queue Mix', 'tracks': mix_tracks,
                }, headers=headers)
                assert r_seed.status_code == 200 and r_seed.json()['ok'] is True
                entry = r_seed.json()['entry']
                assert entry['nativePlaylist'] == 'PL_2080_1'

                r_play = client.post('/play', json={
                    'url': f"https://music.youtube.com/watch?v={videos[0]}&list={entry['nativePlaylist']}&index=0",
                    'mixed': True, 'generated': True, 'playbackId': seed_playback_id,
                }, headers=headers)
                assert r_play.status_code == 200 and r_play.json()['ok'] is True
                nav = ws.receive_json()
                assert nav['type'] == 'navigate'

                r_gen = client.post('/home/generate', data={
                    'launch_id': 'mix-2342-1', 'name': 'Immediate Queue Mix',
                    'seed_playback_id': seed_playback_id,
                    'tracks': json.dumps(mix_tracks), 'mix_card': '1',
                }, headers={**headers, 'HX-Request': 'true'})
                assert r_gen.status_code == 200 and r_gen.headers.get('X-Mix-Playback') == '1'

                # Both membership publication and native queue frame must land while BACKGROUND stays held.
                assert remote.ensured_event.wait(2.0), 'ensure_playlist_items starved behind BACKGROUND'
                queue_frame = ws.receive_json()
                assert queue_frame['type'] == 'radio-session'
                assert queue_frame['playlist'] == 'PL_2080_1'
                assert queue_frame['videoIds'] == videos[:3]
                assert remote.ensured[-1][0] == 'PL_2080_1'
                assert [item['videoId'] for item in remote.ensured[-1][1]] == videos[:3]
                assert remote.ensured[-1][2] is True
            assert not bg1.done() and not bg2.done()
        finally:
            release.set()
            bg1.result(timeout=5)
            bg2.result(timeout=5)
