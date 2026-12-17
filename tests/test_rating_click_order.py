"""Rapid player clicks keep their intent order before dispatch and across failures."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.parametrize('acknowledged', [False, True])
def test_restored_capture_initializes_hearts_before_fast_reconciliation(acknowledged):
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const window = new EventTarget();
let saved = JSON.stringify([{id:'pending', recordingId:42, likeStatus:'INDIFFERENT',
  [process.argv[1] === 'true' ? 'captured' : 'uncertain']:true}]);
window.localStorage = {getItem: () => saved, setItem: (_, value) => {saved = value;}};
let reads = 0;
const context = vm.createContext({window, CustomEvent, AbortSignal, console,
  fetch: async () => {reads++; return {ok:true, json:async () => ({status:'INDIFFERENT'})};}});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/rating-actions.js', 'utf8'), context);
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/track-detail.js', 'utf8'), context);
(async () => {
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(reads, 0, 'startup reconciliation must wait for components to mount');
  const heart = vm.runInContext("trackDetails('song', 'LIKE', 42)", context);
  heart.init();
  await heart.refreshRating();
  assert.equal(reads, 0, 'a restored choice already has its own reconciliation');
  assert.equal(heart.status, 'INDIFFERENT', 'restored intent overrides stale server HTML');
  window.dispatchEvent(new Event('pageshow'));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(reads, 1);
  assert.deepEqual(JSON.parse(saved), []);
  assert.equal(heart.status, 'INDIFFERENT');
})().catch(error => {console.error(error);process.exitCode=1;});
"""
    result = subprocess.run([node, '-e', script, str(acknowledged).lower()], cwd=Path(__file__).parents[1],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


def test_track_rating_refresh_cannot_undo_a_new_click_or_follow_navigation():
    from tests.test_track_playback_controls import run_node

    run_node(r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const window = new EventTarget(), reads = [];
const context = vm.createContext({window, CustomEvent, AbortController, AbortSignal, URLSearchParams,
  crypto:require('node:crypto').webcrypto, console,
  fetch:(url, options) => options.method === 'POST'
    ? Promise.resolve({ok:true, json:async () => ({ok:true, status:options.body.get('status')})})
    : new Promise(resolve => reads.push({signal:options.signal,
        reply:status => resolve({ok:true, json:async () => ({status})})}))});
for (const file of ['rating-actions', 'track-detail'])
  vm.runInContext(fs.readFileSync(`src/yt_playlist/web/static/${file}.js`, 'utf8'), context);
(async () => {
  const heart = context.trackDetails('song', 'INDIFFERENT', 42);
  window.addEventListener('track-like-changed', event => heart.ratingChanged(event.detail));
  const refresh = heart.refreshRating();
  await heart.rate('LIKE');
  reads[0].reply('INDIFFERENT');
  await refresh;
  assert.equal(heart.status, 'LIKE');
  assert.equal(window.tcRatings.current(heart), 'LIKE');
  const other = context.trackDetails('other', 'INDIFFERENT', 43);
  const leaving = other.refreshRating();
  other.destroy();
  assert.ok(reads[1].signal.aborted);
  reads[1].reply('LIKE');
  await leaving;
  assert.equal(window.tcRatings.current(other), undefined);
})().catch(error => {console.error(error);process.exitCode=1;});
""")


def test_player_serializes_rapid_choices_without_stale_rollback():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required")
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const player = fs.readFileSync('src/yt_playlist/web/static/player-card.js', 'utf8');
const calls = [], window = new EventTarget();
let refreshes = 0;
window.playbackStatus = {refresh: () => {refreshes++;}, progress: () => null};
const context = vm.createContext({window, location: new URL('http://localhost/'), URL, CustomEvent, AbortSignal,
  crypto: require('node:crypto').webcrypto, URLSearchParams,
  document: {querySelector: () => null}, console,
  fetch: (url, options) => new Promise((resolve, reject) => calls.push({
    body: options?.body && JSON.parse(options.body), url,
    resolve: data => resolve({ok:true, json: async () => data}), reject}))});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/rating-actions.js', 'utf8'), context);
vm.runInContext(player, context);
const flush = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  const player = vm.runInContext('playerStatus()', context);
  const snapshot = status => ({connected: true, now_playing: {video_id: 'song', likeStatus: status}});
  player.apply(snapshot('INDIFFERENT'));
  const first = player.rate('like');
  const last = player.rate('like');
  assert.equal(player.nowPlaying.likeStatus, 'INDIFFERENT');
  await flush();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].body.likeStatus, 'LIKE');
  player.apply(snapshot('LIKE'));
  assert.equal(player.nowPlaying.likeStatus, 'INDIFFERENT', 'older confirmation cannot replace queued intent');
  calls[0].resolve({ok: true, status:'LIKE'});
  await first; await flush();
  assert.equal(calls.length, 2);
  assert.equal(calls[1].body.likeStatus, 'INDIFFERENT');
  calls[1].resolve({ok: true, status:'INDIFFERENT'}); await last;
  player.apply(snapshot('INDIFFERENT'));
  assert.equal(player.nowPlaying.likeStatus, 'INDIFFERENT');
  const interrupted = player.rate('like'); await flush();
  calls[2].reject(Error('response lost')); await interrupted;
  assert.equal(player.nowPlaying.likeStatus, 'LIKE', 'lost reply does not prove cancellation');
  assert.equal(window.tcRatings.current({videoId:'song'}), 'LIKE');
  const reconcile = window.tcRatings.flush(); await flush();
  assert.equal(calls[3].url, '/track/rating?video_id=song');
  calls[3].resolve({status:'LIKE'}); await reconcile;
  assert.equal(calls.length, 4, 'a captured lost reply is not replayed');
  assert.equal(refreshes, 0);
  const dislike = player.rate('dislike');
  player.rate('dislike'); await flush();
  assert.equal(calls.length, 5, 'dislike/skip cannot be issued twice while pending');
  assert.equal(calls[4].body.videoId, 'song');
  calls[4].resolve({ok: true, status:'DISLIKE'}); await dislike;
  assert.equal(player.skipping, false);
})().catch(error => {console.error(error);process.exitCode=1;});
"""
    result = subprocess.run([node, "-e", script], cwd=Path(__file__).parents[1],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize('storage', ['youtube', 'local'])
def test_all_visible_copies_share_rating_without_polling(storage):
    from tests.test_track_playback_controls import run_node

    run_node(r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const window = new EventTarget(), calls = [];
window.playbackStatus = {progress: () => null, refresh() {}};
window.playbackController = {command() {}};
const context = vm.createContext({window, location:new URL('http://localhost/'), URL,
  CustomEvent, AbortController, AbortSignal, URLSearchParams,
  crypto:require('node:crypto').webcrypto, document:{querySelector:() => null}, console,
  fetch:(url, options) => new Promise(resolve => calls.push({url, options,
    reply:data => resolve({ok:true, json:async () => data})}))});
for (const file of ['rating-actions', 'track-detail', 'player-card'])
  vm.runInContext(fs.readFileSync(`src/yt_playlist/web/static/${file}.js`, 'utf8'), context);
const tick = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  const player = vm.runInContext('playerStatus()', context);
  const one = vm.runInContext("trackDetails('one', 'INDIFFERENT', 42)", context);
  const copy = vm.runInContext("trackDetails('two', 'INDIFFERENT', 42)", context);
  const unrelated = vm.runInContext("trackDetails('three', 'INDIFFERENT', 43)", context);
  for (const component of [player, one, copy, unrelated])
    window.addEventListener('track-like-changed', event => component.ratingChanged(event.detail));
  const entry = {recordingId:42, title:'Song', artist:'Artist', mediaUrl:'/local-audio/file'};
  const snapshot = version => ({connected:true, ratingVersion:version,
    now_playing:{recording_id:42, video_id:'two', likeStatus:'INDIFFERENT'}});
  const local = process.argv[1] === 'local';
  if (local) {
    player.applyQueue({entry, paused:true});
    calls[0].reply({status:'INDIFFERENT'}); await tick();
  } else player.apply(snapshot(window.tcRatings.version()));
  const earlierRead = window.tcRatings.version();
  const click = one.rate('LIKE'); await tick();
  for (const component of [one, copy]) assert.equal(component.status, 'LIKE');
  assert.equal(player.nowPlaying.likeStatus, 'LIKE');
  assert.equal(unrelated.status, 'INDIFFERENT');
  // A response requested during the pending write can still contain old data.
  const duringWrite = window.tcRatings.version();
  calls.at(-1).reply({ok:true, recording_id:42, status:'LIKE'}); await click;
  if (local) player.applyQueue({entry:{...entry}, paused:false});
  else player.apply(snapshot(duringWrite));
  assert.equal(player.nowPlaying.likeStatus, 'LIKE', 'old reads and queue rebuilds preserve the shared heart');
  window.tcRatings.observe({recordingId:42, videoId:'two'}, 'INDIFFERENT', earlierRead);
  assert.equal(copy.status, 'LIKE');
  const skull = player.rate('dislike'); await tick();
  for (const component of [one, copy]) assert.equal(component.status, 'DISLIKE');
  calls.at(-1).reply({ok:true, recording_id:42, status:'DISLIKE'}); await skull;
  assert.equal(player.nowPlaying.likeStatus, 'DISLIKE');
  // The saved aggregate can differ from the click, for example another account's Dislike.
  const conflicting = copy.rate('LIKE'); await tick();
  calls.at(-1).reply({ok:true, recording_id:42, status:'DISLIKE'}); await conflicting;
  for (const component of [one, copy]) assert.equal(component.status, 'DISLIKE');
  assert.equal(player.nowPlaying.likeStatus, 'DISLIKE');
  assert.equal(unrelated.status, 'INDIFFERENT');
  assert.equal(calls.filter(call => !call.options?.method).length, local ? 1 : 0,
    'synchronizing copies requires no rating polling');
})().catch(error => {console.error(error);process.exitCode=1;});
""", storage)


@pytest.mark.parametrize('storage', ['youtube', 'local'])
def test_new_rating_read_wins_when_navigation_responses_arrive_out_of_order(storage):
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const calls = [], events = [], window = new EventTarget();
window.playbackStatus = {progress: () => null};
window.addEventListener('track-like-changed', event => events.push(event.detail));
const context = vm.createContext({window, location: new URL('http://localhost/'), URL,
  CustomEvent, AbortController, AbortSignal, document: {querySelector: () => null}, console,
  fetch: (url, options) => new Promise(resolve => calls.push({url, options,
    reply: status => resolve({ok: true, json: async () => ({status})})}))});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/rating-actions.js', 'utf8'), context);
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/player-card.js', 'utf8'), context);
const flush = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  const player = vm.runInContext('playerStatus()', context);
  const entry = {recordingId:42, title:'Song', artist:'Artist',
    ...(process.argv[1] === 'local' ? {mediaUrl:'/local-audio/song'} : {videoId:'song'})};
  player.applyQueue({entry, paused:true});
  player.refreshLike();
  assert.equal(calls.length, 2);
  assert.equal(calls[0].options.signal.aborted, true);
  calls[1].reply('LIKE'); await flush();
  assert.equal(player.nowPlaying.likeStatus, 'LIKE');
  // Even a provider that completes an aborted request cannot restore stale state.
  calls[0].reply('INDIFFERENT'); await flush();
  assert.equal(player.nowPlaying.likeStatus, 'LIKE');
  assert.equal(events.at(-1).likeStatus, 'LIKE');
  player.refreshLike();
  player.applyQueue({entry:{...entry, recordingId:43}, paused:true});
  calls[3].reply('DISLIKE'); await flush();
  calls[2].reply('LIKE'); await flush();
  assert.equal(player.nowPlaying.recording_id, 43);
  assert.equal(player.nowPlaying.likeStatus, 'DISLIKE');
  assert.equal(events.at(-1).recordingId, 43);
})().catch(error => {console.error(error);process.exitCode=1;});
"""
    result = subprocess.run([node, '-e', script, storage], cwd=Path(__file__).parents[1],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
