"""Generated retention follows the played playlist, independent of its audio source."""
from functools import partial
import asyncio
import json
import logging
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient
from tests.test_local_source_storage import snapshot
from tests.test_playlist_mirroring import MirrorClient, settle_mirror
from yt_playlist.controllers.music_api import MusicAPI
from yt_playlist.controllers.recommendation_jobs import CollectionCommands
from yt_playlist.composition import playback_feedback
from yt_playlist.core.music_api_contract import PlayMusic
from yt_playlist.core.playlist_backup_files import PlaylistBackupFiles
from yt_playlist.library import generated_acquisition, recording_playlists, playlist_undo
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.repos.music_api import MusicAPIRepo
from yt_playlist.web.app import create_app

ROOT = Path(__file__).resolve().parents[1]
NOW = 100 * 86400


@pytest.fixture
def local_case(store, tmp_path, monkeypatch):
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    app = create_app(store, dict, now_fn=lambda: NOW, background_work=False)
    api = MusicAPI(MusicAPIRepo(store), profiles=store.musical_profiles,
                   tracks=store.tracks, playlists=store.playlists.repository, music=app.state.local_music,
                   predictions=store.vibe_predictions)
    source = store.conn.execute("SELECT recording_id FROM track_sources WHERE local_id='local-file-0'").fetchone()
    try:
        yield SimpleNamespace(app=app, api=api, recording=source['recording_id'])
    finally:
        app.state.ctx.work.close_admission()
        app.state.ctx.work.coordinator.shutdown()
        assert app.state.ctx.work.coordinator.join(10)


def save_generated(store, case, title='Mix', account=None, *, now=1):
    return recording_playlists.save_generated(store, case.api, title,
        [{'recording_id': case.recording}], account_id=account, now=now)


@pytest.mark.parametrize('connection', ['no-account', 'disconnected', 'connected'])
def test_worker_collects_each_mirrorless_generated_playlist(store, local_case, connection):
    account = None if connection == 'no-account' else store.accounts.upsert_account('Main', None, True)
    clients = {account: FakeClient()} if connection == 'connected' else {}
    ids = [save_generated(store, local_case, title, account) for title in ('First mix', 'Second mix')]
    commands = CollectionCommands(store, lambda: clients, lambda: NOW,
        lambda name, fn, *args, **kwargs: partial(fn, *args, **kwargs), logging.getLogger(__name__), None)
    commands.generated(full=True)
    assert all(store.playlists.get_playlist(pid) is None for pid in ids)
    captures = store.conn.execute("SELECT playlist_id,file_status FROM collection_file_writes "
                                  "WHERE kind='playlist-backup'").fetchall()
    assert {(row[0], row[1]) for row in captures} == {(pid, 'ready') for pid in ids}
    if clients:
        assert clients[account].deleted == []


@pytest.mark.parametrize('connection', ['no-account', 'disconnected', 'connected'])
def test_worker_keeps_new_mirrorless_playlist_until_creation_grace(store, local_case, connection):
    account = None if connection == 'no-account' else store.accounts.upsert_account('Main', None, True)
    clients = {account: FakeClient()} if connection == 'connected' else {}
    created = NOW - 35
    pid = save_generated(store, local_case, account=account, now=created)
    clock = [NOW]
    commands = CollectionCommands(store, lambda: clients, lambda: clock[0],
        lambda name, fn, *args, **kwargs: partial(fn, *args, **kwargs), logging.getLogger(__name__), None)

    for at in (NOW, created + 7 * 86400 - 1):
        clock[0] = at
        commands.generated(full=True)
        assert store.playlists.get_playlist(pid) is not None
        assert store.actions.get_actions() == []

    clock[0] += 1
    commands.generated(full=True)
    assert store.playlists.get_playlist(pid) is None
    assert [action.kind for action in store.actions.get_actions()] == ['gc_generated']
    if clients:
        assert clients[account].deleted == []


def controller_listens(initial, dispatch):
    # Run the actual controller and local-audio range accounting. Only transport
    # and media time are controlled; the emitted request is posted to the real route.
    script = r'''
const fs = require('node:fs'), vm = require('node:vm'), crypto = require('node:crypto').webcrypto;
const payload = JSON.parse(process.argv[1]);
const window = new EventTarget(), document = new EventTarget(), storage = new Map();
class CustomEvent extends Event { constructor(name, options = {}) { super(name); this.detail = options.detail; } }
window.navigator = {locks: {request: (_, __, callback) => callback({})}};
window.localStorage = {get length() {return storage.size;}, key: index => [...storage.keys()][index],
  getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value),
  removeItem: key => storage.delete(key)};
let now = 0, audio;
class Audio extends EventTarget {
  constructor() {super(); this.currentTime = 0; this.duration = 1; this.paused = true;
    this.ended = false; this.muted = false; this.volume = 1; this.playbackRate = 1; this.seeking = false;}
  async play() {this.paused = false;}
  pause() {this.paused = true; this.dispatchEvent(new Event('pause'));}
  getAttribute(name) {return this[name];}
  removeAttribute(name) {delete this[name];}
  load() {}
  tick(position, ended = false) {now = position * 1000; this.currentTime = position; this.ended = ended;
    this.dispatchEvent(new Event(ended ? 'ended' : 'timeupdate'));}
}
document.createElement = name => {if (name !== 'audio') throw Error(name); return audio = new Audio();};
document.body = {appendChild: element => element};
const requests = [], errors = [];
const fetch = async (path, options) => {
  if (path === '/radio/status') return {ok: true, json: async () => ({active: false})};
  if (path === '/commands/local-playback') return {ok: true};
  if (path.startsWith('/playback/local-listen/')) {
    requests.push({path, body: JSON.parse(options.body)}); return {ok: true};
  }
  const body = payload.dispatch[path.split('?')[0]];
  if (!body) throw Error('Unexpected request ' + path);
  return {ok: true, json: async () => body};
};
const context = vm.createContext({window, document, fetch, CustomEvent, URLSearchParams, crypto,
  AbortSignal, AbortController, performance: {now: () => now}, setTimeout, clearTimeout, console});
for (const file of ['playback-sources.js', 'playback-storage.js', 'playback-radio.js', 'playback-controller.js']) {
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
}
const controller = new window.playbackController.constructor({
  youtube: {async pauseIfPlaying() {}, async stop() {}},
  report: state => {if (state?.error) errors.push(String(state.error));}});
(async () => {
  await controller.play(payload.initial);
  audio.tick(0); audio.tick(.6); audio.tick(1, true);
  await new Promise(resolve => setTimeout(resolve, 20));
  await controller.stop();
  process.stdout.write(JSON.stringify({requests, errors}));
})().catch(error => {console.error(error); process.exitCode = 1;});
'''
    result = subprocess.run(['node', '-e', script, json.dumps({'initial': initial, 'dispatch': dispatch})],
                            cwd=ROOT, text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    observed = json.loads(result.stdout)
    assert observed['errors'] == []
    assert len(observed['requests']) == 2
    assert observed['requests'][-1]['body']['completed'] is True
    assert observed['requests'][-1]['body']['audible'] == 1
    return observed['requests']


@pytest.mark.parametrize('ownership', ['no-account', 'account', 'mirrored'])
def test_local_listen_protects_only_its_playlist_through_the_shared_routes(store, local_case, ownership):
    account = store.accounts.upsert_account('Main', None, True) if ownership != 'no-account' else None
    provider = None
    if ownership == 'mirrored':
        key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (local_case.recording,)).fetchone()[0]
        with store.conn:
            remote_source = store.tracks.repository.create_entry(local_case.recording, key, 'exact-upload',
                None, 'Song 0', 'Artist')
            store.conn.execute('UPDATE track_sources SET available=1,duration_s=1 WHERE id=?', (remote_source,))
        pid = recording_playlists.save_generated(store, local_case.api, 'Played mix',
            [{'recording_id': local_case.recording, 'video_id': 'exact-upload'}], account_id=account, now=1)
        provider = MirrorClient()
        assert settle_mirror(store.youtube, pid, {account: provider}) == 'confirmed'
    else:
        pid = save_generated(store, local_case, 'Played mix', account)
    unplayed = save_generated(store, local_case, 'Same songs, never played', account)
    initial = local_case.api.queue(PlayMusic(kind='playlist', id=pid, source='local'))
    entry = initial[0]
    with TestClient(local_case.app, base_url='http://localhost') as web:
        path = f'/playback/playlist/{pid}/{entry["occurrenceId"]}'
        dispatched = web.get(path, params={'source': 'local'})
        continuation = f'/playback/playlist/{pid}/continuation'
        following = web.get(continuation, params={'after': entry['occurrenceId']})
        requests = controller_listens(initial, {path: dispatched.json(), continuation: following.json()})
        for request in requests * 2:  # Repeated delivery must not add another play.
            assert web.post(request['path'], json=request['body']).status_code == 204
        changed = {**requests[-1]['body'], 'playlist': unplayed}
        # HTTP acknowledges durable capture. Projection rejects a conflicting
        # reuse of the listen ID without moving its original playlist evidence.
        assert web.post(requests[-1]['path'], json=changed).status_code == 204
        while store.playback_feedback.pending():
            local_case.app.state.ctx.work.run_worker('playback_feedback', playback_feedback.drain, store)
    events = [dict(row) for row in store.conn.execute('SELECT * FROM play_events')]
    assert len(events) == 1 and events[0]['audible_s'] == 1 and events[0]['local_completed_at'] is not None
    assert events[0]['membership_ref_id'] == pid and events[0]['account_id'] is None
    scope = store.playlists.get_playlist(pid).playlist_scope_id
    assert store.charts.get_playlist_playback_stats() == {pid: (NOW, 1)}
    assert store.charts.recently_played_playlist_scopes(NOW - 7 * 86400, NOW) == {scope}
    collected = generated_acquisition.gc_generated_playlists(store, {account: provider} if provider else {}, NOW + 1)
    assert store.playlists.get_playlist(pid) is not None
    assert [row['playlist_id'] for row in collected] == [unplayed]
    if provider:
        assert provider.playlists  # The listened mirror survives too.
    assert scope not in store.charts.recently_played_playlist_scopes(NOW + 1, NOW + 8 * 86400)


@pytest.mark.parametrize('ownership', ['no-owner', 'account', 'mirrored'])
@pytest.mark.parametrize('event', ['native-state', 'live-play'])
def test_youtube_playlist_listen_survives_cleanup_after_playback_stops(store, local_case, ownership, event):
    from tests.test_extension_playback import run_playlist_scenario
    from tests.web.test_bridge_route import EXTENSION_ORIGIN

    account = store.accounts.upsert_account('Main', None, True)
    owner = None if ownership == 'no-owner' else account
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (local_case.recording,)).fetchone()[0]
    with store.conn:
        source = store.tracks.repository.create_entry(local_case.recording, key, 'exact-upload',
            None, 'Song 0', 'Artist')
        store.conn.execute('UPDATE track_sources SET available=1,duration_s=300 WHERE id=?', (source,))
    pid = recording_playlists.save_generated(store, local_case.api, 'Played YouTube mix',
        [{'recording_id': local_case.recording, 'video_id': 'exact-upload'}], account_id=owner, now=1)
    unplayed = save_generated(store, local_case, 'Same song, never played', owner)
    provider = MirrorClient() if ownership == 'mirrored' else None
    if provider:
        assert settle_mirror(store.youtube, pid, {account: provider}) == 'confirmed'
    else:
        assert store.playlists.get_playlist(pid).provider_playlist_id is None
    scope = store.playlists.get_playlist(pid).playlist_scope_id
    entry = local_case.api.queue(PlayMusic(kind='playlist', id=pid, source='youtube'))[0]
    bridge = local_case.app.state.ctx.bridge

    with TestClient(local_case.app, base_url='http://localhost') as web:
        with web.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as socket:
            started = web.post('/play', json={'url': f'https://music.youtube.com/watch?v={entry["videoId"]}',
                'mixed': True, 'generated': entry['generated'], 'playlistId': entry['playlistId']}).json()
            assert started['ok'] is True
            navigation = socket.receive_json()
            assert navigation['type'] == 'navigate' and navigation['playlistContext'] == scope
            # Drive the actual extension worker with the real navigation frame.
            # Only Chrome transport and the native media sample are controlled.
            frames = run_playlist_scenario('playlist_context_capture', navigation)
            observed = next(frame for frame in frames if frame['type'] ==
                            ('pevent' if event == 'native-state' else 'play'))
            assert observed['playlistContext'] == scope
            socket.send_json(observed)
            deadline = time.monotonic() + 3
            while scope not in store.charts.recently_played_playlist_scopes(NOW - 7 * 86400, NOW):
                assert time.monotonic() < deadline, 'The heard playlist was not recorded'
                time.sleep(.01)
            assert store.charts.get_playlist_playback_stats() == {pid: (NOW, 1)}
            if event == 'live-play':
                assert not bridge.now_playing['playlist_ytm_id'], 'native playback controls must keep their real queue'
            # A standalone play of exactly the same song has no saved context.
            direct = web.post('/play', json={'url': navigation['url'], 'mixed': True}).json()
            assert direct['ok'] is True
            direct_navigation = socket.receive_json()
            while direct_navigation.get('type') != 'navigate':
                direct_navigation = socket.receive_json()
            assert 'playlistContext' not in direct_navigation
            direct_frames = run_playlist_scenario('playlist_context_capture', direct_navigation)
            assert all('playlistContext' not in frame for frame in direct_frames)
            for frame in direct_frames:
                socket.send_json(frame)
        assert bridge.now_playing is None
    # Drain the standalone direct play captured on disconnect before running GC.
    while store.playback_feedback.pending():
        assert playback_feedback.drain(store)
    # No active-player protection is supplied: persisted listening alone keeps it.
    collected = generated_acquisition.gc_generated_playlists(store, {account: provider} if provider else {}, NOW + 1)
    assert store.playlists.get_playlist(pid) is not None
    assert [row['playlist_id'] for row in collected] == [unplayed]


@pytest.mark.parametrize('change', ['listen', 'adopt', 'active', 'edit', 'backup-failure', 'pending-mirror', 'new'])
def test_local_cleanup_rechecks_changes_and_requires_a_complete_backup(store, local_case, monkeypatch, change):
    pid = save_generated(store, local_case)
    scope = store.playlists.get_playlist(pid).playlist_scope_id
    protected = set()
    backup = generated_acquisition.backup_playlist

    def capture(*args, **kwargs):
        if change == 'backup-failure':
            raise OSError('controlled disk failure')
        result = backup(*args, **kwargs)
        if change == 'listen':
            track = local_case.app.state.local_music.catalog['tracks']['local-file-0']
            assert local_case.app.state.local_music.record_listen('local-file-0', str(uuid4()),
                track['recordingReference'], .6, True, False, 'UTC', playlist_id=pid) == 'accepted'
            while store.playback_feedback.pending():
                assert playback_feedback.drain(store)
        elif change == 'adopt':
            store.playlists.set_playlist_provenance(scope, origin='tuneconsole', adopted=True)
        elif change == 'active':
            protected.add(pid)
        elif change == 'edit':
            store.playlists.set_playlist_title(pid, 'Edited while backing up', NOW)
        elif change == 'new':
            with store.conn:
                store.conn.execute('UPDATE playlists SET created_at=? WHERE id=?', (NOW, pid))
        return result

    monkeypatch.setattr(generated_acquisition, 'backup_playlist', capture)
    if change == 'pending-mirror':
        state = store.youtube.mirror_state(pid)
        assert store.youtube.repository.set_mirror_attempt(
            pid, state['local_revision'], {'kind': 'create', 'marker': 'pending'}
        )
    assert generated_acquisition.gc_generated_playlists(store, {}, NOW, protected_playlists=lambda: protected) == []
    assert store.playlists.get_playlist(pid) is not None


@pytest.mark.parametrize('empty', [False, True])
def test_local_cleanup_backup_restores_order_repeats_sources_recipe_and_provenance(store, local_case, empty):
    sources = list(store.conn.execute("SELECT id,recording_id FROM track_sources WHERE source_type='local' ORDER BY id"))
    items = [(row['id'], row['recording_id'], str(uuid4()), 'local', row['id']) for row in sources]
    items.append(items[0])
    pid = store.playlists.create_device_playlist('Repeated songs', items, generated=True, now=1)
    if empty:
        for item in store.playlists.device_playlist(pid)['entries']:
            current = store.playlists.device_playlist(pid)
            assert store.playlists.edit_device_playlist(pid, current['content_hash'], 'remove', occurrence=item['id'])
        items = []
    scope = store.playlists.get_playlist(pid).playlist_scope_id
    store.playlists.set_playlist_group(scope, 'A saved group')
    store.playlist_recipes.set_recipe(scope, {'model': 'test', 'facets': {}}, 1)
    before = store.playlists.device_playlist(pid)
    collected = generated_acquisition.gc_generated_playlists(store, {}, NOW)
    assert len(collected) == 1 and store.playlists.get_playlist(pid) is None
    payload = PlaylistBackupFiles().load(collected[0]['backup'])
    assert payload['local_playlist'] == before and payload['snapshot_version'] == 3
    action = store.actions.get_actions()[0]
    playlist_undo.undo_action(store, action.id, {}, NOW + 1)
    restored = store.playlists.get_quarantined_playlists()
    assert len(restored) == 1
    saved = store.playlists.device_playlist(restored[0].id)
    fields = ('track_source_id', 'recording_id', 'recording_reference', 'playback_source_policy', 'source_pin_id')
    assert [tuple(item[field] for field in fields) for item in saved['entries']] == items
    assert store.playlist_recipes.get_recipe(restored[0].playlist_scope_id)['model'] == 'test'
    assert store.playlists.get_playlist_groups()[restored[0].playlist_scope_id] == 'A saved group'
    assert store.actions.get_action(action.id).status == 'undone'


def test_local_playlist_listen_survives_a_later_account_and_mirror(store, local_case):
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (local_case.recording,)).fetchone()[0]
    with store.conn:
        source = store.tracks.repository.create_entry(local_case.recording, key, 'exact-upload',
            None, 'Song 0', 'Artist')
        store.conn.execute('UPDATE track_sources SET available=1 WHERE id=?', (source,))
    pid = recording_playlists.save_generated(store, local_case.api, 'Played before connecting',
        [{'recording_id': local_case.recording, 'video_id': 'exact-upload'}], now=1)
    track = local_case.app.state.local_music.catalog['tracks']['local-file-0']
    assert local_case.app.state.local_music.record_listen('local-file-0', str(uuid4()),
        track['recordingReference'], .6, True, False, 'UTC', playlist_id=pid) == 'accepted'
    while store.playback_feedback.pending():
        assert playback_feedback.drain(store)
    account = store.accounts.upsert_account('Main', None, True)
    provider = MirrorClient()
    assert settle_mirror(store.youtube, pid, {account: provider}) == 'confirmed'
    assert store.charts.get_playlist_playback_stats() == {pid: (NOW, 1)}
    assert generated_acquisition.gc_generated_playlists(store, {account: provider}, NOW + 1) == []
    assert store.playlists.get_playlist(pid) is not None and provider.playlists


def test_local_cleanup_keeps_playlist_when_its_recovery_record_cannot_be_saved(store, local_case, monkeypatch):
    pid = save_generated(store, local_case)
    before = store.playlists.device_playlist(pid)

    def fail(*args, **kwargs):
        raise OSError('controlled recovery-record failure')

    monkeypatch.setattr(store.actions.repository, 'publish_record', fail)
    assert generated_acquisition.gc_generated_playlists(store, {}, NOW) == []
    assert store.playlists.device_playlist(pid) == before
    assert not store.actions.get_actions()
    assert store.conn.execute("SELECT 1 FROM collection_file_writes WHERE kind='playlist-backup' "
                              "AND file_status='ready'").fetchone()


def test_live_player_protects_paused_playlist_until_stop_or_disconnect(store, local_case):
    from yt_playlist.composition.worker_composition import collection_commands

    pid = save_generated(store, local_case)
    worker = SimpleNamespace(ctx=local_case.app.state.ctx,
        work=SimpleNamespace(worker=lambda *args, **kwargs: None))
    protection = collection_commands(worker).protected_playlists
    player = local_case.app.state.ctx.music_player

    async def received(expected):
        async with asyncio.timeout(2):
            while player.protected_playlists() != expected:
                await asyncio.sleep(.001)

    with TestClient(local_case.app, base_url='http://localhost') as web:
        with web.websocket_connect('/api/music/player', headers={'host': 'localhost'}) as socket:
            for state in ('starting', 'playing', 'paused'):
                socket.send_json({'type': 'playback', 'playlist': pid, 'state': state})
                web.portal.call(received, {pid})
                assert generated_acquisition.gc_generated_playlists(store, {}, NOW,
                    protected_playlists=protection) == []
            assert not store.conn.execute('SELECT 1 FROM play_events').fetchone()
            socket.send_json({'type': 'playback', 'playlist': None})
            web.portal.call(received, set())
            assert len(generated_acquisition.gc_generated_playlists(store, {}, NOW,
                protected_playlists=protection)) == 1
            pid = save_generated(store, local_case)
            socket.send_json({'type': 'playback', 'playlist': pid})
            web.portal.call(received, {pid})
        web.portal.call(received, set())
        assert len(generated_acquisition.gc_generated_playlists(store, {}, NOW,
            protected_playlists=protection)) == 1
