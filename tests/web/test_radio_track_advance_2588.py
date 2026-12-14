"""Verify #2588 substituted upload matching, Topic-channel binding, and immediate monitor wakeups."""
import json
from pathlib import Path
import shutil
import subprocess
import time
from types import SimpleNamespace as NS
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from tests.test_radio_playlist_mirror_playback import MirrorClient, _next_from, _settle, _wait_prepared
from yt_playlist.library.playback_context import matching_occurrence, validated_body
from yt_playlist.web.app import create_app
from yt_playlist.web.radio_recording_playback import RecordingRadioPlayback


def test_substituted_upload_matches_on_air_without_verified_player_metadata(store):
    account = store.accounts.upsert_account('main', None, True)
    # Queued recording uses primary upload v_queued; YouTube Music substitutes unlinked recording v_sub
    # that shares the canonical song title + artist without any recording_relationships edge.
    queued_src = store.tracks.upsert_track('v_queued_01', '2448', 'deadmau5', 'Album', 200)
    queued_air = store.tracks.upsert_track('v_queued_02', 'Airwaves', 'GusGus', 'Forever', 220)
    sub_src = store.tracks.upsert_track('v_subst_02', 'Airwaves', 'GusGus', 'Single', 221, library=False)
    other_src = store.tracks.upsert_track('v_other_99', 'Unrelated Song', 'Other Artist', 'Other', 190, library=False)

    r_01 = store.tracks.recording_for_source('v_queued_01')
    r_air = store.tracks.recording_for_source('v_queued_02')
    assert r_air != store.tracks.recording_for_source('v_subst_02')

    pid = store.playlists.create_device_playlist(
        'On Air Queue',
        [(queued_src, r_01, None), (queued_air, r_air, None)],
        account_id=account,
    )
    playlist = store.playlists.get_playlist(pid)
    occ_air = store.playlists.device_playlist(pid)['entries'][1]['id']
    with store.conn:
        store.conn.execute(
            'UPDATE playlist_scopes SET provider_playlist_id=? WHERE id=?',
            ('PL_ON_AIR', playlist.playlist_scope_id),
        )

    playback = RecordingRadioPlayback(store, Mock(), lambda: 20)
    playback.entries = lambda s, **kwargs: [dict(
        playlistId=pid, occurrenceId=occ_air, recordingId=r_air,
        source='youtube', videoId='v_queued_02', title='Airwaves', artist='GusGus',
    )]
    session = NS(local_id=pid, position=0, edits=NS(recent_states=[]))
    entries = store.playlists.playback_context_entries(pid)

    # 1. native-playing (metadataVerified=False, empty title/artist)
    native_playing = dict(
        video_id='v_subst_02',
        playlist_ytm_id='PL_ON_AIR',
        title='',
        artist='',
        metadata_verified=False,
    )
    assert matching_occurrence(entries, native_playing, store.tracks)['id'] == occ_air
    assert playback.observed_entry(session, native_playing, account)['occurrenceId'] == occ_air
    assert validated_body(
        store,
        {
            'videoId': 'v_subst_02',
            'playlist': 'PL_ON_AIR',
            'metadataVerified': False,
            'brandId': '',
            'brandKnown': True,
        },
        account,
    )['playlist'] == 'PL_ON_AIR'

    # 2. tick (omitted title/artist)
    tick_frame = dict(video_id='v_subst_02', playlist_ytm_id='PL_ON_AIR')
    assert matching_occurrence(entries, tick_frame, store.tracks)['id'] == occ_air
    assert playback.observed_entry(session, tick_frame, account)['occurrenceId'] == occ_air

    # 3. now-heartbeat with Topic channel author ("GusGus - Topic")
    topic_frame = dict(
        video_id='v_subst_02',
        playlist_ytm_id='PL_ON_AIR',
        title='Airwaves',
        artist='GusGus - Topic',
        metadata_verified=False,
    )
    assert matching_occurrence(entries, topic_frame, store.tracks)['id'] == occ_air
    assert playback.observed_entry(session, topic_frame, account)['occurrenceId'] == occ_air

    # Negative guards still hold:
    # - Unknown video with metadata_verified=False does not match.
    assert matching_occurrence(
        entries,
        dict(video_id='v_unknown_xx', playlist_ytm_id='PL_ON_AIR', metadata_verified=False),
        store.tracks,
    ) is None
    assert playback.observed_entry(
        session,
        dict(video_id='v_unknown_xx', playlist_ytm_id='PL_ON_AIR', metadata_verified=False),
        account,
    ) is None
    # - Known recording whose verified player metadata explicitly names a different song title does not match.
    assert other_src
    assert matching_occurrence(
        entries,
        dict(
            video_id='v_subst_02',
            playlist_ytm_id='PL_ON_AIR',
            title='Unrelated',
            artist='GusGus',
            metadata_verified=True,
        ),
        store.tracks,
    ) is None


def test_observe_recording_progress_advances_on_substituted_upload(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('q-00', 'First Track', 'Artist One', duration_s=180, available=True)
    store.tracks.upsert_track('q-01', 'Airwaves', 'GusGus', duration_s=200, available=True)
    store.tracks.upsert_track('q-02', 'Third Track', 'Artist Three', duration_s=210, available=True)
    store.tracks.upsert_track('sub-01', 'Airwaves', 'GusGus', duration_s=201, available=True, library=False)

    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        radio = ctx.radio
        bridge = ctx.bridge
        bridge._send = lambda frame: None
        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        monkeypatch.setattr(radio.policy, 'next_track', _next_from([rows['q-01'], rows['q-02']]))
        started = radio.start(recording_key=rows['q-00']['key'])
        assert _wait_prepared(radio)
        _settle(client, store, started['local_id'], {account: remote})
        s = radio.session
        assert s.position == -1

        base = dict(
            playback_id='b' * 32,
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
        deadline = time.monotonic() + 2.0
        while s.position < 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert s.position == 0

        # YouTube Music switches to substituted upload sub-01 with unverified Topic metadata.
        bridge.observe_player(
            {
                **base,
                'video_id': 'sub-01',
                'title': 'Airwaves',
                'artist': 'GusGus - Topic',
                'metadata_verified': False,
            },
            seen_at=time.monotonic() + 1.0,
        )
        deadline = time.monotonic() + 2.0
        while s.position < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert s.position == 1


def test_radio_bridge_listener_wakes_monitor_only_on_audible_track_change(store, monkeypatch):
    store.accounts.upsert_account('main', None, True)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        ctx = app.state.ctx
        radio = ctx.radio
        bridge = ctx.bridge
        wakes = []
        monkeypatch.setattr(radio, '_wake', lambda session: wakes.append(session))

        session = NS(
            stop=SimpleStopEvent(),
            stopped_by_user=False,
            monitoring=True,
        )
        radio.session = session
        try:
            audible = dict(
                video_id='vid-1',
                output_ready=True,
                paused=False,
                ended=False,
                muted=False,
                tab_muted=False,
            )
            bridge.observe_player(audible, seen_at=time.monotonic())
            assert len(wakes) == 1

            # Same video_id heartbeat does not wake again.
            bridge.observe_player({**audible, 'position': 5.0}, seen_at=time.monotonic() + 1.0)
            assert len(wakes) == 1

            # Non-audible or non-ready observations on a new video do not wake.
            for field, bad_val in (
                ('output_ready', False),
                ('paused', True),
                ('ended', True),
                ('muted', True),
                ('tab_muted', True),
            ):
                bridge.observe_player(
                    {**audible, 'video_id': f'bad-{field}', field: bad_val},
                    seen_at=time.monotonic() + 2.0,
                )
                assert len(wakes) == 1

            # Genuine new audible track wakes immediately.
            bridge.observe_player({**audible, 'video_id': 'vid-2'}, seen_at=time.monotonic() + 3.0)
            assert len(wakes) == 2

            # Buffering video becoming audible on the same video_id wakes once, then repeats do not.
            bridge.observe_player(
                {**audible, 'video_id': 'vid-buffering', 'output_ready': False},
                seen_at=time.monotonic() + 3.5,
            )
            assert len(wakes) == 2
            bridge.observe_player(
                {**audible, 'video_id': 'vid-buffering', 'output_ready': True},
                seen_at=time.monotonic() + 3.6,
            )
            assert len(wakes) == 3
            bridge.observe_player(
                {**audible, 'video_id': 'vid-buffering', 'output_ready': True, 'position': 2.0},
                seen_at=time.monotonic() + 3.7,
            )
            assert len(wakes) == 3

            # Inactive/non-monitoring session does not wake.
            session.monitoring = False
            bridge.observe_player({**audible, 'video_id': 'vid-3'}, seen_at=time.monotonic() + 4.0)
            assert len(wakes) == 3
        finally:
            radio.session = None


class SimpleStopEvent:
    def is_set(self):
        return False


def test_extension_sensor_binds_topic_channel_bar_to_player_rating_target():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required for the extension sensor check')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const messages = [], timers = [];
const video = {paused: false, muted: false, volume: 1, readyState: 3, currentTime: 5, duration: 200,
  addEventListener() {}, removeEventListener() {}};
const window = {
  ytcfg: {get: key => key === 'LOGGED_IN' ? true : ''},
  addEventListener() {}, removeEventListener() {},
  postMessage(msg) { messages.push(msg); },
};
const document = {
  addEventListener() {},
  querySelector(selector) {
    if (selector === 'video') return video;
    if (selector === '#movie_player') return {
      getVideoData: () => ({video_id: 'vZj1OMVDgD0', title: 'Airwaves', author: 'GusGus - Topic'}),
      getPlaylistId: () => 'PLelSySPjtdBQ',
    };
    // Missing bar data + missing watch link, with Topic-stripped artist in player bar.
    if (selector === 'ytmusic-player-bar') return {getAttribute: () => ''};
    if (selector === '.title.ytmusic-player-bar') return {textContent: 'Airwaves'};
    if (selector === '.byline.ytmusic-player-bar') return {textContent: 'GusGus • Forever'};
    if (selector === 'img.image.ytmusic-player-bar') return {src: 'https://lh3.googleusercontent.com/cover'};
    if (selector === 'ytmusic-player-bar ytmusic-like-button-renderer') return {
      data: {target: {videoId: 'vZj1OMVDgD0'}},
      getAttribute: () => 'INDIFFERENT',
      querySelector: () => null,
    };
    return null;
  },
};
const context = vm.createContext({
  window, document, navigator: {mediaSession: {metadata: null}}, URL,
  location: {href: 'https://music.youtube.com/'},
  setInterval(fn) { timers.push(fn); return timers.length; },
  clearInterval() {},
});
vm.runInNewContext(fs.readFileSync('extension/nowplaying_main.js', 'utf8'), context);
timers.forEach(fn => fn());
const sample = messages.filter(m => m.__tcNow).at(-1).__tcNow;
assert.equal(sample.videoId, 'vZj1OMVDgD0');
assert.equal(sample.artist, 'GusGus');
assert.equal(sample.metadataVerified, true);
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
