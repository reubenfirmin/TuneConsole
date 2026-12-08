"""Measured browser time belongs to exact listens, never to a song length."""
from types import SimpleNamespace

import pytest

from yt_playlist.composition import playback_feedback
from yt_playlist.library import live_plays
from tests import player_event_support as player_events


def setup_listen(store, listen_id='first', *, at=1000, **extra):
    store.accounts.upsert_account('Main', None, True)
    body = dict(videoId='video', title='Song', artist='Artist', brandId='',
                brandKnown=True, listeningId=listen_id)
    assert live_plays.handle_play_event(SimpleNamespace(store=store), {**body, **extra}, at)


def measurement(store, seconds, *, listen_id='first', at=1010, audible=True, **extra):
    return player_events.handle_player_event(SimpleNamespace(store=store), {
        'kind': 'listening', 'videoId': 'video', 'brandId': '', 'brandKnown': True,
        'listeningId': listen_id, 'audibleSeconds': seconds, 'audibleInterval': audible, **extra}, at)


def durations(store):
    return [row[0] for row in store.conn.execute('SELECT audible_s FROM play_events ORDER BY played_at,id')]


def test_duration_consumes_each_counter_once_including_muted_intervals(store):
    setup_listen(store)
    assert measurement(store, 2.5)
    assert playback_feedback.drain(store) == 2
    assert durations(store) == [2.5]
    assert measurement(store, 2.5)  # transport retry
    assert measurement(store, 1)  # delayed older observation
    assert playback_feedback.drain(store) == 2
    assert durations(store) == [2.5]
    assert measurement(store, 10, audible=False)  # a muted tab still advances
    assert measurement(store, 12)
    assert playback_feedback.drain(store) == 2
    assert durations(store) == [4.5]
    # Admission accepts these frames; replay ignores their unmatched bindings.
    assert measurement(store, 300, listen_id='another-listen')
    assert measurement(store, 300, videoId='unrelated')
    assert not measurement(store, 300, brandId='another-account')
    assert playback_feedback.drain(store) == 2
    assert durations(store) == [4.5]
    assert not store.conn.execute("SELECT 1 FROM player_events WHERE kind='listening'").fetchone()


def test_repeated_song_keeps_separate_durations_and_unknown_history_stays_null(store):
    setup_listen(store)
    measurement(store, 7.5)
    player_events.handle_player_event(SimpleNamespace(store=store), dict(
        kind='ended', videoId='video', brandId='', outputEnded=True), 1020)
    setup_listen(store, 'second', at=1021)
    measurement(store, 3, listen_id='second', at=1025)
    assert playback_feedback.drain(store) == 5
    assert durations(store) == [7.5, 3]
    # A later frame for the old occurrence cannot change the current one.
    measurement(store, 8, at=1026)
    assert playback_feedback.drain(store) == 1
    assert durations(store) == [8, 3]
    key = store.tracks.identity_key_for_video('video')
    store.history.import_play_events(1, [(key, 'video', 500)])
    assert durations(store) == [None, 8, 3]


def test_rapid_return_to_same_song_keeps_distinct_listens(store):
    setup_listen(store, 'first', at=1000)
    assert measurement(store, 0.5, at=1000.5)
    other = dict(videoId='other-video', title='Other', artist='Artist',
                 brandId='', brandKnown=True, listeningId='other')
    assert live_plays.handle_play_event(SimpleNamespace(store=store), other, 1001)
    repeat = dict(videoId='video', title='Song', artist='Artist',
                  brandId='', brandKnown=True, listeningId='second')
    assert live_plays.handle_play_event(SimpleNamespace(store=store), repeat, 1001.5)
    assert measurement(store, 0.25, listen_id='second', at=1001.75)
    assert playback_feedback.drain(store) == 5
    rows = store.conn.execute(
        "SELECT played_at,browser_listen_id,audible_s FROM play_events "
        "WHERE video_id='video' ORDER BY played_at,id").fetchall()
    assert [tuple(row) for row in rows] == [(1000, 'first', 0.5), (1001.5, 'second', 0.25)]


def test_delayed_start_retry_keeps_its_original_listen_after_another_song(store):
    setup_listen(store)
    assert measurement(store, 0.5, at=1000.5)
    other = dict(videoId='other-video', title='Other', artist='Artist',
                 brandId='', brandKnown=True, listeningId='other')
    assert live_plays.handle_play_event(SimpleNamespace(store=store), other, 1001)
    retry = dict(videoId='video', title='Song', artist='Artist',
                 brandId='', brandKnown=True, listeningId='first')
    assert live_plays.handle_play_event(SimpleNamespace(store=store), retry, 1010)
    assert measurement(store, 0.75, at=1010.25)
    assert playback_feedback.drain(store) == 5
    rows = store.conn.execute(
        "SELECT played_at,browser_listen_id,audible_s FROM play_events "
        "WHERE video_id='video' ORDER BY played_at,id").fetchall()
    assert [tuple(row) for row in rows] == [(1000, 'first', 0.75)]


def test_reconnected_browser_counter_retains_already_measured_time(store):
    setup_listen(store)
    measurement(store, 5)
    assert live_plays.handle_play_event(SimpleNamespace(store=store), dict(
        videoId='video', title='Song', artist='Artist', brandId='', brandKnown=True,
        listeningId='reconnected-document'), 1010)
    measurement(store, 2, listen_id='reconnected-document')
    assert playback_feedback.drain(store) == 4
    assert durations(store) == [7]
    assert measurement(store, 400)  # the departed document is no longer bound
    assert playback_feedback.drain(store) == 1
    assert durations(store) == [7]


@pytest.mark.parametrize('value', [None, -1, True, '12'])
def test_invalid_duration_cannot_corrupt_the_ledger(store, value):
    setup_listen(store)
    assert measurement(store, value)
    assert playback_feedback.drain(store) == 2
    assert durations(store) == [None]


@pytest.mark.parametrize('value', [float('nan'), float('inf')])
def test_nonfinite_duration_is_rejected_before_capture(store, value):
    setup_listen(store)
    assert playback_feedback.drain(store) == 1
    with pytest.raises(ValueError, match='Out of range float values are not JSON compliant'):
        measurement(store, value)
    assert store.playback_feedback.pending() == 0
    assert playback_feedback.drain(store) == 0
    assert durations(store) == [None]


def test_duration_requires_verified_account(store):
    setup_listen(store)
    assert not player_events.handle_player_event(SimpleNamespace(store=store), dict(
        kind='listening', videoId='video', brandId='', brandKnown=False,
        listeningId='first', audibleSeconds=12, audibleInterval=True), 1012)
    assert playback_feedback.drain(store) == 1
    assert durations(store) == [None]


def test_deferred_measurements_replay_in_order_without_counting_retries(store):
    from tests.playback_feedback_support import paused_recording

    store.accounts.upsert_account('Main', None, True)
    with paused_recording(store):
        setup_listen(store)
        assert measurement(store, 3)
        assert measurement(store, 8, audible=False)
        assert measurement(store, 10)
        assert measurement(store, 10)
        assert durations(store) == []
        assert playback_feedback.drain(store) == 0
    assert playback_feedback.drain(store) == 5
    assert durations(store) == [5]
    assert playback_feedback.drain(store) == 0
    assert durations(store) == [5]


def test_native_counter_ignores_pauses_seeks_mutes_buffers_and_ads():
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js required for the real sensor code')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
let now = 0, ad = false, videoId = 'video';
const handlers = new Map(), messages = [];
const video = {paused:false, ended:false, seeking:false, muted:false, volume:1,
  readyState:4, currentTime:0, playbackRate:1, duration:400,
  addEventListener:(name, fn) => handlers.set(name, fn), removeEventListener:() => {}};
const player = {getVideoData:() => ({video_id:videoId}), getPlaylistId:() => 'PL',
  getCurrentTime:() => video.currentTime};
const window = {postMessage:m => messages.push(m), addEventListener:() => {}, removeEventListener:() => {},
  ytcfg:{get:key => key === 'LOGGED_IN' ? true : 'brand'}};
let poll;
const context = {window, navigator:{}, URL, performance:{now:() => now}, Date:{now:() => now},
  document:{querySelector:selector => selector === 'video' ? video : selector === '#movie_player' ? player :
    selector.includes('.ad-showing') && ad ? player : null},
  setInterval:fn => {poll=fn;return 1;}, clearInterval:() => {}};
const source = fs.readFileSync('extension/nowplaying_main.js','utf8');
vm.runInNewContext(source, context);
const state = () => window.__tcNowPoller.listening;
const advance = (seconds, progress=seconds) => {now += seconds*1000; video.currentTime += progress;poll();};
const event = name => handlers.get(name)({isTrusted:true});
const original = state().id;
advance(2); assert.equal(state().seconds,2);
now+=1000; video.currentTime+=1; video.paused=true; event('pause');
assert.equal(state().seconds,3);
advance(5,0); assert.equal(state().seconds,3);
video.paused=false; event('play'); advance(2); assert.equal(state().seconds,5);
now+=1000; video.currentTime+=1; video.muted=true; event('volumechange');
advance(5); assert.equal(state().seconds,6);
video.muted=false; event('volumechange'); advance(2); assert.equal(state().seconds,8);
now+=1000;video.seeking=true;video.currentTime=200;event('seeking');
assert.equal(state().seconds,8,'seek destination is not listening');
video.seeking=false;event('seeked');advance(1);assert.equal(state().seconds,9);
video.readyState=1;event('waiting');advance(5,0);assert.equal(state().seconds,9);
video.readyState=4;event('playing');advance(2);assert.equal(state().seconds,11);
video.playbackRate=2;event('ratechange');advance(4,8);assert.equal(state().seconds,15);
ad=true;advance(3,3);ad=false;poll();advance(2,4);assert.equal(state().seconds,17);
assert.equal(state().id,original,'pause/resume and seeking retain the exact listen');
window.__tcNowPoller.revision--; vm.runInNewContext(source, context);
assert.equal(state().id,original,'a sensor update retains its live counter');
assert.equal(state().seconds,17);
video.ended=true;video.paused=true;event('ended');
assert.equal(messages.filter(m=>m.__tcPlayer?.kind==='listening').at(-1).__tcPlayer.audibleSeconds,17);
video.ended=false;video.paused=false;video.currentTime=0;poll();
assert.notEqual(state().id,original,'replaying a finished song is a distinct counter');
assert.equal(state().seconds,0);
advance(2,4);assert.equal(state().seconds,2);
videoId='next';poll();assert.equal(state().seconds,0);
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
