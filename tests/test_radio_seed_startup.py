"""Seed playback must precede recommendation preparation and tail publication."""
from fastapi.testclient import TestClient
from pathlib import Path
import pytest
import shutil
import subprocess
from types import SimpleNamespace

from tests.test_playlist_mirroring import MirrorClient
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('source', ['youtube', 'local'])
def test_seed_source_endpoint_cannot_prepare_a_session_or_mirror(store, monkeypatch, tmp_path, source):
    from tests.home_fixture_support import returning_listener
    from tests.test_local_source_storage import snapshot
    from yt_playlist.web import radio_recording_playback

    returning_listener(store, 'radio')
    store.tracks.upsert_track('known-seed', 'Known seed', 'Artist', duration_s=180, available=True)
    if source == 'local':
        store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        seed = next(row for row in store.radio_catalog.starter_library_tracks(600)
                    if bool(row['video_id']) == (source == 'youtube'))
        before = store.playlists.repository.list_device_playlists()

        def forbidden(*args, **kwargs):
            pytest.fail('Session, version graph, mirror or recommendation work blocked first playback')

        monkeypatch.setattr(radio_recording_playback, 'save_generated', forbidden)
        monkeypatch.setattr(radio_recording_playback, 'RadioCandidates', forbidden)
        monkeypatch.setattr(store.tracks, 'version_policy', forbidden)
        monkeypatch.setattr(store.playlists, 'reconcile_mirror', forbidden)
        result = client.post('/radio/seed', json={'recording_key': seed['key']}).json()
        assert result['ok']
        assert result['entry']['recordingId'] == seed['recording_id']
        assert result['entry']['source'] == source
        if source == 'youtube':
            assert result['entry']['videoId'] == 'known-seed'
        else:
            assert result['entry']['mediaUrl'] == '/local-audio/' + seed['local_id']
        assert 'playlistId' not in result['entry'] and 'occurrenceId' not in result['entry']
        assert app.state.ctx.radio.session is None
        assert store.playlists.repository.list_device_playlists() == before


@pytest.mark.parametrize('seed_started', [False, True])
def test_the_seeds_new_listen_cannot_invalidate_its_session_setup(store, seed_started):
    from tests.home_fixture_support import returning_listener

    returning_listener(store, 'radio')
    account = store.accounts.upsert_account('listener', None, True)
    store.tracks.upsert_track('known-seed', 'Known seed', 'Artist', duration_s=180, available=True)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        now = radio.ctx.now_fn()
        seed = store.radio_catalog.starter_library_tracks(600)[0]
        store.history.record_play_event(account, seed['key'], seed['video_id'], now - 86400,
                                        source_timezone='UTC', context_choice=True)
        request = {'recording_key': seed['key'], 'menu_id': 'clicked-offer'}
        assert client.post('/radio/seed', json=request).json()['ok']
        # Actual output is deliberately first. Its listen may be saved before
        # session setup finishes, taking this offer past the suggestion limit.
        store.history.record_play_event(account, seed['key'], seed['video_id'], now - 1,
                                        source_timezone='UTC', context_choice=True)
        if seed_started:
            request['seed_playback_id'] = 'a' * 32
        result = client.post('/radio/start', json=request).json()
        assert result['ok'] is seed_started
        assert (radio.session is not None) is seed_started


@pytest.mark.parametrize('source', ['youtube', 'local'])
@pytest.mark.parametrize('interruption', ['none', 'source_lookup', 'session_save', 'failed_output'])
def test_shared_player_requires_real_seed_output_before_session_work_and_never_replays_it(source, interruption):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required to exercise the shared player')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const source = process.argv[1], interruption = process.argv[2];
const window = new EventTarget(), document = new EventTarget();
window.navigator = {locks: {request: (_, options, callback) => Promise.resolve(callback({}))}};
window.localStorage = {length: 0, getItem: () => null};
class CustomEvent extends Event { constructor(type, options) {super(type); this.detail = options?.detail;} }
const seed = {source, recordingId: 7, recordingKey: 'recording:7', title: 'Known seed',
  ...(source === 'youtube' ? {videoId: 'known-video'} : {mediaUrl: '/local-audio/known-file'})};
const saved = {...seed, playlistId: 42, occurrenceId: 17, radio: {episode_id: 'episode'}};
let confirmOutput, finishSession, finishLookup, starts = 0, stops = 0, work = 0, reports = 0,
  sessionStops = 0, playing = false;
const reply = value => ({ok: true, json: async () => value});
const fetch = async (path, options) => {
  if (path === '/radio/seed') return interruption === 'source_lookup'
    ? new Promise(resolve => {finishLookup = () => resolve(reply({ok: true, entry: seed}));})
    : reply({ok: true, entry: seed});
  if (path === '/radio/status') return reply({active: false});
  if (path === '/radio/start') {
    assert(playing, 'session/version/provider preparation started before actual audio');
    assert.equal(JSON.parse(options.body).recording_key, seed.recordingKey);
    assert.equal(typeof JSON.parse(options.body).seed_playback_id, 'string');
    work++;
    return new Promise(resolve => {finishSession = () => resolve(reply({ok: true, episode_id: 'episode',
      local_id: 42, entries: [saved]}));});
  }
  if (path === '/radio/playing') {reports++; return reply({ok: true});}
  if (path === '/radio/stop') {sessionStops++; return reply({ok: true});}
  if (path === '/commands/local-playback') return reply({ok: true});
  throw Error('Unexpected pre-playback work: ' + path);
};
const context = vm.createContext({window, document, fetch, URLSearchParams, AbortController, AbortSignal,
  crypto: require('node:crypto').webcrypto, CustomEvent, performance, console, setTimeout, clearTimeout});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/playback-controller.js', 'utf8'), context);
const adapter = {
  async start() {
    starts++;
    if (interruption === 'failed_output') throw Error('Output never started');
    await new Promise(resolve => {confirmOutput = () => {playing = true; resolve();};});
    return {playbackId: source === 'youtube' ? 'a'.repeat(32) : undefined};
  },
  async stop() {stops++; playing = false;},
  async pauseIfPlaying() {},
};
const controller = new window.playbackController.constructor({local: adapter, youtube: adapter});
const flush = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  const launch = controller.startRadio({recording_key: seed.recordingKey, launch_id: 'launch'});
  await flush();
  const chooseNewer = async () => {
    const newer = controller.play([{...seed, recordingId: 8, title: 'Newer choice'}]);
    await flush(); confirmOutput(); await newer;
  };
  if (interruption === 'source_lookup') {
    await chooseNewer();
    finishLookup(); assert.equal((await launch).ok, false);
    assert.equal(starts, 1, 'the late source lookup must not steal the newer choice');
    assert.equal(work, 0);
    assert.equal(controller.state().entry.recordingId, 8);
    return;
  }
  assert.equal(starts, 1);
  assert.equal(work, 0, 'navigation/start dispatch alone is not a playing acknowledgement');
  assert.equal(reports, 0);
  if (interruption === 'failed_output') {
    assert.equal((await launch).ok, false);
    assert.equal(work, 0, 'a failed dispatch must never start session preparation');
    return;
  }
  confirmOutput(); await flush();
  assert(playing && work === 1);
  assert.equal(controller.state().entry.occurrenceId, undefined);
  assert.equal(controller.state().paused, false, 'slow session setup cannot hold audio');
  if (interruption === 'session_save') {
    await chooseNewer(); finishSession();
    assert.equal((await launch).ok, false);
    assert.equal(sessionStops, 1, 'the superseded session must be stopped without touching newer audio');
    assert.equal(controller.state().entry.recordingId, 8);
    assert.equal(reports, 0, 'a late setup response must not attach to the newer recording');
    return;
  }
  finishSession();
  assert.equal((await launch).ok, true);
  assert.equal(starts, 1, 'attaching the saved occurrence must not replay the seed');
  assert.equal(stops, 0);
  assert.equal(controller.state().entry.occurrenceId, 17);
  assert.equal(controller.state().entry.radio.episode_id, 'episode');
  assert.equal(reports, 1);
  // A lost setup response is retried against the same sounding request.
  const retry = controller.startRadio({recording_key: seed.recordingKey, launch_id: 'launch'});
  await flush(); finishSession(); await retry;
  assert.equal(starts, 1);
  assert.equal(stops, 0);
  assert.equal(reports, 1, 'the same output cannot acquire a second listening/report identity');
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    result = subprocess.run([node, '-e', script, source, interruption], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_seed_does_not_load_or_rank_recommendations_before_playback(store, monkeypatch):
    from yt_playlist.web import radio_recording_playback

    for index in range(8):
        store.tracks.upsert_track(f'start-{index}', f'Song {index}', f'Artist {index}',
                                  duration_s=180, available=True)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        seed = store.radio_catalog.starter_library_tracks(600)[0]
        load = radio_recording_playback.RadioCandidates
        positions = []

        def observed_load(*args, **kwargs):
            positions.append(radio.session.position if radio.session else -1)
            return load(*args, **kwargs)

        monkeypatch.setattr(radio_recording_playback, 'RadioCandidates', observed_load)
        started = radio.start(recording_key=seed['key'])
        assert started['ok'] and radio.work.wait(10)
        assert positions == [], 'recommendation inputs loaded before the seed played'
        assert len(store.playlists.device_playlist(started['local_id'])['entries']) == 1
        assert radio.session.heard == []
        first, = started['entries']
        assert radio.recording_transition(started['episode_id'], first['occurrenceId'])['ok']
        assert radio.work.wait(10)
        assert positions == [0]
        assert len(store.playlists.device_playlist(started['local_id'])['entries']) == 3
        assert all(branch['tracks'] for branch in radio.status()['directions'])


def test_new_seed_mirror_creates_its_song_and_reads_back_once(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('seed-video', 'Seed', 'Artist', duration_s=180, available=True)
    provider = MirrorClient()
    app = create_app(store, lambda: {account: provider}, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        seed = store.radio_catalog.starter_library_tracks(600)[0]
        started = radio.start(recording_key=seed['key'])
        reads = []
        read = provider.get_playlist

        def observe_read(*args, **kwargs):
            reads.append(1)
            return read(*args, **kwargs)

        monkeypatch.setattr(provider, 'get_playlist', observe_read)
        assert store.playlists.reconcile_mirror(started['local_id'], {account: provider}) == 'confirmed'
        assert provider.creations == 1 and provider.writes == 0
        assert len(reads) == 1
        assert [row['videoId'] for row in provider.playlists['PL_MIRROR_1']['tracks']] == ['seed-video']


@pytest.mark.parametrize('failure', ['lost-create', 'missing-readback', 'empty-readback'])
def test_seed_mirror_recovery_keeps_one_playlist_and_one_song(store, monkeypatch, failure):
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('seed-video', 'Seed', 'Artist', duration_s=180, available=True)
    provider = MirrorClient()
    app = create_app(store, lambda: {account: provider}, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        seed = store.radio_catalog.starter_library_tracks(600)[0]
        started = radio.start(recording_key=seed['key'])
        playlist = started['local_id']
        if failure == 'lost-create':
            provider.fail_after_create = True
            with pytest.raises(OSError, match='acknowledgement lost'):
                store.playlists.reconcile_mirror(playlist, {account: provider})
        else:
            read = provider.get_playlist

            def missing_once(*args, **kwargs):
                monkeypatch.setattr(provider, 'get_playlist', read)
                if failure == 'empty-readback':
                    return {**read(*args, **kwargs), 'tracks': [], 'trackCount': 0}
                error = OSError('new playlist not indexed yet')
                error.response = SimpleNamespace(status_code=404)
                raise error

            monkeypatch.setattr(provider, 'get_playlist', missing_once)
            assert store.playlists.reconcile_mirror(playlist, {account: provider}) == 'pending_create'
        assert store.playlists.occurrence_playback_context(
            playlist, started['entries'][0]['occurrenceId'], 'seed-video') is None
        assert store.playlists.reconcile_mirror(playlist, {account: provider}) == 'confirmed'
        assert provider.creations == 1 and provider.writes == 0
        assert [row['videoId'] for row in provider.playlists['PL_MIRROR_1']['tracks']] == ['seed-video']
