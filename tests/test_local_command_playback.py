"""Local browser exits must reach custom commands with the playing duration."""
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from tests.test_custom_commands import commands, definition, finished
from tests.test_music_api import local_album_track, music_api
from yt_playlist.core.music_api_contract import PlayMusic
from yt_playlist.library import rating_projection
from yt_playlist.web.routes import commands as command_routes


@pytest.mark.parametrize('position,liked,expected', [
    (40, False, 'skip'),
    (169, False, 'skip'),
    (170, False, 'play_complete'),
    (190, False, 'play_complete'),
    (190, True, 'play_complete_already_liked'),
])
def test_local_next_classifies_the_actual_exit(store, music_api, commands, position, liked, expected):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for the production playback controller')
    _, identity, recording, local, _ = local_album_track(store, music_api, 'Local clock', 'Release')
    music_api.music.catalog['tracks'][identity]['entry']['duration'] = 200
    entry = music_api.queue(PlayMusic(kind='track', id=recording, source_id=local))[0]
    if liked:
        account = store.accounts.get_accounts()[0].id
        rating_projection.record_confirmed(store, account, 'Local clock', 'LIKE', 100)
    for kind in ('skip', 'play_complete_already_liked' if liked else 'play_complete'):
        commands.save(definition(kind))

    script = r"""
const fs = require('node:fs'), vm = require('node:vm'), crypto = require('node:crypto').webcrypto;
const [entry, position] = JSON.parse(process.argv[1]);
const window = new EventTarget(), document = new EventTarget();
window.navigator = {locks: {request: (_, __, callback) => callback({})}};
window.localStorage = {length: 0, getItem: () => null};
const events = [], errors = [];
const fetch = async (path, options) => {
  if (path === '/radio/status') return {ok: true, json: async () => ({active: false})};
  if (path !== '/commands/local-playback') throw Error('Unexpected request ' + path);
  events.push(JSON.parse(options.body));
  return {ok: true};
};
const context = vm.createContext({window, document, fetch, URLSearchParams, crypto,
  AbortSignal, AbortController, performance, setTimeout, clearTimeout, console});
for (const file of ['playback-sources.js', 'playback-storage.js', 'playback-radio.js', 'playback-controller.js']) {
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
}
const source = {async start() {}, async stop() {}, async pauseIfPlaying() {}, seek: value => value};
const controller = new window.playbackController.constructor({local: source, youtube: source,
  report: state => {if (state?.error) errors.push(String(state.error));}});
const timeout = setTimeout(() => {console.error({events, errors}); process.exitCode = 1;}, 3000);
(async () => {
  await controller.play([entry, entry]);
  await controller.seek(position);
  await controller.command('next');
  await controller.stop();
  process.stdout.write(JSON.stringify({events, errors}));
})().catch(error => {console.error(error); process.exitCode = 1;}).finally(() => clearTimeout(timeout));
"""
    result = subprocess.run([node, '-e', script, json.dumps([entry, position])],
                            cwd=Path(__file__).resolve().parents[1], text=True,
                            capture_output=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    observed = json.loads(result.stdout)
    assert observed['errors'] == []
    exits = [event for event in observed['events'] if event['kind'] == 'skip']
    assert len(exits) == 1 and exits[0]['position'] == position, observed

    app = FastAPI()
    app.include_router(command_routes.build(SimpleNamespace(custom_commands=commands)))
    with TestClient(app) as web:
        for event in observed['events']:
            assert web.post('/commands/local-playback', json=event).status_code == 202
    finished(commands, 1)
    commands.pending.join()
    records = commands.history.page()['items']
    assert [record['event']['kind'] for record in records] == [expected], exits
    assert exits[0]['duration'] == 200
