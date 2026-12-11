"""Exercise the document status owner over /live/ws push with dock, Home, and row consumers."""
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("path", ["/playlist/7", "/album?browse=album", "/"])
def test_status_is_shared_across_mounts_refreshes_and_recovery(path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise playback status")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const root = 'src/yt_playlist/web/static/';
const playerSource = fs.readFileSync(root + 'player-card.js', 'utf8');
const tableSource = fs.readFileSync(root + 'track-tables.js', 'utf8');
const homeSource = fs.readFileSync(root + 'home.js', 'utf8');
const statusSource = fs.readFileSync(root + 'playback-status.js', 'utf8');
const window = new EventTarget(), document = new EventTarget();
window.playbackController = {state: () => null, observeYouTube() {}};
const homePage = process.argv[1] === '/';
const location = new URL('http://localhost' + process.argv[1]);
let table = {isConnected: true};
function row(vid) {
  const classes = new Set();
  return {vid, dataset: {vid}, classList: {add: c => classes.add(c), remove: c => classes.delete(c),
    contains: c => classes.has(c)}, getAttribute: name => name === 'data-vid' ? vid : null,
    closest: selector => selector === 'table' ? table : null};
}
let rows = [row('one'), row('two')];
document.readyState = 'loading';
document.body = new EventTarget();
const homeElement = {closest: () => null, querySelector: () => null};
document.getElementById = id => id === 'home' && homePage ? homeElement : null;
document.querySelectorAll = selector => selector === 'tr[data-vid]' ? rows : [];
document.querySelector = selector => selector === 'tr[data-vid]' ? rows[0] :
  rows.find(r => selector === 'tr[data-vid="' + r.vid + '"]') || null;
let nextTimer = 0;
const intervals = new Map(), timeouts = new Map(), calls = [], sockets = [];
const setIntervalMock = (fn, ms) => { intervals.set(++nextTimer, {fn, ms}); return nextTimer; };
const clearIntervalMock = id => intervals.delete(id);
const setTimeoutMock = (fn, ms) => { timeouts.set(++nextTimer, {fn, ms}); return nextTimer; };
const clearTimeoutMock = id => timeouts.delete(id);
const tickInterval = ms => [...intervals.values()].filter(t => t.ms === ms).forEach(t => t.fn());
const tickTimeout = ms => {
  const matching = [...timeouts.entries()].filter(([, t]) => t.ms === ms);
  for (const [id, t] of matching) { timeouts.delete(id); t.fn(); }
};
const count = url => calls.filter(c => c.url === url).length;
class FakeWebSocket extends EventTarget {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  constructor(url) {
    super();
    this.url = url;
    this.readyState = FakeWebSocket.CONNECTING;
    this.sent = [];
    sockets.push(this);
  }
  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.dispatchEvent(new Event('open'));
  }
  push(payload) {
    this.dispatchEvent(Object.assign(new Event('message'), {data: JSON.stringify(payload)}));
  }
  send(data) { this.sent.push(JSON.parse(data)); }
  close() {
    if (this.readyState === FakeWebSocket.CLOSED) return;
    this.readyState = FakeWebSocket.CLOSED;
    this.dispatchEvent(new Event('close'));
  }
}
const snapshot = vid => ({connected: true, radio: true, radio_ready: true,
  sensor_health: {verified: true}, now_playing: {video_id: vid, title: vid, artist: 'Artist',
    paused: false, likeStatus: 'LIKE', playlist_ytm_id: 'PLRADIO', source: {kind: 'radio'}}});
let liveHeader = '0';
const okJson = body => Promise.resolve({ok: true,
  headers: {get: name => name.toLowerCase() === 'x-live-version' ? liveHeader : null},
  json: async () => body});
let response = () => okJson(snapshot('one'));
function fetch(url, options) {
  calls.push({url, options});
  if (url === '/bridge/status') return response(options);
  if (url.endsWith('/cells')) return Promise.resolve({ok: true, json: async () => ({cells: [], pending: 1})});
  if (url === '/sync/active' || url === '/sync/recent') return Promise.resolve({json: async () => ({})});
  throw Error('Unexpected request ' + url);
}
const context = vm.createContext({window, document, location, URL, CustomEvent, AbortController,
  WebSocket: FakeWebSocket, fetch, console,
  setInterval: setIntervalMock, clearInterval: clearIntervalMock,
  setTimeout: setTimeoutMock, clearTimeout: clearTimeoutMock});
vm.runInContext(statusSource, context);
vm.runInContext(fs.readFileSync(root+'rating-actions.js','utf8'),context);
vm.runInContext(playerSource, context);
vm.runInContext(tableSource, context);
vm.runInContext(homeSource, context);
function mountDock() {
  const dock = vm.runInContext('playerStatus()', context);
  const listener = e => dock.apply(e.detail);
  window.addEventListener('bridge-status', listener);
  dock.init(); dock.init();
  return {dock, unmount: () => window.removeEventListener('bridge-status', listener)};
}
const first = mountDock();
let home;
if (homePage) {
  home = vm.runInContext('homeStatus()', context);
  home.$el = homeElement;
  window.addEventListener('bridge-status', e => home.applyBridgeStatus(e.detail));
  home.init(); home.init();
}
const flush = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  document.dispatchEvent(new Event('DOMContentLoaded'));
  await flush();
  assert.equal(sockets.length, 1);
  assert.equal(sockets[0].url, 'ws://localhost/live/ws');
  sockets[0].open();
  await flush();
  assert.equal(count('/bridge/status'), 1, 'initial load fetches once without steady-state polling');
  // Matching hello version causes zero redundant fetch; newer hello version reconciles immediately.
  sockets[0].push({type: 'hello', playback: 0});
  await flush();
  assert.equal(count('/bridge/status'), 1, 'matching hello version does not double-fetch');
  liveHeader = '1';
  response = () => okJson(snapshot('one'));
  sockets[0].push({type: 'hello', playback: 1});
  await flush();
  assert.equal(count('/bridge/status'), 2, 'advanced hello version reconciles missed startup event');
  assert.equal(first.dock.nowPlaying.video_id, 'one');
  assert(rows[0].classList.contains('now-playing'));
  if (home) assert.equal(home.radioPlaybackState, 'playing');

  // Server push invalidation updates every mounted consumer without any polling interval.
  liveHeader = '2';
  response = () => okJson(snapshot('two'));
  sockets[0].push({type: 'playback'});
  await flush();
  assert.equal(count('/bridge/status'), 3);
  assert.equal(first.dock.nowPlaying.video_id, 'two');
  assert(rows[1].classList.contains('now-playing'));
  if (home) {
    assert.equal(home.nowPlaying.video_id, 'two');
    home.nowPlaying.likeStatus = 'DISLIKE';
    assert.equal(window.playbackStatus.snapshot.now_playing.likeStatus, 'LIKE');
  }

  // Radio live subscription forwards subscribe state, reconciles missed updates via subscribed version, and dispatches radio-live-update.
  let radioPushes = 0;
  window.addEventListener('radio-live-update', () => { radioPushes++; });
  window.playbackStatus.noteRadioVersion('1');
  window.playbackStatus.subscribeRadio(true);
  assert.deepEqual(sockets[0].sent.at(-1), {type: 'subscribe', radio: true});
  sockets[0].push({type: 'subscribed', radio: 1});
  assert.equal(radioPushes, 0, 'matching subscribed radio version does not double-fetch');
  sockets[0].push({type: 'subscribed', radio: 2});
  assert.equal(radioPushes, 1, 'advanced subscribed radio version reconciles missed transition');
  window.playbackStatus.noteRadioVersion('2');
  sockets[0].push({type: 'radio'});
  assert.equal(radioPushes, 2);

  // A new table and dock receive the cached snapshot without creating another WebSocket.
  first.unmount();
  table.isConnected = false;
  table = {isConnected: true}; rows = [row('one'), row('two')];
  document.dispatchEvent(new Event('htmx:afterSwap'));
  const replacement = mountDock().dock;
  assert.equal(replacement.nowPlaying.video_id, 'two');
  assert(rows[1].classList.contains('now-playing'));
  vm.runInContext(statusSource, context);
  vm.runInContext(tableSource, context);
  window.playbackStatus.start();
  assert.equal(sockets.length, 1);
  assert.equal(count('/bridge/status'), 3);

  // Transient HTTP failures retain the song, preserve radio state, and recover cleanly.
  for (const failure of [
    () => Promise.reject(Error('offline')),
    () => Promise.resolve({ok: false}),
    () => Promise.resolve({ok: true, json: async () => { throw Error('invalid JSON'); }}),
    () => Promise.resolve({ok: true, json: async () => ({})}),
  ]) {
    response = failure;
    window.playbackStatus.refresh(); await flush();
    assert.equal(replacement.connected, true, 'preserve known connection on a transient failure');
    assert.equal(replacement.nowPlaying.video_id, 'two', 'the dock retains the last confirmed song');
    assert.equal(replacement.statusPending, true);
    assert.equal(replacement.timing.position, null);
    assert.equal(window.playbackStatus.snapshot.now_playing, undefined);
    assert.equal(window.playbackStatus.snapshot.radio, true, 'preserve active radio across transient fetch failure');
    assert(rows.every(r => !r.classList.contains('now-playing')));
    if (home) {
      assert.equal(home.radioPlaybackState, '');
      assert.equal(home.sensorHealth, null);
    }
  }

  // Hidden tab stays subscribed across a brief bridge disconnect and recovers on reconnect (#2412).
  document.hidden = true;
  document.dispatchEvent(new Event('visibilitychange')); await flush();
  response = () => Promise.resolve({ok: true, json: async () => ({connected: false, radio: true, radio_ready: true})});
  sockets[0].push({type: 'playback'}); await flush();
  assert.equal(replacement.connected, false);
  assert.equal(replacement.nowPlaying, null);
  assert.equal(replacement.statusPending, false);
  response = () => Promise.resolve({ok: true, json: async () => snapshot('one')});
  sockets[0].push({type: 'playback'}); await flush();
  assert.equal(replacement.connected, true, 'hidden tab recovers immediately after bridge reconnect');
  assert.equal(replacement.nowPlaying.video_id, 'one');
  assert(rows[0].classList.contains('now-playing'));
  if (home) assert.equal(home.radioPlaybackState, 'playing');

  // Returning to the visible tab refreshes immediately.
  const beforeVisible = count('/bridge/status');
  document.hidden = false;
  document.dispatchEvent(new Event('visibilitychange')); await flush();
  assert.equal(count('/bridge/status'), beforeVisible + 1);

  const cells = count('/playlist/7/cells');
  tickInterval(2500); await flush();
  if (location.pathname.startsWith('/playlist/')) assert(count('/playlist/7/cells') > cells,
    'metadata continues independently of status push');

  // WebSocket drop reconnects with backoff, re-subscribes radio, and refreshes status.
  const beforeDrop = count('/bridge/status');
  const beforeRadioReconnect = radioPushes;
  sockets[0].close();
  tickTimeout(250);
  assert.equal(sockets.length, 2);
  sockets[1].open(); await flush();
  assert.deepEqual(sockets[1].sent.at(-1), {type: 'subscribe', radio: true});
  assert.equal(count('/bridge/status'), beforeDrop + 1);
  assert.equal(radioPushes, beforeRadioReconnect + 1);

  // A resumable paused player remains actionable through a timed-out status request.
  const saved = {video_id:'saved', title:'Saved player', paused:true};
  response = () => Promise.resolve({ok:true,json:async () => ({connected:true,resumable_player:saved})});
  window.playbackStatus.refresh(); await flush();
  assert.equal(replacement.nowPlaying.video_id,'saved');
  assert.equal(replacement.resumeMode,'player');
  let timedOutSignal;
  response = options => new Promise((resolve,reject) => {
    timedOutSignal=options.signal;
    options.signal.addEventListener('abort', () => reject(Error('timeout')), {once:true});
  });
  const beforeTimeout=count('/bridge/status');
  window.playbackStatus.refresh();
  assert.equal(count('/bridge/status'),beforeTimeout+1);
  tickTimeout(7000); await flush();
  assert(timedOutSignal.aborted);
  assert.equal(replacement.nowPlaying.video_id,'saved');
  assert.equal(replacement.nowPlaying.paused,true);
  assert.equal(window.playbackStatus.snapshot.now_playing,undefined);
  response = () => Promise.resolve({ok:true,json:async () => snapshot('one')});
  tickTimeout(2000); await flush();
  assert.equal(replacement.resumeMode,null);
  assert.equal(replacement.nowPlaying.video_id,'one');

  // Slow requests cannot overlap. Suspending the page closes the socket, aborts them, and ignores stale completion.
  let release, signal;
  response = options => { signal = options.signal; return new Promise(resolve => { release = resolve; }); };
  const before = count('/bridge/status');
  window.playbackStatus.refresh();
  window.playbackStatus.start();
  assert.equal(count('/bridge/status'), before + 1);
  window.dispatchEvent(new Event('pagehide'));
  assert.equal(signal.aborted, true);
  assert.equal(sockets[1].readyState, FakeWebSocket.CLOSED);
  response = () => Promise.resolve({ok: true, json: async () => snapshot('two')});
  window.dispatchEvent(new Event('pageshow'));
  window.dispatchEvent(new Event('pageshow'));
  await flush();
  assert.equal(sockets.length, 3);
  sockets[2].open(); await flush();
  release({ok: true, json: async () => snapshot('one')}); await flush();
  assert.equal(count('/bridge/status'), before + 2);
  assert.equal(replacement.nowPlaying.video_id, 'two');
  assert(rows[1].classList.contains('now-playing'));

  // Suspended documents stay stopped across visibility changes.
  window.playbackStatus.stop();
  const stoppedCount = count('/bridge/status');
  document.dispatchEvent(new Event('visibilitychange')); await flush();
  assert.equal(count('/bridge/status'), stoppedCount, 'a suspended document stays stopped');
  home?.destroy();
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([node, "-e", script, path], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
