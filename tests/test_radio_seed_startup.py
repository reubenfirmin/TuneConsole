"""Known seeds dispatch without preparation or provider feedback gates."""
from fastapi.testclient import TestClient
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import pytest
import shutil
import subprocess
from threading import Event
import time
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

        monkeypatch.setattr(radio_recording_playback, 'RadioCandidates', forbidden)
        monkeypatch.setattr(store.tracks, 'version_policy', forbidden)
        monkeypatch.setattr(store.youtube, 'reconcile_mirror', forbidden)
        result = client.post('/radio/seed', json={'recording_key': seed['key']}).json()
        assert result['ok']
        assert result['entry']['recordingId'] == seed['recording_id']
        assert result['entry']['source'] == source
        if source == 'youtube':
            assert result['entry']['videoId'] == 'known-seed'
        else:
            assert result['entry']['mediaUrl'] == '/local-audio/' + seed['local_id']
        assert result['seed_playlist_id'] == result['entry']['playlistId']
        assert isinstance(result['entry']['occurrenceId'], int)
        assert app.state.ctx.radio.session is None
        saved = store.playlists.device_playlist(result['seed_playlist_id'])
        assert saved is not None and len(saved['entries']) == 1
        assert saved['entries'][0]['recording_id'] == seed['recording_id']
        assert len(store.playlists.repository.list_device_playlists()) == len(before) + 1


@pytest.mark.parametrize('seed_dispatched', [False, True])
def test_the_seeds_new_listen_cannot_invalidate_its_session_setup(store, seed_dispatched):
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
        # A concurrent listen can arrive after explicit seed selection and
        # before setup. The app request ID preserves that admitted selection;
        # it does not claim actual output or wait for a provider response.
        store.history.record_play_event(account, seed['key'], seed['video_id'], now - 1,
                                        source_timezone='UTC', context_choice=True)
        if seed_dispatched:
            request['seed_playback_id'] = 'a' * 32
        result = client.post('/radio/start', json=request).json()
        assert result['ok'] is seed_dispatched
        assert (radio.session is not None) is seed_dispatched


@pytest.mark.parametrize('source', ['youtube', 'local'])
@pytest.mark.parametrize('interruption', ['none', 'source_lookup', 'session_save', 'failed_dispatch', 'lost_response'])
def test_shared_player_dispatches_before_independent_session_work_and_never_replays_it(source, interruption):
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
let finishSession, finishLookup, starts = 0, stops = 0, work = 0, reads = 0,
  sessionStops = 0, playing = false, prepared = false;
const completed = () => ({ok: true, active: true, episode_id: 'episode', local_id: 42, entries: [saved]});
const reply = value => ({ok: true, json: async () => value});
const fetch = async (path, options) => {
  if (path === '/radio/seed') return interruption === 'source_lookup'
    ? new Promise(resolve => {finishLookup = () => resolve(reply({ok: true, entry: seed}));})
    : reply({ok: true, entry: seed});
  if (path === '/radio/status') return reply({active: false});
  if (path === '/radio/start') {
    assert.equal(starts, 1, 'session preparation must follow source dispatch');
    assert.equal(playing, source === 'local', 'YouTube has supplied no playback observations');
    assert.equal(JSON.parse(options.body).recording_key, seed.recordingKey);
    assert.equal(typeof JSON.parse(options.body).seed_playback_id, 'string');
    work++;
    if (interruption === 'lost_response') throw Error('Lost start response');
    return new Promise(resolve => {finishSession = () => {prepared = true; resolve(reply(completed()));};});
  }
  if (path === '/radio/launch/launch') {
    reads++;
    return reply(prepared ? {launch_id: 'launch', pending: false, ...completed()} : {launch_id: 'launch', pending: true});
  }
  if (path === '/radio/stop') {sessionStops++; return reply({ok: true});}
  if (path === '/commands/local-playback') return reply({ok: true});
  throw Error('Unexpected pre-playback work: ' + path);
};
const context = vm.createContext({window, document, fetch, URLSearchParams, AbortController, AbortSignal,
  crypto: require('node:crypto').webcrypto, CustomEvent, performance, console, setTimeout, clearTimeout});
for (const file of ['playback-sources.js', 'playback-storage.js', 'playback-radio.js', 'playback-controller.js']) {
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
}
const adapter = {
  async start() {
    starts++;
    if (interruption === 'failed_dispatch') throw Error('Dispatch was rejected');
    playing = source === 'local';
    return {playbackId: source === 'youtube' ? 'a'.repeat(32) : undefined, pending: source === 'youtube'};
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
    await controller.play([{...seed, recordingId: 8, title: 'Newer choice'}]);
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
  if (interruption === 'failed_dispatch') {
    assert.equal((await launch).ok, false);
    assert.equal(work, 0, 'a failed dispatch must never start session preparation');
    return;
  }
  assert.equal(work, 1, 'preparation cannot wait for YouTube output or a command completion');
  if (interruption === 'lost_response') {
    assert.equal((await launch).pending, true);
    assert.equal(controller.state().entry.occurrenceId, undefined);
    prepared = true;
    assert.equal((await controller.reconcileRadioLaunch('launch')).ok, true);
  } else {
  assert.equal(controller.state().entry.occurrenceId, undefined);
  assert.equal(controller.state().paused, source === 'youtube');
  if (interruption === 'session_save') {
    await chooseNewer(); finishSession();
    assert.equal((await launch).ok, false);
    assert.equal(sessionStops, 1, 'the superseded session must be stopped without touching newer audio');
    assert.equal(controller.state().entry.recordingId, 8);
    return;
  }
  finishSession();
  assert.equal((await launch).ok, true);
  }
  assert.equal(starts, 1, 'attaching the saved occurrence must not replay the seed');
  assert.equal(stops, 0);
  assert.equal(controller.state().entry.occurrenceId, 17);
  assert.equal(controller.state().entry.radio.episode_id, 'episode');
  // A repeated request reconciles its existing application job read-only.
  assert.equal((await controller.startRadio({recording_key: seed.recordingKey, launch_id: 'launch'})).ok, true);
  assert.equal(starts, 1);
  assert.equal(stops, 0);
  assert.equal(work, 1);
  assert(reads > 0);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    result = subprocess.run([node, '-e', script, source, interruption], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_seed_preparation_runs_independently_without_any_playing_report(store, monkeypatch):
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
        loaded, release = Event(), Event()

        def observed_load(*args, **kwargs):
            positions.append(radio.session.position if radio.session else -1)
            loaded.set()
            assert release.wait(5), 'Test did not release recommendation preparation'
            return load(*args, **kwargs)

        monkeypatch.setattr(radio_recording_playback, 'RadioCandidates', observed_load)
        try:
            started = radio.start(recording_key=seed['key'], seed_playback_id='b' * 32)
            assert started['ok']
            assert loaded.wait(5), 'Initial preparation waited for a playing report'
            assert positions == [-1]
            assert len(store.playlists.device_playlist(started['local_id'])['entries']) == 1
            assert radio.session.heard == []
            assert radio.ctx.bridge.now_playing is None
        finally:
            release.set()
        # Inspect actual completed outputs, not a provider report or an idle
        # snapshot taken before the independent jobs have published their work.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if (len(store.playlists.device_playlist(started['local_id'])['entries']) == 3
                    and all(branch['tracks'] for branch in radio.status()['directions'])):
                break
            time.sleep(.01)
        assert positions == [-1]
        assert len(store.playlists.device_playlist(started['local_id'])['entries']) == 3
        assert all(branch['tracks'] for branch in radio.status()['directions'])


@pytest.mark.parametrize('when', ['normal', 'shutdown', 'user_stop'])
def test_playlist_delivery_after_queue_read(store, monkeypatch, caplog, when):
    from unittest.mock import Mock
    from yt_playlist.controllers.youtube.playback import PlaybackRequest

    app = create_app(store, dict, background_work=False)
    radio = app.state.ctx.radio
    work = radio.work
    entered, release, published = Event(), Event(), Event()
    shutdown = work.coordinator.shutdown

    def read_queue(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return PlaybackRequest('PLdelivery', ('sample',))

    def finish_shutdown():
        shutdown()
        release.set()

    send = Mock(return_value=True)
    monkeypatch.setattr(work.coordinator, 'shutdown', finish_shutdown)
    monkeypatch.setattr(radio.playback, 'request', read_queue)
    monkeypatch.setattr(radio.playback.bridge, 'send_control', send)
    monkeypatch.setattr(radio.playback, 'sync', lambda delivery: published.set())
    with TestClient(app, base_url='http://localhost'):
        session = SimpleNamespace(local_id=77, seed_playback_id=None, stop=Event(),
            playback_intent=radio.playback.bridge.begin_playback_intent(),
            stopped_by_user=False, delivery=None, directions=None)
        radio.session = session
        radio.playback.schedule(radio._delivery(session))
        assert entered.wait(3)
        if when == 'user_stop':
            session.stop.set()
        if when != 'shutdown':
            release.set()
            if when == 'normal':
                assert published.wait(3)
            assert work.wait(3)
    assert work.coordinator.join(1) and not work.active
    assert send.call_count == (1 if when == 'normal' else 0)
    assert published.is_set() == (when == 'normal')
    assert not [record for record in caplog.records if record.levelno >= 40]


def test_shutdown_unwinds_running_radio_iterator_before_store_closure(store, monkeypatch):
    from yt_playlist.core.activity import check_stopping, WorkClosing

    entered, release, cancelled, closed = Event(), Event(), Event(), Event()
    app = create_app(store, dict, background_work=False)
    client = TestClient(app, base_url='http://localhost')
    client.__enter__()
    ctx = app.state.ctx
    radio = ctx.radio
    stop_workers = radio.stop_workers

    def observe_stop():
        stop_workers()
        cancelled.set()

    def steps():
        try:
            entered.set()
            assert release.wait(5), 'Test did not release the running iterator'
            try:
                check_stopping()
            except WorkClosing:
                return
            pytest.fail('Shutdown did not cancel the admitted radio turn')
            yield 0
        finally:
            # This cleanup still needs its admitted reader. Shutdown must join
            # it before the caller is allowed to release the Store.
            assert store.conn.execute('SELECT 1').fetchone()[0] == 1
            closed.set()

    monkeypatch.setattr(radio, 'stop_workers', observe_stop)
    iterator = steps()
    radio._schedule_steps('radio-shutdown-test', iterator)
    try:
        assert entered.wait(3)
        with ThreadPoolExecutor(1) as pool:
            shutting_down = pool.submit(client.__exit__, None, None, None)
            try:
                assert cancelled.wait(3), 'Shutdown waited for the blocked reader before cancellation'
                assert not shutting_down.done()
                assert not closed.is_set()
            finally:
                release.set()
            shutting_down.result(5)
        assert closed.is_set() and iterator.gi_frame is None
        assert not radio._background_steps and not ctx.work.active
        assert ctx.work.coordinator.join(1)
        assert store.conn.execute('SELECT 1').fetchone()[0] == 1
    finally:
        release.set()
        if ctx.work.closing_reason != 'shutdown':
            client.__exit__(None, None, None)
        client.close()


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
        assert store.youtube.reconcile_mirror(started['local_id'], {account: provider}) == 'confirmed'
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
                store.youtube.reconcile_mirror(playlist, {account: provider})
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
            assert store.youtube.reconcile_mirror(playlist, {account: provider}) == 'pending_create'
        context = store.youtube.occurrence_playback_context(
            playlist, started['entries'][0]['occurrenceId'], 'seed-video')
        if failure == 'lost-create':
            assert context is None
        else:
            # A returned create ID already contains the seed song, so the first
            # navigation can use it without waiting for provider readback.
            assert context == {'provider_id': 'PL_MIRROR_1', 'index': 0}
        assert store.youtube.reconcile_mirror(playlist, {account: provider}) == 'confirmed'
        assert provider.creations == 1 and provider.writes == 0
        assert [row['videoId'] for row in provider.playlists['PL_MIRROR_1']['tracks']] == ['seed-video']
