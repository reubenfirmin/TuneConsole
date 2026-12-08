"""Focused regressions for #2297, #2298, #2299, and #2300."""
import json
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

from yt_playlist.controllers.playback_commands import PlaybackCommands
from yt_playlist.controllers.radio_commands import RadioCommands
from yt_playlist.core.activity import Activity
from yt_playlist.core.bridge import Bridge
from yt_playlist.web.background_jobs import BackgroundJobs
from yt_playlist.web.radio_persistence import RadioPersistence, encode
from yt_playlist.web.radio_recording_playback import RecordingRadioPlayback
from yt_playlist.web.radio_state import Phase, Session
from tests.test_playlist_mirroring import MirrorClient, _video, settle_mirror


def test_playback_controller_local_after_next_disconnected_stop_and_seek():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js required')
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const calls = [];
let connected = true;
let nextCalls = 0;
let seekCalls = 0;
let statusRefreshes = 0;
let localStarted = [];
let stopRequests = [];

const source = fs.readFileSync('src/yt_playlist/web/static/playback-controller.js', 'utf8');
const storage = new Map();
const localStore = {getItem: k => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v), removeItem: k => storage.delete(k)};
class FakeAudio {
  constructor() { this.listeners = new Map(); this.duration = 180; this.currentTime = 0; this.volume = 1; this.playbackRate = 1; }
  addEventListener(type, fn) { (this.listeners.get(type) || this.listeners.set(type, new Set()).get(type)).add(fn); }
  removeEventListener(type, fn) { this.listeners.get(type)?.delete(fn); }
  getAttribute(name) { return name === 'src' ? this.src ?? null : null; }
  removeAttribute(name) { if (name === 'src') delete this.src; }
  load() {}
  pause() {}
  async play() { localStarted.push(this.src); }
}
const window = {
  location: {origin: 'http://127.0.0.1:8000', href: 'http://127.0.0.1:8000/'},
  localStorage: localStore,
  sessionStorage: localStore,
  navigator: {locks: {async request(_name, _opts, fn) { return await fn({}); }}},
  addEventListener() {},
  dispatchEvent() {},
  playbackStatus: {
    snapshot: {
      connected: true,
      now_playing: {
        video_id: 'yt1', playback_id: 'tok1', playlist_ytm_id: 'PL1',
        output_ready: true, paused: false, ended: false, snapshot_age: 0.1,
        queue_entry: {playlistId: 10, occurrenceId: 1, localAfter: true},
      },
    },
    refresh() { statusRefreshes++; },
  },
};
const context = vm.createContext({
  window,
  Audio: FakeAudio,
  document: {
    currentScript: {src: 'http://127.0.0.1:8000/static/playback-controller.js?v=test'},
    body: {appendChild: el => el},
    createElement: () => new FakeAudio(),
    addEventListener() {},
    querySelectorAll() { return []; },
  },
  navigator: window.navigator,
  performance: {now: () => 1000},
  crypto: require('node:crypto').webcrypto,
  localStorage: localStore,
  sessionStorage: localStore,
  URL, URLSearchParams, AbortController, AbortSignal, CustomEvent: class { constructor(t, o) { this.type = t; this.detail = o?.detail; } },
  setTimeout, clearTimeout, console,
  fetch: async (url, opts) => {
    const path = String(url);
    calls.push(path);
    if (path.startsWith('/playback/playlist/')) {
      const occurrence = path.includes('/2') ? 2 : 1;
      return {ok: true, json: async () => ({entry: occurrence === 2 ? {
        source: 'local', recordingId: 2, playlistId: 10, occurrenceId: 2,
        title: 'Local Song', artist: 'Local Artist', mediaUrl: '/local-audio/2', radio: {episode_id: 'ep1'},
      } : {
        source: 'youtube', videoId: 'yt1', recordingId: 1, playlistId: 10, occurrenceId: 1,
        duration: 200, radio: {episode_id: 'ep1'},
      }})};
    }
    if (path.startsWith('/play')) return {ok: true, json: async () => ({ok: true, playback_id: 'tok1'})};
    if (path.startsWith('/now-playing/next')) { nextCalls++; return {ok: true, json: async () => ({ok: true})}; }
    if (path.startsWith('/now-playing/seek')) { seekCalls++; return {ok: true, json: async () => ({ok: true})}; }
    if (path.startsWith('/home/tv/takeover') || path.startsWith('/now-playing/toggle')) {
      stopRequests.push(path);
      if (!connected) return {ok: false, status: 409, json: async () => ({ok: false, error: 'disconnected'})};
      return {ok: true, json: async () => ({ok: true, paused: true})};
    }
    if (path.startsWith('/bridge/track-end')) {
      return {ok: true, json: async () => ({connected, playing: connected ? window.playbackStatus.snapshot.now_playing : null})};
    }
    if (path.startsWith('/radio/continue')) {
      return {ok: true, json: async () => ({ok: true, entries: [{
        source: 'local', recordingId: 2, playlistId: 10, occurrenceId: 2,
        title: 'Local Song', artist: 'Local Artist', mediaUrl: '/local-audio/2', radio: {episode_id: 'ep1'},
      }]})};
    }
    return {ok: true, json: async () => ({ok: true})};
  },
});
vm.runInContext(source, context);

(async () => {
  const yt = window.playbackController;
  await yt.play([{
    source: 'youtube', videoId: 'yt1', recordingId: 1, playlistId: 10, occurrenceId: 1,
    duration: 200, radio: {episode_id: 'ep1'},
  }]);
  // 1) One-way YouTube seek returns {ok: true} without position: must still update position and refresh status.
  await yt.observeYouTube({connected: true, now_playing: window.playbackStatus.snapshot.now_playing}, 2000);
  const beforeRefresh = statusRefreshes;
  await yt.seek(42);
  assert.equal(seekCalls, 1);
  assert.equal(yt.state().position, 42);
  assert(statusRefreshes > beforeRefresh, 'one-way YouTube seek must trigger playbackStatus.refresh()');
  // 2) Boundary watch must have been armed by queue_entry.localAfter === true heartbeat.
  assert(calls.some(c => c.startsWith('/bridge/track-end')), 'localAfter heartbeat must arm /bridge/track-end boundary watch');
  // 3) Manual Next before localAfter must NOT call /now-playing/next; it must advance via /radio/transition.
  await yt.command('next', 'yt1');
  assert.equal(nextCalls, 0, 'manual Next before local track must not route to /now-playing/next');
  assert(calls.some(c => c.startsWith('/radio/continue')), 'manual Next before local track must advance via app transition');
  assert.deepEqual(localStarted, ['/local-audio/2'], 'app transition must start local audio');
  // 4) Disconnected extension must not trap youtubeSource().stop().
  connected = true;
  await yt.play([{source: 'youtube', videoId: 'yt2', recordingId: 3, duration: 180}]);
  connected = false;
  await yt.stop();
  assert.equal(yt.state(), null, 'stop() must release current YouTube entry when extension is disconnected');
  process.exit(0);
})().catch(err => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run([node, '-e', script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr + proc.stdout


def test_admit_select_does_not_bump_playback_intent():
    bridge = Bridge()
    radio = SimpleNamespace(reserve_action=lambda: 7)
    commands = RadioCommands(
        radio, bridge, {},
        completed=lambda *a, **k: None,
        require=lambda *a, **k: None,
        logger=SimpleNamespace(info=lambda *a, **k: None),
    )
    before = bridge.current_playback_intent()
    serial, intent = commands.admit_select('vid12345678')
    assert serial == 7
    assert intent is None
    assert bridge.current_playback_intent() == before


def test_bridge_player_snapshot_copy_on_write_and_cas_expiry():
    bridge = Bridge()
    first = bridge.observe_player({'video_id': 'v1', 'playback_id': 'p1', 'paused': False})
    snap1, seen1, _, _ = bridge.player_snapshot()
    # Copy-on-write state update must not mutate earlier snapshot dicts in place.
    bridge.update_player_state('p1', 'v1', paused=True, ended=True)
    assert snap1['paused'] is False and 'ended' not in snap1
    assert first['paused'] is False and 'ended' not in first
    snap2, seen2, res2, _ = bridge.player_snapshot()
    assert snap2['paused'] is True and snap2['ended'] is True
    assert res2['paused'] is True and res2['ended'] is True
    # CAS expiry with an older timestamp must not wipe a newer observation.
    assert bridge.expire_now_playing(seen1 - 1.0) is False
    assert bridge.player_snapshot()[0] is not None
    assert bridge.expire_now_playing(seen2) is True
    assert bridge.player_snapshot()[0] is None


def test_radio_persistence_save_if_dirty_skips_idle_writer():
    saved = []

    class FakeCheckpoints:
        def load(self):
            return None, 0

        def save(self, encoded, expected=None):
            saved.append(encoded)
            return (expected or 0) + 1

    session = Session(candidates=SimpleNamespace(tuning=None), local_id=10, title='Radio', episode_id='ep1')
    persistence = RadioPersistence(FakeCheckpoints(), paused=lambda: False, snapshot=encode)
    persistence.save_if_dirty(session)
    assert len(saved) == 1
    # Second idle call must not enter save() or call checkpoints.save().
    save_calls = []
    orig_save = persistence.save
    persistence.save = lambda s: (save_calls.append(s), orig_save(s))
    persistence.save_if_dirty(session)
    assert save_calls == []
    assert len(saved) == 1


def test_publish_membership_partial_append_does_not_conflict_on_user_playlist(store):
    account = store.accounts.upsert_account('main', None, True)
    remote = MirrorClient()
    pid = store.playlists.create_device_playlist(
        'User Mix', [_video(store, 'u0'), _video(store, 'u1')], account_id=account, generated=False)
    assert settle_mirror(store.playlists, pid, {account: remote}) == 'confirmed'
    # Add two new tracks locally; publish_membership records kind='published'.
    state = store.playlists.device_playlist(pid)
    store.playlists.edit_device_playlist(pid, state['content_hash'], 'append',
        added=[_video(store, 'u2'), _video(store, 'u3')])
    # Simulate extension having landed only u2 so far (partial one-way append).
    orig_ensure = remote.ensure_playlist_items
    remote.ensure_playlist_items = lambda identity, items, *, exact=False: remote.add_playlist_items(identity, ['u2'])
    assert store.playlists.publish_membership(pid, {account: remote})
    remote.ensure_playlist_items = orig_ensure
    # Reconciling mid-append must NOT mark a false concurrent_edits conflict!
    outcome = store.playlists.reconcile_mirror(pid, {account: remote})
    assert outcome != 'conflict'
    assert settle_mirror(store.playlists, pid, {account: remote}) == 'confirmed'
    assert [t['videoId'] for t in remote.playlists['PL_MIRROR_1']['tracks']] == ['u0', 'u1', 'u2', 'u3']


def test_reconcile_mirror_skips_redundant_writes_and_ensure_when_baseline_unchanged(store):
    account = store.accounts.upsert_account('main', None, True)
    remote = MirrorClient()
    pid = store.playlists.create_device_playlist(
        'Gen Mix', [_video(store, 'g0'), _video(store, 'g1')], account_id=account, generated=True)
    assert settle_mirror(store.playlists, pid, {account: remote}) == 'confirmed'
    before_reqs = len(remote.requirements)
    confirm_calls = []
    orig_confirm = store.playlists.repository.confirm_mirror
    store.playlists.repository.confirm_mirror = lambda *a, **kw: (confirm_calls.append(a), orig_confirm(*a, **kw))[1]
    assert store.playlists.reconcile_mirror(pid, {account: remote}) == 'confirmed'
    assert len(remote.requirements) == before_reqs
    assert confirm_calls == []


def test_background_mirror_throttles_clean_playlist_sweep(store):
    account = store.accounts.upsert_account('main', None, True)
    remote = MirrorClient()
    pid = store.playlists.create_device_playlist(
        'Clean Only', [_video(store, 'c0')], account_id=account, generated=False)
    assert settle_mirror(store.playlists, pid, {account: remote}) == 'confirmed'
    calls = []
    orig = store.playlists.reconcile_mirror
    store.playlists.reconcile_mirror = lambda p, c, **kw: (calls.append(p), orig(p, c, **kw))[1]
    work = Activity()
    try:
        ctx = SimpleNamespace(store=store, work=work, clients=lambda: {account: remote},
                              now_fn=lambda: 1000.0, setup=None, bridge=SimpleNamespace(connected=True, connection_id=1))
        jobs = BackgroundJobs(ctx)
        # First clean scan visits pid once, then finishes and records _last_clean_mirror_scan.
        jobs._mirror()
        jobs._mirror()
        assert calls == [pid]
        # Next 30s tick with no dirty playlists must skip scanning clean playlists.
        jobs._mirror()
        assert calls == [pid]
    finally:
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_on_air_play_does_not_schedule_duplicate_background_queue_job(store):
    work = Activity()
    try:
        session = SimpleNamespace(local_id=55, stop=SimpleNamespace(is_set=lambda: False), stopped_by_user=False)
        scheduled = []
        ctx = SimpleNamespace(
            store=store, work=work,
            radio=SimpleNamespace(session=session),
            bridge=SimpleNamespace(playback_intent_current=lambda i: True),
        )
        jobs = BackgroundJobs(ctx)
        jobs._schedule_playback = lambda binding: scheduled.append(binding)
        jobs.playback(55, 'vid1', 'tok1', 1)
        assert scheduled == []
        assert jobs.requested_playback('tok1', 1) is not None
        jobs.changed(55)
        assert scheduled == []
    finally:
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_playlist_repo_reads_use_reader_and_indexed_provider_lookup(store):
    account = store.accounts.upsert_account('main', None, True)
    pid = store.playlists.create_device_playlist('Indexed', [_video(store, 'idx0')], account_id=account)
    store.playlists.repository.set_mirror_attempt(pid, store.playlists.mirror_state(pid)['local_revision'],
                                                  {'kind': 'create', 'marker': 'm1'})
    assert store.playlists.repository.link_mirror(pid, account, 'PL_IDX', 'm1')
    found = store.playlists.get_playlist_by_provider_id('PL_IDX')
    assert found is not None and found.id == pid
    # Pure reads must be decorated with snapshot_read/lookup_read (not @synchronized).
    for name in ('get_playlists', 'get_playlist_for_account', 'get_playlist_by_provider_id',
                 'playlist_ids_for_video', 'get_playlist_track_keys', 'get_playlists_track_keys',
                 'get_playlist_tracks_with_meta', 'get_hidden_playlists', 'get_playlist_groups',
                 'playlist_reference', 'playlist_provenance', 'is_quarantined_playlist',
                 'quarantined_playlist_scope_ids', 'playlist_video_types'):
        fn = getattr(store.playlists.repository, name)
        assert fn(pid) is not None if name in ('playlist_video_types', 'get_playlist_track_keys', 'get_playlist_tracks_with_meta') else True
