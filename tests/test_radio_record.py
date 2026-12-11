"""The record follows track artwork immediately without mistaking history for playback."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_record_uses_each_track_cover_and_reconciles_playback_requests():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the radio record")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const window = new EventTarget();
let now = 1000, resolvePlay;
const context = vm.createContext({window, URL, CustomEvent, console,
  Date: class extends Date { static now() { return now; } },
  location: new URL('http://localhost/#radio'), sessionStorage: {getItem: () => null},
  document: Object.assign(new EventTarget(), {getElementById: () => null}),
});
window.playbackController = {playUrl: () => new Promise(resolve => { resolvePlay = resolve; })};
for (const file of ['radio-artwork.js', 'radio.js'])
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
const radio = vm.runInContext('radioHome()', context);
radio.$refs = {};
const tracks = [
  {key: 'rec-one', video_id: 'one', thumbnail: 'https://yt3.googleusercontent.com/track-specific=w120-h120-l90-rj'},
  {key: 'rec-two', video_id: 'two', thumbnail: 'https://art.example/another-track.jpg'},
  {key: 'rec-three', video_id: 'three', thumbnail: 'https://art.example/album.jpg'},
];
radio.state = {active: true, episode_id: 'ep-1', playlist_id: 'PLRADIO', tracks, history: tracks, history_count: 3, position: 0};
assert.equal(radio.recordTrack.video_id, 'one', 'current position takes priority over the last history row');
assert.equal(radio.recordCover, 'https://yt3.googleusercontent.com/track-specific=w544-h544-l90-rj');
window.playbackStatus = {snapshot: {connected: true, now_playing: {
  queue_entry: {recordingKey: 'rec-three', videoId: 'three', thumbnail: tracks[2].thumbnail, radio: {episode_id: 'ep-1'}}}}};
assert.equal(radio.recordTrack.key, 'rec-three', 'the shared player entry for this episode takes priority over saved position');
assert.equal(radio.recordCover, tracks[2].thumbnail);
radio.playback = {entry: {source: 'local', recordingKey: 'rec-two', thumbnail: tracks[1].thumbnail, radio: {episode_id: 'ep-1'}}};
assert.equal(radio.recordTrack.key, 'rec-two', 'a local shared player entry takes priority over YouTube status');
assert.equal(radio.recordCover, tracks[1].thumbnail);
radio.playback = {entry: {source: 'local', recordingKey: 'rec-two', thumbnail: tracks[1].thumbnail, radio: {episode_id: 'other-episode'}}};
window.playbackStatus = {snapshot: {connected: true, now_playing: {
  queue_entry: {recordingKey: 'rec-two', videoId: 'two', thumbnail: tracks[1].thumbnail, radio: {episode_id: 'other-episode'}}}}};
assert.equal(radio.recordTrack.video_id, 'one', 'another episode cannot replace the radio cover');
radio.state.position = 1;
assert.equal(radio.recordTrack.video_id, 'two', 'saved session position updates the record cover');
assert.equal(radio.recordCover, tracks[1].thumbnail);
radio.syncRecordPlayback();
assert.equal(radio.recordTrack.video_id, 'two');
"""
    result = subprocess.run([node, "-e", script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_record_cover_falls_back_and_ignores_cancelled_image_results():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required to exercise the radio record')
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const images = [], timers = new Map();
let timerId = 0;
const context = vm.createContext({URL, console,
  location: new URL('http://localhost/#radio'), sessionStorage: {getItem: () => null},
  setTimeout: callback => { timers.set(++timerId, callback); return timerId; },
  clearTimeout: id => timers.delete(id),
  Image: class { constructor() { this.naturalWidth = 120; images.push(this); } },
});
for (const file of ['radio-artwork.js', 'radio.js'])
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
const radio = vm.runInContext('radioHome()', context);
const tracks = ['one', 'two', 'three'].map(video_id => ({video_id,
  thumbnail: `https://lh3.googleusercontent.com/${video_id}=w120-h120-l90-rj`}));
radio.state = {active: true, playlist_id: 'PLRADIO', tracks, position: 0};
const attributes = new Map();
const element = {getAttribute: key => attributes.get(key),
  setAttribute: (key, value) => attributes.set(key, value), removeAttribute: key => attributes.delete(key)};
const svgLoaded = () => {
  attributes.set('href', radio.recordCoverUrl);
  radio.recordCoverLoaded(element);
};
(async () => {
  const first = radio.syncRecordCover(element), enlarged = images.at(-1);
  const lateEnlargedLoad = enlarged.onload;
  assert.equal(enlarged.src, tracks[0].thumbnail.replace('w120-h120', 'w544-h544'));
  enlarged.onerror();
  assert.equal(images.at(-1).src, tracks[0].thumbnail);
  images.at(-1).onload();
  assert.equal(radio.recordCoverUrl, tracks[0].thumbnail);
  attributes.set('href', radio.recordCoverUrl);
  radio.recordCoverLoaded({...element, isConnected: false});
  assert.equal(attributes.has('data-loaded'), false, 'detached SVGs cannot settle the visible record');
  svgLoaded();
  await first;
  assert.equal(attributes.get('data-loaded'), tracks[0].thumbnail);
  assert.equal(timers.size, 0);
  lateEnlargedLoad();
  assert.equal(radio.recordCoverUrl, tracks[0].thumbnail, 'a late enlarged load cannot replace the fallback');
  await radio.syncRecordCover(element);
  assert.equal(images.length, 2, 'polls reuse the successful fallback');
  assert.equal(attributes.get('data-loaded'), tracks[0].thumbnail, 'polls retain actual SVG load evidence');

  radio.state.position = 1;
  const second = radio.syncRecordCover(element), slow = images.at(-1), lateSlowLoad = slow.onload;
  assert.equal(radio.recordCoverUrl, '', 'previous-track artwork is cleared before loading');
  assert.equal(attributes.has('data-loaded'), false);
  [...timers.values()][0]();
  assert.equal(images.at(-1).src, tracks[1].thumbnail, 'a stalled enlargement falls back');
  images.at(-1).onload();
  svgLoaded();
  await second;
  lateSlowLoad();
  assert.equal(radio.recordCoverUrl, tracks[1].thumbnail);

  radio.state.position = 2;
  const third = radio.syncRecordCover(element), staleLoad = images.at(-1).onload;
  radio.state.position = 0;
  const fourth = radio.syncRecordCover(element);
  await third;
  staleLoad();
  assert.equal(radio.recordCoverUrl, '', 'a cancelled track cannot paint the new track');
  images.at(-1).onload();
  svgLoaded();
  await fourth;
  assert.equal(radio.recordCoverUrl, tracks[0].thumbnail.replace('w120-h120', 'w544-h544'),
    'a later successful enlargement is usable');

  radio.state.position = 1;
  const svgFailure = radio.syncRecordCover(element);
  images.at(-1).onload();
  attributes.set('href', radio.recordCoverUrl);
  radio.recordCoverError(element);
  assert.equal(images.at(-1).src, tracks[1].thumbnail, 'an actual SVG image error also falls back');
  images.at(-1).onload();
  svgLoaded();
  await svgFailure;
  assert.equal(attributes.get('data-loaded'), tracks[1].thumbnail);

  radio.state.position = 2;
  const missing = radio.syncRecordCover(element);
  images.at(-1).onerror();
  images.at(-1).onerror();
  await missing;
  assert.equal(radio.recordCoverUrl, '', 'missing originals leave the record placeholder');
  assert.equal(timers.size, 0);

  radio.state.position = 1;
  const delayedOriginal = radio.syncRecordCover(element);
  images.at(-1).onerror();
  const original = images.at(-1);
  [...timers.values()][0]();
  await delayedOriginal;
  assert.equal(radio.recordCoverUrl, '', 'a slow original does not block preparation forever');
  original.onload();
  svgLoaded();
  assert.equal(attributes.get('data-loaded'), tracks[1].thumbnail,
    'a later successful original restores the label without resetting the session');

  radio.state.position = 0;
  const leaving = radio.syncRecordCover(element), lateOnNavigation = images.at(-1).onload;
  radio.destroyArtwork = () => {};
  radio.destroy();
  await leaving;
  lateOnNavigation();
  assert.equal(timers.size, 0, 'navigation cancels the image timeout');
  assert.equal(radio.recordCoverUrl, '');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
