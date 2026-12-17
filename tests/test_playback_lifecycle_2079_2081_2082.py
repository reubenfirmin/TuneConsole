"""Focused regression checks for #2079, #2081, #2082, and #2084."""
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _run_node(script: str):
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required for frontend/extension lifecycle tests')
    result = subprocess.run([node, '-e', script], cwd=ROOT, capture_output=True, text=True, check=False, timeout=15)
    assert result.returncode == 0, result.stderr


def test_2079_2081_2082_controller_restore_listen_timers_and_client_header():
    _run_node(r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const listeners = new Map();
const storage = new Map();
const fetchCalls = [];
const timers = new Map();
let timerSeq = 0;

// Seed a restored On Air queue and one pending local listen receipt before loading controller.
storage.set('tuneconsole.playback.queue', JSON.stringify({
  entries: [{
    source: 'youtube', videoId: 'vid1', playlistId: 9, occurrenceId: 10,
    radio: {episode_id: 'ep-stopped'},
  }],
  index: 0, position: 12, playbackId: 'a'.repeat(32),
}));
const pendingCapture = '11111111-1111-4111-8111-111111111111';
storage.set('tuneconsole.playback.listen.' + pendingCapture, JSON.stringify({
  mediaUrl: '/local-audio/track-1',
  pending: {capture: pendingCapture, recording: 'rec-1', audible: 35},
}));

const localStorage = {
  get length() { return storage.size; },
  key: i => [...storage.keys()][i] ?? null,
  getItem: k => storage.has(k) ? storage.get(k) : null,
  setItem: (k, v) => storage.set(k, String(v)),
  removeItem: k => storage.delete(k),
};
const windowObj = {
  localStorage,
  navigator: {locks: {request: (_name, _opts, fn) => fn({name: _name})}},
  addEventListener: (type, fn) => {
    if (!listeners.has(type)) listeners.set(type, []);
    listeners.get(type).push(fn);
  },
  dispatchEvent: event => {
    for (const fn of listeners.get(event.type) || []) fn(event);
    return true;
  },
};
const dispatch = (type, detail) => windowObj.dispatchEvent({type, detail});

let listenStatus = 503;
const context = vm.createContext({
  window: windowObj,
  document: {
    currentScript: {src: 'http://127.0.0.1:8765/static/app-shell.js?v=shell-abc'},
    addEventListener() {},
  },
  location: {origin: 'http://127.0.0.1:8765'},
  performance: {now: () => 1000},
  console: {debug() {}, info() {}, warn: (...args) => console.error(...args)},
  URLSearchParams,
  CustomEvent: class extends Event { constructor(type, opts = {}) { super(type); this.detail = opts.detail; } },
  AbortController,
  AbortSignal,
  crypto: {getRandomValues: arr => { arr.fill(7); return arr; }},
  Intl,
  setTimeout: (fn, ms) => { const id = ++timerSeq; timers.set(id, {fn, ms}); return id; },
  clearTimeout: id => timers.delete(id),
  fetch: async (url, opts = {}) => {
    fetchCalls.push({url, headers: opts.headers || {}});
    if (String(url).startsWith('/playback/local-listen/')) {
      return {ok: listenStatus === 204, status: listenStatus};
    }
    if (String(url).startsWith('/playback/playlist/')) {
      return {ok: true, status: 200, json: async () => ({
        entry: {source: 'youtube', videoId: 'vid2', playlistId: 5, occurrenceId: 6},
      })};
    }
    if (String(url) === '/play') {
      return {ok: true, status: 200, json: async () => ({ok: true, playback_id: 'b'.repeat(32)})};
    }
    return {ok: true, status: 200, json: async () => ({ok: true})};
  },
});

for (const file of ['playback-sources.js', 'playback-storage.js', 'playback-radio.js', 'playback-controller.js']) {
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
}
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/queue-slot-delivery.js', 'utf8'), context);
const controller = windowObj.playbackController;

(async () => {
  // #2079: A restored On Air entry is cleared when radio-state reports that episode stopped.
  assert.equal(controller.state().restored, true);
  assert.equal(controller.state().entry.radio.episode_id, 'ep-stopped');
  // Unrelated episode stop must not clear it.
  dispatch('radio-state', {active: false, episode_id: 'ep-other'});
  assert.equal(controller.state().entry.radio.episode_id, 'ep-stopped');
  // Matching stopped episode clears the restored queue cleanly.
  dispatch('radio-state', {active: false, episode_id: 'ep-stopped'});
  assert.equal(controller.state(), null);
  assert.equal(localStorage.getItem('tuneconsole.playback.queue'), null);

  // #2081: Repeated online events replace (never stack) local-listen retry timers, and pagehide clears them.
  const flush = async () => { for (let i = 0; i < 15; i++) await Promise.resolve(); };
  // Drain the 3 internal submitListen attempts (2 retry sleeps).
  for (let i = 0; i < 6; i++) {
    await flush();
    const pending = [...timers.entries()].filter(([, t]) => t.ms <= 1200);
    for (const [id, t] of pending) { timers.delete(id); t.fn(); }
  }
  await flush();
  assert.equal(timers.size, 1, 'exactly one backoff timer scheduled for pending listen');
  dispatch('online');
  await flush();
  // Fire internal retry sleeps from the online retry.
  for (let i = 0; i < 6; i++) {
    await flush();
    const pending = [...timers.entries()].filter(([, t]) => t.ms <= 1200);
    for (const [id, t] of pending) { timers.delete(id); t.fn(); }
  }
  await flush();
  assert.equal(timers.size, 1, 'online retry replaces the prior timer instead of stacking');
  dispatch('pagehide');
  assert.equal(timers.size, 0, 'pagehide clears pending listen retry timers');

  // #2082: controller exposes clientAsset and sends X-Playback-Client on /play and queue-slot delivery.
  assert.equal(controller.clientAsset, 'http://127.0.0.1:8765/static/app-shell.js?v=shell-abc');
  windowObj.deliverQueueSlots('/radio/rotate', entry => entry?.playlistId ? {
    episode_id: 'ep-1', occurrence_id: entry.occurrenceId,
  } : null);
  await controller.play([{source: 'youtube', videoId: 'vid2', playlistId: 5, occurrenceId: 6, radio: {episode_id: 'ep-1'}}]);
  await flush();
  const playCall = fetchCalls.find(c => c.url === '/play');
  const rotateCall = fetchCalls.find(c => c.url === '/radio/rotate');
  assert(playCall, 'missing /play in ' + JSON.stringify(fetchCalls));
  assert(rotateCall, 'missing /radio/rotate in ' + JSON.stringify(fetchCalls));
  assert.equal(playCall.headers['X-Playback-Client'], 'http://127.0.0.1:8765/static/app-shell.js?v=shell-abc');
  assert.equal(rotateCall.headers['X-Playback-Client'], 'http://127.0.0.1:8765/static/app-shell.js?v=shell-abc');
})().catch(err => { console.error(err); process.exitCode = 1; });
""")


def test_2081_2084_worker_navigate_cancels_radio_intent_and_queue_report_has_observer_fields():
    _run_node(r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const saved = {};
const reports = [];
const context = vm.createContext({
  URL,
  Date,
  console: {log() {}, warn() {}},
  setTimeout,
  clearTimeout,
  chrome: {
    storage: {local: {
      get: async key => ({[key]: saved[key] ?? null}),
      set: async obj => Object.assign(saved, obj),
    }},
    runtime: {getManifest: () => ({version: '0.1.99'})},
    scripting: {executeScript: async details => {
      if (details.files) return [{result: null}];
      return [{result: {
        ok: true, observerVersion: 25, playback_synced: false, refresh: 'waiting for native slot match',
        mismatch: 'selected row',
        viewRefresh: 'waiting for playback refresh', autoplay: 'off',
        native: {available: true, videoIds: ['a', 'b'], playlistIds: ['PL1'], selectedIndex: 0,
                 selectedItem: {videoId: 'a'}},
        player: {playlist_ytm_id: 'PL1', video_id: 'b'},
        refreshRequest: {attempts: 0, error: null},
      }}];
    }},
  },
});
vm.runInContext(fs.readFileSync('extension/worker/intents.js', 'utf8'), context);
vm.runInContext(fs.readFileSync('extension/worker/radio.js', 'utf8'), context);

(async () => {
  const radio = context.createRadioSession({
    pickTab: async () => ({id: 1}),
    warn() {},
    report: frame => reports.push(frame),
  });
  await radio.update({playlist: 'PL1', videoIds: ['a', 'b'], refresh: true});
  assert.equal(reports.length, 1);
  assert.equal(reports[0].observerVersion, 25);
  assert.equal(reports[0].nativeAvailable, true);
  assert.equal(reports[0].selectedVideo, 'a');
  assert.equal(reports[0].playerVideo, 'b');
  assert.equal(reports[0].mismatch, 'selected row');
  assert.equal(reports[0].refresh, 'waiting for native slot match');
  assert(saved['radio-intent'], 'unsynced radio intent retained before cancel');
  await radio.cancel();
  assert.equal(saved['radio-intent'], null, 'cancel clears retained radio-intent');

  // Verify extension/background.js cancels retained radio intent on non-continuation navigate.
  const bg = fs.readFileSync('extension/background.js', 'utf8');
  assert.match(bg, /if\s*\(frame\.continuation\s*!==\s*true\)\s*await\s+radio\.cancel\(\)/);
})().catch(err => { console.error(err); process.exitCode = 1; });
""")


def test_2680_local_listen_captures_audible_ranges_and_duration_without_ffprobe():
    _run_node(r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

let now = 1000;
const fetchCalls = [];
const storage = new Map();
const localStorage = {
  get length() { return storage.size; },
  key: i => [...storage.keys()][i] ?? null,
  getItem: k => storage.has(k) ? storage.get(k) : null,
  setItem: (k, v) => storage.set(k, String(v)),
  removeItem: k => storage.delete(k),
};

class FakeAudio extends EventTarget {
  constructor() {
    super();
    this.src = '';
    this.duration = NaN;
    this.currentTime = 0;
    this.paused = true;
    this.ended = false;
    this.seeking = false;
    this.muted = false;
    this.volume = 1;
    this.playbackRate = 1;
  }
  getAttribute(name) { return name === 'src' ? (this.src || null) : null; }
  removeAttribute(name) { if (name === 'src') this.src = ''; }
  load() {}
  pause() { this.paused = true; }
  async play() { this.paused = false; }
}

const createdAudio = [];
const windowObj = Object.assign(new EventTarget(), {
  localStorage,
  navigator: {locks: {request: (_name, _opts, fn) => fn({name: _name})}},
});
const context = vm.createContext({
  window: windowObj,
  document: {
    currentScript: {src: 'http://127.0.0.1:8765/static/app-shell.js?v=test'},
    body: {appendChild: el => { createdAudio.push(el); return el; }},
    createElement: tag => { assert.equal(tag, 'audio'); return new FakeAudio(); },
    addEventListener() {},
  },
  location: {origin: 'http://127.0.0.1:8765'},
  performance: {now: () => now},
  console: {debug() {}, info() {}, warn: (...args) => console.error(...args)},
  URLSearchParams,
  CustomEvent: class extends Event { constructor(type, opts = {}) { super(type); this.detail = opts.detail; } },
  AbortController,
  AbortSignal,
  crypto: {getRandomValues: arr => { arr.fill(9); return arr; }},
  Intl,
  setTimeout,
  clearTimeout,
  fetch: async (url, opts = {}) => {
    fetchCalls.push({url, body: opts.body ? JSON.parse(opts.body) : null});
    if (String(url).startsWith('/playback/playlist/')) {
      return {ok: true, status: 200, json: async () => ({
        entry: {
          source: 'local', localId: 'loc-1', mediaUrl: '/local-audio/loc-1',
          recordingId: 42, recordingReference: 'ref-42', playlistId: 7, occurrenceId: 19,
          duration: 0, generated: true, radio: {episode_id: 'ep-unprobed'},
        },
      })};
    }
    if (String(url).startsWith('/playback/local-listen/')) {
      return {ok: true, status: 204};
    }
    return {ok: true, status: 200, json: async () => ({ok: true})};
  },
});

for (const file of ['playback-sources.js', 'playback-storage.js', 'playback-radio.js', 'playback-controller.js']) {
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
}

const controller = windowObj.playbackController;
(async () => {
  await controller.play([{
    source: 'local', localId: 'loc-1', mediaUrl: '/local-audio/loc-1',
    recordingId: 42, recordingReference: 'ref-42', playlistId: 7, occurrenceId: 19,
    duration: 0, generated: true, radio: {episode_id: 'ep-unprobed'},
  }]);
  const audio = createdAudio[0];
  assert(audio, 'local audio element created');
  // Audio metadata now reveals decoded duration (60s) even though server entry.duration was 0.
  audio.duration = 60;
  now += 1500;
  audio.currentTime = 1.5;
  audio.dispatchEvent(new Event('timeupdate'));
  const interruption = controller.radioInterruption('ep-unprobed');
  assert.equal(interruption.occurrence_id, 19);
  assert.equal(interruption.exit.reason, 'interrupted');
  assert(interruption.exit.started > 0);
  assert(Math.abs(interruption.exit.audible - 1.5) < 1e-6, 'expected 1.5s audible, got ' + interruption.exit.audible);

  // Advancing past the 30s threshold submits /playback/local-listen using decoded audio.duration.
  now += 31000;
  audio.currentTime = 32.5;
  audio.dispatchEvent(new Event('timeupdate'));
  await new Promise(resolve => setTimeout(resolve, 20));
  const listenCall = fetchCalls.find(c => c.url === '/playback/local-listen/loc-1');
  assert(listenCall, 'expected /playback/local-listen submission without pre-probed duration');
  assert.equal(listenCall.body.recording, 'ref-42');
  assert(listenCall.body.audible >= 32.5);
})().catch(err => { console.error(err); process.exitCode = 1; });
""")
