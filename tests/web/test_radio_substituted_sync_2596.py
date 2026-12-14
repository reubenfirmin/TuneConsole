"""Verify #2596 substituted-upload queue sync, end-of-track enforcement, and tuning reconciliation."""
from pathlib import Path
import shutil
import subprocess
import time

from fastapi.testclient import TestClient
import pytest

from tests.test_radio_playlist_mirror_playback import MirrorClient, _next_from, _settle, _wait_prepared
from yt_playlist.library.playback_context import validated_body
from yt_playlist.web.app import create_app


def _wait_position(session, target, timeout=2.0):
    deadline = time.monotonic() + timeout
    while session.position < target and time.monotonic() < deadline:
        time.sleep(0.01)


def test_substituted_upload_syncs_video_id_groups_replenishes_and_enforces_next(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('q-00', '2448', 'deadmau5', duration_s=200, available=True)
    store.tracks.upsert_track('q-01', 'Airwaves', 'GusGus', duration_s=210, available=True)
    store.tracks.upsert_track('q-02', 'Love (Burial Remix)', 'Luke Slater', duration_s=220, available=True)
    store.tracks.upsert_track('q-03', 'Track Four', 'Artist Four', duration_s=230, available=True)
    store.tracks.upsert_track('sub-01', 'Airwaves', 'GusGus', duration_s=211, available=True, library=False)

    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        radio = ctx.radio
        bridge = ctx.bridge
        sent_frames = []
        bridge._send = lambda frame: None
        monkeypatch.setattr(
            bridge,
            'send_control',
            lambda payload, *, intent=None: sent_frames.append(payload) or True,
        )

        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        monkeypatch.setattr(radio.policy, 'next_track', _next_from([rows['q-01'], rows['q-02'], rows['q-03']]))
        started = radio.start(recording_key=rows['q-00']['key'])
        assert _wait_prepared(radio)
        _settle(client, store, started['local_id'], {account: remote})
        s = radio.session
        assert s.position == -1

        base = dict(
            playback_id='c' * 32,
            output_ready=True,
            paused=False,
            ended=False,
            muted=False,
            tab_muted=False,
            brand_known=True,
            brand_id='',
            playlist_ytm_id='PL_MIRROR_1',
        )
        bridge.observe_player({**base, 'video_id': 'q-00'}, seen_at=time.monotonic())
        _wait_position(s, 0)
        assert s.position == 0

        # Track 2 substitutes unlinked upload sub-01 with unverified Topic metadata.
        sub_frame = {
            **base,
            'video_id': 'sub-01',
            'title': 'Airwaves',
            'artist': 'GusGus - Topic',
            'metadata_verified': False,
        }
        bridge.observe_player(sub_frame, seen_at=time.monotonic() + 1.0)
        _wait_position(s, 1)
        assert s.position == 1
        assert _wait_prepared(radio)

        # Replenishment appended track 4 (q-03), keeping queue length >= 4.
        entries = store.playlists.device_playlist(s.local_id)['entries']
        assert len(entries) >= 4
        assert [row['primary_video_id'] for row in entries[:4]] == ['q-00', 'q-01', 'q-02', 'q-03']

        # Dispatched radio-session payload includes both q-01 and sub-01 in slot 1's videoIdGroups and q-03 in tail.
        radio_frames = [frame for frame in sent_frames if frame.get('type') == 'radio-session']
        assert radio_frames
        latest = radio_frames[-1]
        assert latest['videoIds'][:4] == ['q-00', 'q-01', 'q-02', 'q-03']
        assert 'videoIdGroups' in latest
        assert set(latest['videoIdGroups'][1]) >= {'q-01', 'sub-01'}

        # Fallback end-of-track enforcement accepts substituted upload sub-01 and targets q-02 at index 2.
        sent_frames.clear()
        assert radio.handle_playback_ended(
            video_id='sub-01',
            playlist='PL_MIRROR_1',
            brand_known=True,
            brand_id='',
        ) is True
        enforced = [frame for frame in sent_frames if frame.get('type') == 'radio-session' and frame.get('enforceNext')]
        assert enforced and enforced[-1]['enforceNext'] == {
            'videoId': 'q-02',
            'index': 2,
            'endedVideoId': 'sub-01',
        }

        # Event attribution preserves playlist context rather than dropping playlist_ytm_id to None.
        attributed = validated_body(
            store,
            {
                'videoId': 'sub-01',
                'playlist': 'PL_MIRROR_1',
                'title': 'Airwaves',
                'artist': 'GusGus - Topic',
                'metadataVerified': False,
            },
            account,
        )
        assert attributed['playlist'] == 'PL_MIRROR_1'


def test_slider_tuning_after_substituted_track_advance_preserves_playing_song(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('t-00', '2448', 'deadmau5', duration_s=200, available=True)
    store.tracks.upsert_track('t-01', 'Airwaves', 'GusGus', duration_s=210, available=True)
    store.tracks.upsert_track('t-02', 'Old Next', 'Artist Two', duration_s=220, available=True)
    store.tracks.upsert_track('t-03', 'Tuned Next', 'Artist Three', duration_s=230, available=True)
    store.tracks.upsert_track('t-04', 'Tuned Tail', 'Artist Four', duration_s=240, available=True)
    store.tracks.upsert_track('sub-t01', 'Airwaves', 'GusGus', duration_s=211, available=True, library=False)

    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        radio = ctx.radio
        bridge = ctx.bridge
        bridge._send = lambda frame: None
        monkeypatch.setattr(bridge, 'send_control', lambda payload, *, intent=None: True)
        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        monkeypatch.setattr(radio.policy, 'next_track', _next_from([rows['t-01'], rows['t-02'], rows['t-03'], rows['t-04']]))
        started = radio.start(recording_key=rows['t-00']['key'])
        assert _wait_prepared(radio)
        _settle(client, store, started['local_id'], {account: remote})
        s = radio.session

        base = dict(
            playback_id='d' * 32,
            output_ready=True,
            paused=False,
            ended=False,
            muted=False,
            tab_muted=False,
            brand_known=True,
            brand_id='',
            playlist_ytm_id='PL_MIRROR_1',
        )
        bridge.observe_player({**base, 'video_id': 't-00'}, seen_at=time.monotonic())
        _wait_position(s, 0)
        assert s.position == 0

        # Suppress immediate monitor wakeup so tuning arrives while session.position is still 0.
        monkeypatch.setattr(radio, '_wake', lambda session: None)
        bridge.observe_player(
            {
                **base,
                'video_id': 'sub-t01',
                'title': 'Airwaves',
                'artist': 'GusGus - Topic',
                'metadata_verified': False,
            },
            seen_at=time.monotonic() + 1.0,
        )
        assert s.position == 0

        # Next policy choices after tuning must replace slots after slot 1, leaving Airwaves (slot 1) intact.
        monkeypatch.setattr(radio.policy, 'next_track', _next_from([rows['t-03'], rows['t-04']]))
        tuned = radio.tune({'comfort': 0.5, 'theme': 0.5, 'energy': 0.76})
        assert tuned['ok'] is True
        assert _wait_prepared(radio)

        assert s.position == 1
        assert [track['video_id'] for track in s.tracks[:2]] == ['t-00', 't-01']
        entries = store.playlists.device_playlist(s.local_id)['entries']
        assert [row['primary_video_id'] for row in entries[:2]] == ['t-00', 't-01']


def test_extension_radio_session_refreshes_on_substituted_video_id_group():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required to exercise extension/radio_session.js')
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const code = fs.readFileSync('extension/radio_session.js', 'utf8');
const commands = [];
const videoIds = ['q-00', 'q-01', 'q-02', 'q-03'];
const nativeIds = ['q-00', 'sub-01', 'q-02'];
const playlist = 'PL_MIRROR_1';

const api = {
  getVideoData: () => ({video_id: 'sub-01'}),
  getPlaylistId: () => playlist,
  getPlaylist: () => videoIds,
};
const video = {
  paused: false, ended: false, currentTime: 10, duration: 210, error: null,
  addEventListener() {}, removeEventListener() {},
};
const endpoint = {watchEndpoint: {videoId: 'sub-01', playlistId: playlist}};
const app = {
  polymerController: {
    getState: () => ({playerPage: {playerPageWatchNextResponse: {currentVideoEndpoint: endpoint}}}),
    handleQueueUpdateCommand(command) { commands.push(command); },
  },
  dispatchEvent() {},
};
const queue = {queue: {store: {store: {getState: () => ({queue: {
  items: nativeIds.map((id, i) => ({
    playlistPanelVideoRenderer: {
      videoId: id,
      navigationEndpoint: {watchEndpoint: {playlistId: playlist, ...(i === 1 ? {index: 1} : {})}},
    },
  })),
  selectedItemIndex: 1,
  autoplay: false,
}})}}}};
const context = vm.createContext({
  window: {
    ytcfg: {get: key => key === 'LOGGED_IN' ? true : ''},
    addEventListener() {},
  },
  URL,
  URLSearchParams,
  AbortController,
  HTMLElement: class {},
  CustomEvent: class { constructor(type, opts) { this.type = type; this.detail = opts?.detail; } },
  location: {href: 'https://music.youtube.com/watch?v=sub-01&list=' + playlist, origin: 'https://music.youtube.com'},
  Date,
  document: {
    querySelector(selector) {
      return {'ytmusic-app': app, 'ytmusic-player-queue': queue, '#movie_player': api, video}[selector] || null;
    },
    querySelectorAll() { return []; },
    addEventListener() {},
  },
});
vm.runInContext(code, context);
const result = context.window.__tcRadioSession.update({
  playlist,
  videoIds,
  videoIdGroups: [['q-00'], ['q-01', 'sub-01'], ['q-02'], ['q-03']],
  refresh: true,
});
assert.equal(result.playback_synced, false);
assert.equal(result.refresh, 'requested');
assert.equal(commands.length, 1);
"""
    result = subprocess.run(
        [node, '-e', script],
        cwd=Path(__file__).resolve().parents[2],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
