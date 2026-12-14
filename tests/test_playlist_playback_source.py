"""A playback request's source restriction must survive occurrence resolution."""
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from tests.test_music_api import local_album_track, music_api
from yt_playlist.core.music_api_contract import CreateMusicPlaylist, PlayMusic
from yt_playlist.web.routes.playlist_playback import build


@pytest.mark.parametrize('requested,preferred', [
    ('local', 'youtube'), ('youtube', 'local'), ('all', 'youtube'), ('all', 'local'),
])
@pytest.mark.parametrize('initial_count', [1, 2], ids=['continuation', 'queued-next'])
def test_explicit_source_survives_dispatch_and_next(store, music_api, requested, preferred, initial_count):
    _, _, recording, local, remote = local_album_track(store, music_api, 'Dual', 'Release')
    with store.conn:
        store.conn.execute('UPDATE track_sources SET playback_preferred=(id=?) WHERE recording_id=?',
                           (local if preferred == 'local' else remote, recording))
    pid = music_api.create_playlist(CreateMusicPlaylist(name='Flexible', tracks=[
        {'track_id': recording}, {'track_id': recording},
    ]))['playlist_id']
    initial = music_api.queue(PlayMusic(kind='playlist', id=pid, source=requested))
    expected = preferred if requested == 'all' else requested
    assert [entry['source'] for entry in initial] == [expected, expected]

    ctx = SimpleNamespace(store=store, local_music=music_api.music,
        album_commands=lambda: SimpleNamespace(live=None),
        first_sounds=SimpleNamespace(extend=lambda *args: None))
    app = FastAPI()
    app.include_router(build(ctx))
    dispatch = {}
    with TestClient(app) as web:
        for entry in initial:
            path = f'/playback/playlist/{pid}/{entry["occurrenceId"]}'
            dispatch[path] = {}
            for source in ('all', 'local', 'youtube'):
                response = web.get(path, params={'source': source})
                assert response.status_code == 200
                dispatch[path][source] = response.json()
        path = f'/playback/playlist/{pid}/continuation'
        dispatch[path] = {}
        for source in ('all', 'local', 'youtube'):
            response = web.get(path, params={'after': initial[0]['occurrenceId'], 'source': source})
            assert response.status_code == 200
            dispatch[path][source] = response.json()

    observed = run_playback(initial[:initial_count], dispatch)
    assert observed['errors'] == [], observed
    assert observed['index'] == 1, observed
    assert observed['starts'] == [expected, expected], observed
    assert all(item['source_pin_id'] is None and item['playback_source_policy'] is None
               for item in store.playlists.device_playlist(pid)['entries'])


@pytest.mark.parametrize('requested', ['local', 'youtube'])
@pytest.mark.parametrize('missing_at_queue', [False, True], ids=['lost-before-dispatch', 'missing-at-queue'])
def test_explicit_unavailable_source_never_uses_the_other_copy(store, music_api, requested, missing_at_queue):
    _, _, recording, local, remote = local_album_track(store, music_api, 'Dual', 'Release')
    pid = music_api.create_playlist(CreateMusicPlaylist(name='Flexible', tracks=[{'track_id': recording}]))['playlist_id']
    request = PlayMusic(kind='playlist', id=pid, source=requested)
    initial = music_api.queue(request)
    with store.conn:
        target_source = local if requested == 'local' else remote
        store.conn.execute('UPDATE track_sources SET available=0 WHERE id=?', (target_source,))
        from yt_playlist.repos import source_metadata
        source_metadata.refresh_entries(store.conn, (target_source,))
    if missing_at_queue:
        initial = music_api.queue(request)
    ctx = SimpleNamespace(store=store, local_music=music_api.music,
        album_commands=lambda: SimpleNamespace(live=None),
        first_sounds=SimpleNamespace(extend=lambda *args: None))
    app = FastAPI()
    app.include_router(build(ctx))
    path = f'/playback/playlist/{pid}/{initial[0]["occurrenceId"]}'
    with TestClient(app) as web:
        dispatch = {path: {source: web.get(path, params={'source': source}).json()
                           for source in ('all', 'local', 'youtube')}}
    assert dispatch[path]['all']['entry'] is not None
    assert dispatch[path][requested]['entry'] is None
    observed = run_playback(initial, dispatch, advance=False)
    assert observed['starts'] == [], observed
    assert observed['errors'], observed
    assert len(observed['requests']) == 1, observed
    saved = store.playlists.device_playlist(pid)['entries'][0]
    assert saved['source_pin_id'] is None and saved['playback_source_policy'] is None


def run_playback(initial, dispatch, *, advance=True):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for the production playback controller')

    script = r"""
const fs = require('node:fs'), vm = require('node:vm'), crypto = require('node:crypto').webcrypto;
const payload = JSON.parse(process.argv[1]);
const window = new EventTarget(), document = new EventTarget();
window.navigator = {locks: {request: (_, __, callback) => callback({})}};
window.localStorage = {length: 0, getItem: () => null};
const starts = [], requests = [], errors = [];
const fetch = async path => {
  if (path === '/radio/status') return {ok: true, json: async () => ({active: false})};
  if (path === '/commands/local-playback') return {ok: true};
  requests.push(path);
  const url = new URL(path, 'http://127.0.0.1');
  const body = payload.dispatch[url.pathname]?.[url.searchParams.get('source') || 'all'];
  if (!body) throw Error('Unexpected request ' + path);
  return {ok: true, json: async () => body};
};
const context = vm.createContext({window, document, fetch, URL, URLSearchParams, CustomEvent,
  AbortSignal, AbortController, performance, setTimeout, clearTimeout, console, crypto});
for (const file of ['playback-sources.js', 'playback-storage.js', 'playback-radio.js', 'playback-controller.js']) {
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
}
const source = {async start(entry) {starts.push(entry.source);}, async stop() {},
  async pauseIfPlaying() {}};
const controller = new window.playbackController.constructor({local: source, youtube: source,
  report: state => {if (state?.error) errors.push(String(state.error));}});
const timeout = setTimeout(() => {console.error({starts, requests, errors}); process.exitCode = 1;}, 3000);
(async () => {
  await controller.play(payload.initial);
  if (payload.advance) await controller.command('next');
  const state = controller.state();
  await controller.stop();
  process.stdout.write(JSON.stringify({starts, requests, errors, index: state?.index}));
})().catch(error => {console.error(error); process.exitCode = 1;}).finally(() => clearTimeout(timeout));
"""
    result = subprocess.run([node, '-e', script, json.dumps({'initial': initial, 'dispatch': dispatch, 'advance': advance})],
                            cwd=Path(__file__).resolve().parents[1], text=True,
                            capture_output=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)
