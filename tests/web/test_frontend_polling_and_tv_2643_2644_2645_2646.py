"""Regression tests for #2643, #2644, #2645, and #2646 frontend fixes."""
import json
from pathlib import Path
import shutil
import subprocess
import time

from fastapi.testclient import TestClient
import pytest

from tests.template_support import web_templates
from yt_playlist.controllers.sync_commands import SyncCommands
from yt_playlist.web.jobs import SyncJobs
from yt_playlist.web.app import create_app


JS_FILES = [
    'src/yt_playlist/web/static/tv.js',
    'src/yt_playlist/web/static/playback-status.js',
    'src/yt_playlist/web/static/audio-vibe-collection.js',
    'src/yt_playlist/web/static/audio-vibe-cards.js',
    'src/yt_playlist/web/static/track-tables.js',
    'src/yt_playlist/web/static/home.js',
    'src/yt_playlist/web/static/app-update.js',
    'src/yt_playlist/web/static/storage-maintenance.js',
    'src/yt_playlist/web/static/radio.js',
    'src/yt_playlist/web/static/radio-artwork.js',
    'src/yt_playlist/web/static/home-discovery.js',
    'src/yt_playlist/web/static/custom-commands.js',
    'src/yt_playlist/web/static/setup-status.js',
    'src/yt_playlist/web/static/artist-start.js',
    'src/yt_playlist/web/static/account-growth.js',
    'src/yt_playlist/web/static/listening-editorial.js',
    'src/yt_playlist/web/static/listening-analytics.js',
    'src/yt_playlist/web/static/album-player.js',
]


def _run_node(script: str, *, module: bool = False):
    node = shutil.which('node')
    assert node is not None
    args = [node, '--input-type=module', '-e', script] if module else [node, '-e', script]
    res = subprocess.run(args, cwd=Path(__file__).resolve().parents[2],
                         capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stdout + res.stderr


def test_all_edited_js_files_pass_node_syntax_check():
    node = shutil.which('node')
    assert node is not None
    root = Path(__file__).resolve().parents[2]
    for rel in JS_FILES:
        res = subprocess.run([node, '--check', rel], cwd=root, capture_output=True, text=True, check=False)
        assert res.returncode == 0, f'{rel}: {res.stdout}{res.stderr}'


def test_2644_tv_keeps_mounted_player_out_of_display_none_and_avoids_1hz_broadcast():
    templates = web_templates()
    html = templates.get_template('_partials/tv.html').render(tv_max_minutes=15)
    assert 'x-show="visible || playerMounted"' in html
    assert "'tv-session-hidden': !visible && playerMounted" in html
    assert ':inert="!visible"' in html

    css = Path('src/yt_playlist/web/static/app-styles.css').read_text(encoding='utf-8')
    assert '.tv-session.tv-session-hidden' in css
    assert 'visibility: hidden' in css

    _run_node(r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

let published = 0;
let progressEvents = 0;
let intervals = [];
const timeouts = [];
const tvIframe = {isConnected: true, style: {}};
const playerMock = {
  setSizeCalls: [],
  setSize(w, h) { this.setSizeCalls.push([w, h]); },
  getIframe() { return tvIframe; },
  getCurrentTime() { return currentTime; },
  getDuration() { return 120; },
  getPlayerState() { return 1; },
  playVideo() {},
  pauseVideo() {},
  isMuted() { return false; },
  getVolume() { return 100; },
};
let currentTime = 10;
const fetches = [];
const ctx = vm.createContext({
  URLSearchParams,
  AbortController,
  AbortSignal: {timeout: () => ({}), any: () => ({})},
  Event: class Event { constructor(type) { this.type = type; } },
  CustomEvent: class CustomEvent { constructor(type, opts) { this.type = type; this.detail = opts?.detail; } },
  Intl,
  localStorage: {getItem: () => null, setItem() {}, removeItem() {}},
  sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}},
  performance: {now: () => 1000},
  fetch: async (url) => { fetches.push(url); return {ok: true, json: async () => ({ready: true, max_minutes: 15})}; },
  scrollX: 0, scrollY: 0,
  location: {search: '', origin: 'http://127.0.0.1'},
  requestAnimationFrame: (cb) => { cb(); return 1; },
  setTimeout: (fn, ms) => { timeouts.push([fn, ms]); return timeouts.length; },
  clearTimeout() {},
  setInterval: (fn, ms) => { intervals.push([fn, ms]); return intervals.length; },
  clearInterval() {},
  ResizeObserver: class { observe() {} disconnect() {} },
  document: {
    hidden: false,
    body: {classList: {toggle() {}}},
    head: {append() {}},
    querySelector: () => null,
    getElementById: () => null,
    createElement: () => ({style: {}}),
    addEventListener() {},
    removeEventListener() {},
  },
  window: {
    YT: {Player: function(mount, opts) {
      this._opts = opts;
      Object.assign(this, playerMock);
      setTimeout(() => opts.events.onReady({target: this}), 0);
    }},
    dispatchEvent(e) {
      if (e.type === 'tv-playback-state') published++;
      if (e.type === 'tv-playback-progress') progressEvents++;
    },
    addEventListener() {},
    removeEventListener() {},
    playbackController: {switchSource: async fn => fn(() => true)},
  },
});
ctx.globalThis = ctx;
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/tv.js', 'utf8'), ctx);
const tv = vm.runInContext('tvHome(15)', ctx);
tv.$el = {style: {left: '10px', top: '20px', width: '500px'}, offsetHeight: 300};
tv.$refs = {player: {replaceChildren() {}, getBoundingClientRect: () => ({width: 640, height: 360})}};
tv.$nextTick = cb => cb();
tv.init();
tv.visible = true;
tv.playerMounted = true;
tv.items = [{video_id: 'v1', title: 'T', artist: 'A', playlist_id: 1, playlist_title: 'P'}];
tv.setVisible(false);
assert.equal(tv.$el.style.left, '');
assert.equal(tv.$el.style.top, '');

// Hidden document should not schedule readiness or artwork timers.
ctx.document.hidden = true;
tv.visible = true;
tv.ready = false;
tv.playerMounted = false;
const fetchesBeforeHidden = fetches.length;
tv.readiness();
assert.equal(fetches.length, fetchesBeforeHidden);

// Mounting player starts progressTimer that does NOT broadcast tv-playback-state every second.
ctx.document.hidden = false;
tv.visible = true;
tv.setVisible(true);
tv.select(0).then(() => {
  const pubBefore = published;
  intervals.forEach(([fn]) => fn());
  intervals.forEach(([fn]) => fn());
  assert.equal(published, pubBefore);
});
""")


def test_2643_audio_vibes_idle_behavior_and_track_tables_scoping():
    _run_node("""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { AudioVibeCards } from './src/yt_playlist/web/static/audio-vibe-cards.js';

let renderCalls = 0;
let lockCalls = 0;
let requestCalls = 0;
globalThis.document = {hidden: false};
globalThis.window = {addEventListener() {}};
Object.defineProperty(globalThis, 'navigator', {
  configurable: true,
  value: {
    locks: {
      async request(_name, fn) { lockCalls++; return fn(); },
    },
  },
});
const store = new Map();
const root = {addEventListener() {}, querySelector: () => ({hidden: false})};
class TestCards extends AudioVibeCards {
  render() { renderCalls++; }
}
const cards = new TestCards({
  root,
  request: async () => { requestCalls++; return {}; },
  read: (k, fb = null) => (store.has(k) ? JSON.parse(store.get(k)) : fb),
  write: (k, v) => { store.set(k, JSON.stringify(v)); return true; },
  compatible: () => true,
  taxonomy: 'v1',
  renderInspector() {},
  renderSpecialists() {},
});
await Promise.resolve();
assert.equal(cards.hasPendingWork(), false);
const lockCountBeforeIdle = lockCalls;
const renderCountBeforeIdle = renderCalls;
cards.tick();
await Promise.resolve();
assert.equal(lockCalls, lockCountBeforeIdle);
assert.equal(renderCalls, renderCountBeforeIdle);
assert.equal(requestCalls, 0);
""", module=True)

    coll_src = Path('src/yt_playlist/web/static/audio-vibe-collection.js').read_text(encoding='utf-8')
    assert "diagnose('started'" not in coll_src
    assert 'if (run) changed(run);' in coll_src
    assert "document.querySelector('[data-audio-vibe-banner], [data-audio-vibe-card]')" not in coll_src

    _run_node(r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const fetches = [];
const docListeners = new Map();
const winListeners = new Map();
let intervalCount = 0;
const makeRow = (vid, hints = false) => ({
  dataset: {vid, recordingId: '1', occurrence: '1'},
  classList: {classes: new Set(), add(c) { this.classes.add(c); }, remove(c) { this.classes.delete(c); }, contains(c) { return this.classes.has(c); }},
  getAttribute(k) { return k === 'data-vid' ? vid : null; },
  closest() { return null; },
  isConnected: true,
});
const tableRow = makeRow('v1');
const fakeTable = {isConnected: true, querySelectorAll: () => [tableRow]};
tableRow.closest = s => s === 'table' ? fakeTable : null;

const ctx = vm.createContext({
  URL,
  AbortController: class { constructor() { this.signal = {aborted: false, throwIfAborted() {}}; } abort() {} },
  AbortSignal: {any: s => s[0], timeout: () => ({})},
  CustomEvent: class { constructor(t) { this.type = t; } },
  setInterval: () => ++intervalCount,
  clearInterval() {},
  fetch: async (url) => { fetches.push(url); return {ok: true, json: async () => ({})}; },
  location: {pathname: '/playlist/42'},
  document: {
    hidden: false,
    readyState: 'complete',
    querySelector: sel => sel === 'tr[data-vid]' ? tableRow : null,
    querySelectorAll: sel => sel.includes('tr[data-vid]') && !sel.includes('.ghint') ? [tableRow] : [],
    addEventListener(t, fn) { (docListeners.get(t) || docListeners.set(t, []).get(t)).push(fn); },
  },
  window: {
    playbackStatus: {snapshot: {connected: true, now_playing: {video_id: 'other-video', paused: false}}},
    addEventListener(t, fn) { (winListeners.get(t) || winListeners.set(t, []).get(t)).push(fn); },
  },
});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/track-tables.js', 'utf8'), ctx);

// Only 1 visibilitychange listener and 1 bridge-status listener.
assert.equal((docListeners.get('visibilitychange') || []).length, 1);
assert.equal((winListeners.get('bridge-status') || []).length, 1);
// Boot with server-rendered rows makes zero immediate HTTP fetches and does not poll for unrelated video.
assert.equal(fetches.length, 0);
assert.equal(intervalCount, 0);

// Swapping an enriched tr.srow or non-table element triggers zero fetches.
const swapHandlers = docListeners.get('htmx:afterSwap') || [];
for (const fn of swapHandlers) {
  fn({detail: {target: {matches: s => s === 'tr.srow'}}});
  fn({detail: {target: {matches: () => false, querySelectorAll: () => []}}});
}
assert.equal(fetches.length, 0);

// bridge-status for another unrelated video triggers zero /album/track-plays fetches.
for (const fn of winListeners.get('bridge-status')) fn();
assert.equal(fetches.length, 0);
""")


def test_2643_live_ws_sync_topic_and_app_update_and_maintenance_idle(store):
    app = create_app(store, lambda: {}, background_work=False)
    jobs = app.state.ctx.jobs
    with TestClient(app, base_url='http://127.0.0.1') as client:
        html = client.get('/playlists').text
        assert 'id="storage-maintenance"' in html
        assert 'data-active="false"' in html
        assert 'data-phase="idle"' in html

        with client.websocket_connect('ws://127.0.0.1/live/ws') as ws:
            assert ws.receive_json()['type'] == 'playback'
            ws.send_json({'type': 'subscribe', 'sync': True})
            msg = ws.receive_json()
            assert msg == {'type': 'sync', 'state': {'job_id': None}}
            job = jobs.create(kind='library')
            app.state.ctx.live_events.notify('sync')
            updated = ws.receive_json()
            assert updated == {'type': 'sync', 'state': {'job_id': job.id}}
            job.done = True
            app.state.ctx.live_events.notify('sync')
            cleared = ws.receive_json()
            assert cleared == {'type': 'sync', 'state': {'job_id': None}}

    # Verify SyncCommands invokes on_change on job start/finish.
    changes = []
    registry = SyncJobs()
    class Work:
        def start_worker(self, fn, args=()):
            fn(*args)
        def run_worker(self, _key, fn, *args, **kwargs):
            return fn(*args)
    class Exec:
        def run(self, _emit, **_kw):
            return type('Res', (), {'result': {}, 'outcome': 'complete', 'error': None})()
    cmds = SyncCommands(registry, Work(), lambda: Exec(), due=lambda *_a, **_kw: True,
                        state=lambda: {}, enabled=lambda: True, on_change=lambda: changes.append(1))
    cmds.start()
    assert len(changes) >= 2

    # app-update.js must not schedule polling in idle phase 'available'.
    _run_node(r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const timers = [];
const ctx = vm.createContext({
  URLSearchParams,
  AbortSignal: {timeout: () => ({})},
  Event: class { constructor(t) { this.type = t; } },
  setTimeout: (fn, ms) => { timers.push(ms); return timers.length; },
  clearTimeout() {},
  fetch: async () => ({ok: true, status: 200, json: async () => ({phase: 'available', instance: 'a', message: 'Ready'})}),
  location: {hash: '#notices', reload() {}},
  document: {hidden: false, addEventListener() {}, removeEventListener() {}},
  window: {addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true},
});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/app-update.js', 'utf8'), ctx);
const model = vm.runInContext('appUpdate()', ctx);
model.$el = {offsetParent: {}};
(async () => {
  await model.refresh();
  assert.equal(timers.length, 0);
})();
""")

    # storage-maintenance.js skips initial /storage-maintenance/status GET when banner is idle & playbackStatus exists.
    _run_node(r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const fetches = [];
const banner = {dataset: {active: 'false', phase: 'idle'}, hidden: true,
  getAttribute: () => null, setAttribute() {}, textContent: ''};
const ctx = vm.createContext({
  CustomEvent: class { constructor(t) { this.type = t; } },
  fetch: async (u) => { fetches.push(u); return {ok: true, json: async () => ({})}; },
  document: {
    hidden: false,
    readyState: 'complete',
    documentElement: {dataset: {}},
    getElementById: id => id === 'storage-maintenance' ? banner : null,
    addEventListener() {},
  },
  window: {
    playbackStatus: {subscribeMaintenance() {}, isConnected: () => true},
    addEventListener() {},
    setInterval: () => 1,
    clearInterval() {},
  },
});
ctx.window.dispatchEvent = () => {};
ctx.dispatchEvent = () => {};
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/storage-maintenance.js', 'utf8'), ctx);
assert.equal(fetches.length, 0);
""")


def test_2645_radio_paused_motion_geometry_equality_and_observer_filtering():
    radio_html = Path('src/yt_playlist/web/templates/_partials/radio.html').read_text(encoding='utf-8')
    assert '@scroll.passive="scheduleMeasureQueues()"' in radio_html

    _run_node(r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

let motionSyncs = 0;
const ctx = vm.createContext({
  URL, sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}},
  performance: {now: () => 1000},
  requestAnimationFrame: cb => 1,
  cancelAnimationFrame() {},
  document: {hidden: false, addEventListener() {}, removeEventListener() {}},
  window: {addEventListener() {}, removeEventListener() {}},
});
ctx.globalThis = ctx;
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/radio-artwork.js', 'utf8'), ctx);
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/radio.js', 'utf8'), ctx);

const radio = vm.runInContext('radioHome({state: {active: true, playlist_id: "pl1", position: 0, tracks: [{recording_id: 11, video_id: "vid11"}]}})', ctx);
radio.$refs = {playlist: null};
radio.visible = true;
radio.bridgeStatus = {connected: true, now_playing: {paused: false, source: {kind: 'radio'}}};
assert.equal(radio.artworkView.moving, true);
radio.syncRecordPlayback({connected: true, now_playing: {paused: false, recording_id: 11, video_id: 'vid11', source: {kind: 'album'}}});
assert.equal(radio.artworkView.moving, true, 'playing the On Air track keeps artwork moving even with album source');
radio.syncRecordPlayback({connected: true, now_playing: {paused: false, recording_id: 99, video_id: 'vid99', source: {kind: 'album'}}});
assert.equal(radio.artworkView.moving, false, 'playing a different album track pauses On Air artwork');
radio.syncArtworkMotion = () => { motionSyncs++; };
radio.syncRecordPlayback({connected: true, now_playing: {paused: true, source: {kind: 'radio'}}});
assert.equal(radio.artworkView.moving, false);
assert.equal(motionSyncs, 1);

// measureQueues skips mutating fieldArea/drawingSpace/queueCenters when geometry is unchanged.
const artwork = vm.runInContext('radioArtwork()', ctx);
artwork.artworkView = {connectedSlot: 0, directionCount: 1};
const fixedRect = {left: 10, top: 20, width: 400, height: 200};
const plRect = {height: 300};
artwork.$refs = {
  fieldContent: {getBoundingClientRect: () => fixedRect},
  junction: {closest: () => null, getBoundingClientRect: () => ({left: 0, top: 100, width: 800, height: 112})},
  directions: {querySelectorAll: () => [{dataset: {slot: '0'}, getBoundingClientRect: () => ({left: 100, width: 100})}]},
  playlist: {querySelector: () => null, getBoundingClientRect: () => plRect},
  tuningControl: {getBoundingClientRect: () => ({left: 380, top: 110, width: 40})},
};
artwork.measureQueues();
const firstField = artwork.fieldArea;
const firstSpace = artwork.drawingSpace;
const firstCenters = artwork.queueCenters;
artwork.measureQueues();
assert.equal(artwork.fieldArea, firstField);
assert.equal(artwork.drawingSpace, firstSpace);
assert.equal(artwork.queueCenters, firstCenters);
""")

    _run_node(r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

let observerCallback = null;
let observeCalls = 0;
const observedTile = {
  dataset: {discoveryKind: 'track', discoveryId: 't1', discoveryOffer: 'o1'},
  closest: () => ({dataset: {discoveryOffer: 'o1'}}),
  isConnected: true,
  checkVisibility: () => true,
};
const home = {
  id: 'home',
  parentElement: null,
  contains: node => node === observedTile,
  querySelectorAll: () => [observedTile],
};
const ctx = vm.createContext({
  crypto: {randomUUID: () => 'id-1'},
  AbortController,
  IntersectionObserver: class { observe() { observeCalls++; } unobserve() {} disconnect() {} },
  MutationObserver: class { constructor(cb) { observerCallback = cb; } observe() {} disconnect() {} },
  queueMicrotask: fn => fn(),
  setTimeout, clearTimeout,
  document: {
    hidden: false,
    getElementById: id => id === 'home' ? home : null,
    addEventListener() {},
  },
  window: {addEventListener() {}},
});
ctx.window.IntersectionObserver = ctx.IntersectionObserver;
ctx.globalThis = ctx;
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/home-discovery.js', 'utf8'), ctx);
ctx.syncDiscoveryExposure();
const before = home.querySelectorAllCalls || 0;
let qCalls = 0;
home.querySelectorAll = () => { qCalls++; return [observedTile]; };

// SVG mutations inside radio-history-art should not trigger syncDiscoveryExposure.
observerCallback([{
  type: 'attributes',
  attributeName: 'style',
  target: {nodeType: 1, namespaceURI: 'http://www.w3.org/2000/svg', contains: () => true},
}]);
assert.equal(qCalls, 0);
""")


def test_2646_htmx_guards_editorial_batch_analytics_pause_and_album_url_hoist(store):
    app = create_app(store, lambda: {}, background_work=False)
    templates = app.state.ctx.templates

    # Check template visibility + offsetParent guards
    for template_name, ctx in [
        ('_partials/pool_card.html', {'pool': {'lane': 'a', 'building': True, 'url': '/p', 'job': {'id': 1}, 'parameters': {}}}),
        ('_partials/mode_cards.html', {'prepare_attempt': 1, 'prepare_interval': 2, 'protos': []}),
        ('_partials/album_choices.html', {'tuning': {}, 'tuning_defaults': {}, 'opportunity_id': '1', 'preparing': True, 'albums': []}),
        ('_partials/into_recently.html', {'preparing': True, 'cards': [], 'spreads': []}),
        ('_partials/spotify_history_job_notice.html', {'job': {'status': 'running', 'message': ''}}),
        ('_partials/spotify_library_notice.html', {'job': {'status': 'running'}}),
        ('_partials/onboarding_start.html', {'subsequent_mix': False, 'proto': None}),
        ('_partials/onboarding_album.html', {'album': None}),
        ('_partials/local_music_setup.html', {'local_library_setup': True, 'local_scan': {'folder': '/m'}, 'local_acoustid_needed': False, 'local_folders': {}, 'request': type('Req', (), {'headers': {}})()}),
    ]:
        rendered = templates.get_template(template_name).render(**ctx)
        assert "document.visibilityState === 'visible'" in rendered, template_name
        assert 'offsetParent !== null' in rendered, template_name

    # Settled local recording association stops polling; pending continues polling with guards.
    settled = templates.get_template('_partials/local_recording_association.html').render(
        review={'id': 'f1', 'reason': 'no_match', 'match': None, 'source_match': None,
                'review_candidates': [], 'catalog_candidates': [], 'catalog_pending': False,
                'evidence': {}, 'rejected': [], 'can_undo': False},
        review_revision='rev1', identification_labels={'no_match': 'No match'},
    )
    assert 'hx-trigger=' not in settled

    pending = templates.get_template('_partials/local_recording_association.html').render(
        review={'id': 'f1', 'reason': 'fingerprint_pending', 'match': None, 'source_match': None,
                'review_candidates': [], 'catalog_candidates': [], 'catalog_pending': False,
                'evidence': {}, 'rejected': [], 'can_undo': False, 'file': {}},
        review_revision='rev1', identification_labels={'fingerprint_pending': 'Pending'},
    )
    assert "document.visibilityState === 'visible'" in pending
    assert "document.getElementById('local-recording-association')?.offsetParent !== null" in pending
    assert "document.visibilityState === 'visible'" in Path('src/yt_playlist/web/templates/_partials/album_notes.html').read_text(encoding='utf-8')
    assert 'offsetParent' in Path('src/yt_playlist/web/templates/_partials/album_notes.html').read_text(encoding='utf-8')
    assert "document.visibilityState === 'visible'" in Path('src/yt_playlist/web/templates/_partials/content_maintenance.html').read_text(encoding='utf-8')
    assert 'offsetParent !== null' in Path('src/yt_playlist/web/templates/_partials/taste_viz_overview.html').read_text(encoding='utf-8')
    assert '[data-group-phase]' in Path('src/yt_playlist/web/templates/_partials/taste_panel.html').read_text(encoding='utf-8')

    # Batch editorial impressions + Analytics pause + Album URL parse hoist
    _run_node(r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

// 1. listening-editorial.js batches multiple stories into 1 POST
let edPosts = [];
const edTimers = new Map();
let edNextTimer = 0;
const edCtx = vm.createContext({
  IntersectionObserver: class { observe() {} disconnect() {} },
  CSS: { escape: value => String(value) },
  trackThumbnail: () => ({}),
  fetch: async (url, opts) => { edPosts.push(JSON.parse(opts.body)); return {ok: true}; },
  setTimeout: (fn) => { const id = ++edNextTimer; edTimers.set(id, () => { edTimers.delete(id); fn(); }); return id; },
  clearTimeout: (id) => { edTimers.delete(id); },
  document: {hidden: false, addEventListener() {}, removeEventListener() {}},
  window: {tcStories: {}, innerWidth: 1200, innerHeight: 800},
});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/listening-editorial.js', 'utf8'), edCtx);
const ed = edCtx.window.listeningEditorial({id: 'ed1', stories: []});
ed.view = 'home';
ed.$el = {
  querySelectorAll: () => [],
  querySelector: () => ({
    isConnected: true,
    getBoundingClientRect: () => ({left: 0, top: 0, right: 200, bottom: 200, width: 200, height: 200}),
  }),
};
ed.$watch = () => {};
ed.$nextTick = fn => fn();
ed.init();
ed.visible = new Set(['s1', 's2', 's3']);
ed.qualify();
assert.equal(edTimers.size, 3);
for (const fn of [...edTimers.values()]) fn();
assert.equal(edTimers.size, 1); // single 50ms flush timer queued
for (const fn of [...edTimers.values()]) fn();
assert.equal(edPosts.length, 1);
assert.deepEqual(edPosts[0], {edition: 'ed1', stories: ['s1', 's2', 's3']});

// 2. listening-analytics.js keeps worker alive across visibility hide/show
let workerTerminated = 0;
let fetches = 0;
const docVisListeners = [];
const anCtx = vm.createContext({
  URL,
  URLSearchParams,
  AbortController,
  Date,
  fetch: async () => { fetches++; return {ok: true, status: 200, text: async () => '[]'}; },
  Worker: class {
    postMessage() {}
    terminate() { workerTerminated++; }
  },
  setTimeout: () => 1,
  clearTimeout() {},
  location: {search: ''},
  document: {
    currentScript: {src: 'http://127.0.0.1/static/listening-analytics.js'},
    baseURI: 'http://127.0.0.1/',
    hidden: false,
    addEventListener(t, fn) { if (t === 'visibilitychange') docVisListeners.push(fn); },
    removeEventListener() {},
  },
  window: {tcSeries: {}, addEventListener() {}, removeEventListener() {}},
});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/listening-analytics.js', 'utf8'), anCtx);
const an = anCtx.window.listeningAnalytics('all');
an.view = 'analytics';
an.$watch = () => {};
(async () => {
  an.init();
  await new Promise(r => setImmediate(r));
  assert.equal(fetches, 1);
  assert.ok(an.worker);
  an.result = {series: []};
  anCtx.document.hidden = true;
  for (const fn of docVisListeners) fn();
  assert.equal(workerTerminated, 0);
  anCtx.document.hidden = false;
  for (const fn of docVisListeners) fn();
  assert.equal(fetches, 1); // did not re-fetch on quick tab switch
  assert.equal(workerTerminated, 0);
  an.destroy();
  assert.equal(workerTerminated, 1);
})();

// 3. album-player.js parses URL once per refresh across 5 buttons
let urlBuilds = 0;
const RealURL = URL;
const buttons = Array.from({length: 5}, (_, i) => ({
  dataset: {albumListening: JSON.stringify({browse: 'MPREb_' + i, title: 'Album ' + i})},
  title: '',
  setAttribute() {},
  querySelector: () => ({style: {}}),
  disabled: false,
}));
const apDocListeners = new Map();
const apCtx = vm.createContext({
  URL: function(...args) { urlBuilds++; return new RealURL(...args); },
  location: {origin: 'http://127.0.0.1', href: 'http://127.0.0.1/albums'},
  document: {
    querySelectorAll: () => buttons,
    addEventListener(t, fn) { (apDocListeners.get(t) || apDocListeners.set(t, []).get(t)).push(fn); },
  },
  window: {
    playbackController: {nativeStatus: () => ({connected: true, now_playing: {video_id: 'v1', paused: false, source: {kind: 'album', url: '/album?browse=MPREb_2'}}})},
    addEventListener() {},
  },
});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/album-player.js', 'utf8'), apCtx);
urlBuilds = 0;
for (const fn of apDocListeners.get('htmx:load')) fn();
assert.equal(urlBuilds, 1);
assert.equal(buttons[2].title, 'Pause Album 2');
assert.equal(buttons[0].title, 'Play Album 0');
""")


def test_2643_2646_reopen_regressions():
    collection_src = Path('src/yt_playlist/web/static/audio-vibe-collection.js').read_text(encoding='utf-8')
    assert collection_src.index('timer = null') < collection_src.index('function syncPolling()')
    assert 'onChange: () => syncPolling()' in collection_src

    # 1. #2643: AudioVibeCards notifies host on edit, update, and failed flush so same-tab retry wakes polling
    _run_node(r"""
import assert from 'node:assert/strict';

const store = new Map();
const rootListeners = new Map();
Object.defineProperty(globalThis, 'navigator', {value: {locks: {request: async (_name, fn) => fn()}}, configurable: true});
globalThis.window = {addEventListener() {}, getSelection: () => null};
const dummyEl = () => {
  const el = {
    hidden: true, textContent: '', disabled: false, open: false, dataset: {}, children: [],
    get childElementCount() { return this.children.length; },
    querySelector: () => dummyEl(), querySelectorAll: () => [], replaceChildren() {},
    setAttribute() {}, getAttribute: () => 'false',
    append(...items) { el.children.push(...items); },
    matches: () => false, close() {}, showModal() {}, remove() {},
  };
  return el;
};
const finder = () => {
  const cache = new Map();
  return name => cache.get(name) || cache.set(name, dummyEl()).get(name);
};
globalThis.document = {hidden: false, activeElement: null, createElement: () => dummyEl()};
Object.defineProperty(globalThis, 'crypto', {value: {randomUUID: () => 'mut-1'}, configurable: true});
const fakeFind = finder();
const fakeRoot = {
  hidden: true, dataset: {choices: '{}'},
  addEventListener: (t, fn) => rootListeners.set(t, fn),
  querySelector: s => fakeFind(s), matches: () => false, contains: () => false,
};

const {AudioVibeCards} = await import('./src/yt_playlist/web/static/audio-vibe-cards.js');
let changeCalls = 0;
let flushPosts = 0;
const cards = new AudioVibeCards({
  root: fakeRoot,
  request: async (url) => {
    if (url === '/audio-vibes/feedback') {
      flushPosts++;
      const err = new Error('transient'); err.status = 503; throw err;
    }
    return {};
  },
  read: (k, fb = null) => store.has(k) ? JSON.parse(store.get(k)) : fb,
  write: (k, v) => { store.set(k, JSON.stringify(v)); return true; },
  compatible: () => true,
  taxonomy: 'v1',
  renderInspector() {},
  renderSpecialists() {},
  onChange: () => { changeCalls++; },
});
await new Promise(r => setTimeout(r, 0));
changeCalls = 0;
store.set('tuneconsole.audio-vibes.cards.1', JSON.stringify([{
  id: 'run-1', dismissed: false, draft: [], playback: {video_id: 'v1', title: 'T', artist: 'A'}, dirty: false,
}]));
const cardEl = dummyEl();
cardEl.dataset.runId = 'run-1';
cards.cards.set('run-1', {node: cardEl, state: {samples: [{id: 1}], prediction: null}, find: finder()});
cards.restored.add('run-1');
const choiceBtn = {
  dataset: {vibeChoice: 'relax'}, disabled: false, getAttribute: () => 'false',
  closest: s => s === '[data-vibe-choice]' ? choiceBtn : s === '[data-vibe-card]' ? cardEl : null,
};
await rootListeners.get('click')({target: choiceBtn});
await cards.writes.get('run-1');
await new Promise(r => setTimeout(r, 20));
assert.ok(flushPosts >= 1);
assert.ok(changeCalls >= 2);
const records = JSON.parse(store.get('tuneconsole.audio-vibes.cards.1'));
assert.equal(records[0].dirty, true);
assert.equal(cards.hasPendingWork(), true);
""", module=True)

    # 2. #2643 track-tables single row swap + #2646 album playlist_ytm_id, home-discovery hide, listening-analytics hide
    _run_node(r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

// 2a. track-tables.js highlights when htmx:afterSwap target is a single tr[data-vid]
const ttDoc = new EventTarget();
const ttWin = new EventTarget();
ttWin.playbackStatus = {snapshot: {connected: true, now_playing: {video_id: 'v2', paused: false}}};
const classes = new Set();
const singleRow = {
  dataset: {vid: 'v2'},
  classList: {add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c)},
  getAttribute: k => k === 'data-vid' ? 'v2' : null,
  matches: s => s === 'tr[data-vid]',
  closest: () => null,
};
ttDoc.hidden = false;
ttDoc.body = new EventTarget();
ttDoc.querySelectorAll = s => s === 'tr[data-vid]' ? [singleRow] : [];
ttDoc.querySelector = () => null;
const ttCtx = vm.createContext({
  window: ttWin, document: ttDoc, location: {pathname: '/playlist/9'},
  CustomEvent, AbortController, fetch: async () => ({ok: false}),
  setInterval: () => 1, clearInterval() {}, CSS: {escape: s => s},
});
ttWin.CSS = ttCtx.CSS;
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/track-tables.js', 'utf8'), ttCtx);
classes.clear();
ttDoc.dispatchEvent(Object.assign(new Event('htmx:afterSwap'), {detail: {target: singleRow}}));
assert.equal(classes.has('now-playing'), true);

// 2b. album-player.js matches album controls without playlist id even when playlist_ytm_id is set
const apDocListeners = new Map();
const btn = {
  dataset: {albumListening: JSON.stringify({browse: 'MPREb_alb', title: 'Alb'})},
  title: '', setAttribute() {}, querySelector: () => ({style: {}}), disabled: false,
};
const apCtx = vm.createContext({
  URL,
  location: {origin: 'http://127.0.0.1', href: 'http://127.0.0.1/albums'},
  document: {
    querySelectorAll: () => [btn],
    addEventListener(t, fn) { (apDocListeners.get(t) || apDocListeners.set(t, []).get(t)).push(fn); },
  },
  window: {
    playbackController: {nativeStatus: () => ({connected: true, now_playing: {
      video_id: 'v1', paused: false, playlist_ytm_id: 'OLAK5uy_abc', source: {kind: 'album', url: '/album?browse=MPREb_alb'}}})},
    addEventListener() {},
  },
});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/album-player.js', 'utf8'), apCtx);
for (const fn of apDocListeners.get('alpine:initialized')) fn();
assert.equal(btn.title, 'Pause Alb');

// 2c. home-discovery.js resets flush pending flags when hidden clears flush timers
const hdDoc = new EventTarget();
const hdWin = new EventTarget();
hdDoc.hidden = false;
const homeEl = {
  id: 'home', contains: () => true, parentElement: null,
  querySelectorAll: () => [tileEl],
};
const tileEl = {
  dataset: {discoveryKind: 'album', discoveryId: 'MPREb_1'},
  isConnected: true,
  closest: s => s === '[data-discovery-offer]' ? {dataset: {discoveryOffer: 'off1'}} : null,
  checkVisibility: () => true,
};
hdDoc.getElementById = id => id === 'home' ? homeEl : null;
let ioCallback = null;
const IO = class {
  constructor(cb) { ioCallback = cb; }
  observe() {} unobserve() {} disconnect() {}
};
hdWin.IntersectionObserver = IO;
const hdPosts = [];
const hdTimeouts = new Map();
let hdTid = 0;
const hdCtx = vm.createContext({
  document: hdDoc, window: hdWin, crypto: {randomUUID: () => 'view-1'},
  Event, AbortController, AbortSignal: {any: () => undefined, timeout: () => undefined},
  IntersectionObserver: IO,
  MutationObserver: class { observe() {} disconnect() {} },
  fetch: async (url, opts) => { hdPosts.push(url); return {ok: true}; },
  setTimeout: (fn, ms) => { const id = ++hdTid; hdTimeouts.set(id, {fn, ms}); return id; },
  clearTimeout: id => hdTimeouts.delete(id),
  queueMicrotask,
});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/home-discovery.js', 'utf8'), hdCtx);
hdDoc.dispatchEvent(new Event('alpine:initialized'));
ioCallback([{target: tileEl, isIntersecting: true, intersectionRatio: 1}]);
const dwell = [...hdTimeouts.values()].find(t => t.ms >= 750);
assert.ok(dwell);
dwell.fn();
assert.equal(hdCtx.discoveryExposure.discoveryFlushPending, true);
assert.ok(hdCtx.discoveryExposure.discoveryFlushTimer !== null);
hdDoc.hidden = true;
hdDoc.dispatchEvent(new Event('visibilitychange'));
assert.equal(hdCtx.discoveryExposure.discoveryFlushPending, false);
assert.equal(hdCtx.discoveryExposure.discoveryFlushTimer, null);
hdDoc.hidden = false;
hdDoc.dispatchEvent(new Event('visibilitychange'));
ioCallback([{target: tileEl, isIntersecting: true, intersectionRatio: 1}]);
const dwell2 = [...hdTimeouts.values()].find(t => t.ms >= 750);
assert.ok(dwell2);
dwell2.fn();
assert.equal(hdCtx.discoveryExposure.discoveryFlushPending, true);

// 2d. listening-analytics.js accepts worker completion while hidden and draws on return
const anVisListeners = [];
let drawCalls = 0;
let lastWorker = null;
let fetchCount = 0;
const anCtx = vm.createContext({
  URL, URLSearchParams, AbortController, Date,
  fetch: async () => { fetchCount++; return {ok: true, status: 200, text: async () => '[]'}; },
  Worker: class {
    constructor() { lastWorker = this; }
    postMessage(msg) { this.lastId = msg.id; }
    terminate() {}
  },
  setTimeout: () => 1, clearTimeout() {},
  location: {search: ''},
  document: {
    currentScript: {src: 'http://127.0.0.1/static/listening-analytics.js'},
    baseURI: 'http://127.0.0.1/',
    hidden: false,
    addEventListener(t, fn) { if (t === 'visibilitychange') anVisListeners.push(fn); },
    removeEventListener() {},
  },
  window: {tcSeries: {}, addEventListener() {}, removeEventListener() {}},
});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/listening-analytics.js', 'utf8'), anCtx);
const an = anCtx.window.listeningAnalytics('all');
an.view = 'analytics';
an.$watch = () => {};
an.draw = () => { drawCalls++; };
(async () => {
  an.init();
  await new Promise(r => setImmediate(r));
  assert.equal(fetchCount, 1);
  assert.equal(an.busy, true);
  // Hide while worker message is in flight, then deliver result while hidden.
  anCtx.document.hidden = true;
  for (const fn of anVisListeners) fn();
  lastWorker.onmessage({data: {id: lastWorker.lastId, result: {series: [1]}}});
  assert.equal(an.busy, false);
  assert.equal(an.status, 'ready');
  assert.equal(an.needsDraw, true);
  assert.equal(drawCalls, 0);
  // Return to tab -> draws stored result without refetching.
  anCtx.document.hidden = false;
  for (const fn of anVisListeners) fn();
  assert.equal(drawCalls, 1);
  assert.equal(an.needsDraw, false);
  assert.equal(fetchCount, 1);
  // Worker error while hidden clears busy/worker and recovers by reloading on return.
  anCtx.document.hidden = true;
  for (const fn of anVisListeners) fn();
  lastWorker.onerror(new Error('boom'));
  assert.equal(an.busy, false);
  assert.equal(an.worker, null);
  anCtx.document.hidden = false;
  for (const fn of anVisListeners) fn();
  await new Promise(r => setImmediate(r));
  assert.equal(fetchCount, 2);
})();
""")
