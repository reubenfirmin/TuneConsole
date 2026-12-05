"""The store ZIP executes the same worker graph with narrowly scoped permissions."""
import json
from pathlib import Path
import shutil
import subprocess
import zipfile

import pytest

from scripts.audio_model.bundle import SCRIPTS, VENDOR_FILES
from tests.audio_model_fixtures import write_model_fixture


ROOT = Path(__file__).resolve().parents[1]


def package_source(tmp_path):
    shutil.copytree(ROOT / 'extension', tmp_path / 'extension',
                    ignore=shutil.ignore_patterns('vendor', '__pycache__'))
    write_model_fixture(tmp_path / 'extension/audio_model')
    (tmp_path / 'scripts').mkdir()
    shutil.copyfile(ROOT / 'scripts/build-extension.sh', tmp_path / 'scripts/build-extension.sh')
    shutil.copytree(ROOT / 'scripts/audio_model', tmp_path / 'scripts/audio_model',
                    ignore=shutil.ignore_patterns('__pycache__'))


@pytest.mark.parametrize("bootstrap", ["current", "legacy_bootstrap", "missing_receiver_option"])
def test_store_package_loads_worker_modules_and_saved_playlist_radio(tmp_path, bootstrap):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the packaged worker smoke check")
    package_source(tmp_path)
    research = tmp_path / 'extension/audio_model/unused-research.bin'
    research.parent.mkdir(exist_ok=True)
    research.write_bytes(b'research assets must never enter the store ZIP')
    if bootstrap != "current":
        background = tmp_path / "extension" / "background.js"
        source = background.read_text().replace("receiverRevision: TC_CONFIG.receiverRevision, ", "")
        if bootstrap == "legacy_bootstrap":
            source = source.replace("revision: TC_CONFIG.sensorRevision, ", "")
        background.write_text(source)
    built = subprocess.run(["bash", str(tmp_path / "scripts" / "build-extension.sh")],
                           capture_output=True, text=True, timeout=20)
    assert built.returncode == 0, built.stderr
    source = json.loads((ROOT / "extension" / "manifest.json").read_text())
    archive, = (tmp_path / "dist").glob("*.zip")
    with zipfile.ZipFile(archive) as package:
        manifest = json.loads(package.read("manifest.json"))
        assert manifest == {key: value for key, value in source.items() if key != "key"}
        assert "README.md" not in package.namelist()
        assert 'audio_probe.js' not in package.namelist()
        capture_files = {'audio_capture.js', 'worker/audio_capture.js',
                         'worker/audio_sampler.js', 'worker/audio_collection.js',
                         'audio_capture_frame.html', 'audio_capture_frame.js'}
        assert capture_files <= set(package.namelist())
        assert not {'audio_preview_capture.js', 'worker/audio_preview.js',
                    'audio_preview_frame.html', 'audio_preview_frame.js'} & set(package.namelist())
        for name in capture_files:
            assert package.read(name) == (ROOT / 'extension' / name).read_bytes()
        assert any('audio_capture.js' in script['js'] for script in manifest['content_scripts'])
        assert any('audio_capture_frame.html' in resource['resources']
                   for resource in manifest['web_accessible_resources'])
        assert not {'tabs', 'history'} & set(manifest['permissions'])
        assert 'audio_model/unused-research.bin' not in package.namelist()
        for name in SCRIPTS:
            assert package.read('audio_model/' + name) == (ROOT / 'extension/audio_model' / name).read_bytes()
        for name in VENDOR_FILES | {'essentia-csp.js', 'bundle.json', 'runtime.json'}:
            assert 'audio_model/vendor/' + name in package.namelist()
        bundle = json.loads(package.read('audio_model/vendor/bundle.json'))
        assert bundle['purpose'] == 'tuneconsole_audio'
        assert 'mood_heads' not in bundle
        assert {row['path'] for row in bundle['files']} == VENDOR_FILES
        assert bundle['total_bytes'] == sum(row['bytes'] for row in bundle['files'])
        vendor_files = {name.removeprefix('audio_model/vendor/') for name in package.namelist()
                        if name.startswith('audio_model/vendor/') and not name.endswith('/')}
        assert vendor_files == VENDOR_FILES | {'essentia-csp.js', 'bundle.json', 'runtime.json'}
        package.extractall(tmp_path / "unpacked")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {pathToFileURL} = require('node:url');
const root = process.argv[1];
const calls = [], events = [];
const event = () => ({addListener(fn) { events.push(fn); }});
const chrome = {
  storage: {local: {get:async()=>({}),set:async()=>{}}},
  runtime: {onMessage:event(), onStartup:event(), onInstalled:event(),
    getManifest: () => JSON.parse(fs.readFileSync(path.join(root, 'manifest.json'), 'utf8')),
    getURL: name => pathToFileURL(path.join(root, name)).href},
  tabs: {query:async () => [{id:7,url:'https://music.youtube.com/'}],
         sendMessage:async () => ({ok:true,receiverRevision:10,mainVersion:4,mainRevision:10,mainAgeMs:0}),
         onRemoved:event(), onUpdated:event()},
  alarms: {create() {}, onAlarm:event()},
  scripting: {executeScript:async call => {
    calls.push(call);
    return [{result:{ok:true,playback_synced:true}}];
  }},
};
class Socket { static OPEN = 1; static CLOSED = 3; constructor() { this.readyState=0; } }
const {radio, sensors, audioCapture, audioCollection} = require('./tests/extension_worker.cjs').loadWorker({chrome, WebSocket:Socket,
  URL, console, structuredClone, setTimeout() {}, clearTimeout() {}, fetch: async url => ({
    ok: true, json: async () => JSON.parse(fs.readFileSync(new URL(url), 'utf8')),
  })}, root);
(async () => {
  const result = await radio.update({playlist:'PL_fixture',videoIds:['first','next'],refresh:1,id:42});
  assert.equal(result.playback_synced,true);
  assert(calls.some(call => call.files?.includes('music_setup.js')),
    'setup must reach an already-open tab without a backend connection or install event');
  const radioCalls = calls.filter(call => !call.files?.includes('music_setup.js'));
  assert.deepEqual([...radioCalls[0].files],['radio_session.js']);
  assert.equal(radioCalls[0].world,'MAIN');
  assert.equal(radioCalls[1].target.tabId,7);
  assert.deepEqual(JSON.parse(JSON.stringify(radioCalls[1].args)),
    [{playlist:'PL_fixture',videoIds:['first','next'],refresh:true,removedCurrent:null,
      advanceFrom:null,seedPlayback:null,skipFrom:null}]);
  const guards = {advanceFrom:{videoId:'first',playbackId:'advance'},
    seedPlayback:{videoId:'first',playbackId:'seed'},
    skipFrom:{videoId:'first',playbackId:'skip'}};
  await radio.update({playlist:'PL_fixture',videoIds:['first','next'],...guards,id:43});
  assert.deepEqual(JSON.parse(JSON.stringify(calls.at(-1).args)),
    [{playlist:'PL_fixture',videoIds:['first','next'],refresh:false,removedCurrent:null,...guards}]);
  assert.equal((await sensors.probe()).healthy,true,
    'the packaged bootstrap must accept its own sensor revisions');
  assert.equal((await sensors.ping(7,true,{nativeRating:true})).ok,true);
  const replies = [];
  await audioCollection.loaded;
  assert.equal(audioCollection.connect({name:'tc-audio-collection',
    sender:{url:'http://127.0.0.1:8765/',frameId:0},
    onMessage:event(),onDisconnect:event(),postMessage:data=>replies.push(data),
    disconnect(){throw Error('The production collection port must be accepted');}}),true);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(replies[0]?.type,'ready','packaged models must enable automatic sampling');
  assert.equal(replies[0].protocol,1,'collection ports observe the extension-owned scheduler');
  assert.equal(replies[0].extension_version,
    JSON.parse(fs.readFileSync(path.join(root, 'manifest.json'), 'utf8')).version);
  assert.notEqual(replies[0].extension_version,'0.1.23',
    'the legacy preview and extension-owned collection must have distinct store versions');
  assert.equal(await audioCapture.hasCollectionModel(),true);
})().catch(error => { console.error(error); process.exitCode=1; });
"""
    result = subprocess.run([node, "-e", script, str(tmp_path / "unpacked")], cwd=ROOT,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('failure', ['missing_models', 'missing_musicnn_metadata', 'corrupt_weights',
                                    'corrupt_runtime', 'incomplete_manifest', 'missing_worker'])
def test_store_build_rejects_incomplete_audio_without_replacing_previous_zip(tmp_path, failure):
    package_source(tmp_path)
    model = tmp_path / 'extension/audio_model'
    if failure == 'missing_models':
        shutil.rmtree(model / 'vendor')
    elif failure == 'missing_musicnn_metadata':
        (model / 'vendor/musicnn/metadata.json').unlink()
    elif failure == 'corrupt_weights':
        (model / 'vendor/musicnn/group1-shard1of1.bin').write_bytes(b'corrupt')
    elif failure == 'corrupt_runtime':
        (model / 'vendor/essentia-csp.js').write_bytes(b'corrupt')
    elif failure == 'missing_worker':
        (model / 'runtime_loader.js').unlink()
    else:
        manifest = model / 'vendor/bundle.json'
        data = json.loads(manifest.read_text())
        data['files'] = [row for row in data['files'] if row['path'] != 'musicnn/model.json']
        manifest.write_text(json.dumps(data))
    version = json.loads((tmp_path / 'extension/manifest.json').read_text())['version']
    archive = tmp_path / f'dist/tuneconsole-extension-{version}.zip'
    archive.parent.mkdir()
    archive.write_bytes(b'previous verified build')
    result = subprocess.run(['bash', str(tmp_path / 'scripts/build-extension.sh')],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode != 0
    assert 'Cannot package audio models' in result.stderr
    assert archive.read_bytes() == b'previous verified build'
