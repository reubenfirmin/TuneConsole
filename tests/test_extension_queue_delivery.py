"""Queue attachment survives a loading document without replaying old intent."""
import shutil
import subprocess

import pytest


@pytest.mark.parametrize('scenario', ['closed_tab', 'loading_document', 'navigated', 'superseded'])
def test_latest_queue_delivery_retries_without_replaying(scenario):
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required to exercise extension delivery')
    script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const scenario = process.argv[1];
let timer, attempts = 0, ready = false, release;
const applied = [], pageErrors = [];
const context = vm.createContext({
  setTimeout: callback => { timer = callback; return callback; },
  clearTimeout: () => { timer = null; },
  chrome: {scripting: {executeScript: async options => {
    if (scenario === 'loading_document' && !ready) throw Error('Document is loading');
    if (scenario === 'navigated' && options.args) {
      // Navigation replaced the page after script installation. Execute the
      // actual injected callback, including any exception visible to Music.
      const window = ready ? {__tcRadioSession: {update(frame) {
        applied.push(frame);
        return {ok: true, playback_synced: true};
      }}} : {};
      try {
        return [{result: vm.runInNewContext('(' + options.func + ')(frame)', {window, frame: options.args[0]})}];
      } catch (error) {
        pageErrors.push(error.message);
        return [{}];
      }
    }
    if (options.args) applied.push(options.args[0]);
    return [{result: {ok: true, playback_synced: true}}];
  }}},
});
vm.runInContext(fs.readFileSync('extension/worker/intents.js', 'utf8'), context);
vm.runInContext(fs.readFileSync('extension/worker/radio.js', 'utf8'), context);
const session = vm.runInContext('createRadioSession', context)({pickTab: () => {
  attempts++;
  if (scenario === 'superseded' && attempts === 1) return new Promise(resolve => { release = resolve; });
  return scenario === 'closed_tab' && !ready ? null : {id: 1};
}});
const first = {playlist: 'one', videoIds: ['first', 'second'], refresh: true,
  seedPlayback: {videoId: 'first', playbackId: 'a'.repeat(32)}};
(async () => {
  if (scenario === 'superseded') {
    const pending = session.update(first);
    await session.update({...first, playlist: 'new', videoIds: ['new-first', 'new-second']});
    release({id: 1});
    await pending;
    assert.equal(applied.length, 1);
    assert.equal(applied[0].playlist, 'new');
  } else {
    const initial = await session.update(first);
    assert.deepEqual(pageErrors, []);
    assert.equal(initial.ok, false);
    assert.equal(applied.length, 0);
    assert.equal(typeof timer, 'function');
    ready = true;
    const retry = timer; timer = null;
    retry();
    await new Promise(setImmediate);
    assert.equal(attempts, 2);
    assert.equal(applied.length, 1);
    assert.deepEqual(Array.from(applied[0].videoIds), ['first', 'second']);
    assert.equal(applied[0].seedPlayback.playbackId, first.seedPlayback.playbackId);
    assert.equal(timer, null);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([node, '-e', script, scenario], text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('endpoint_playlist', ['omitted', 'null', 'empty'])
def test_one_way_queue_build_append_and_replacement_preserve_bare_seed(endpoint_playlist):
    """Run the real worker and MAIN companion without an application receiver."""
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required to exercise extension delivery')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const endpointPlaylist = process.argv[1], saved = {}, sends = [], commands = [];
const token = 'a'.repeat(32), video = {paused:false,currentTime:30,duration:180};
let playlist = '', nativeIds = ['seed'], providerIds = [];
const watch = {videoId:'seed',index:0,startTimeSeconds:17};
if(endpointPlaylist==='null')watch.playlistId=null;
if(endpointPlaylist==='empty')watch.playlistId='';
const app = {polymerController:{
  getState:()=>({playerPage:{playerPageWatchNextResponse:{currentVideoEndpoint:{watchEndpoint:watch}}}}),
  handleQueueUpdateCommand(command) {
    commands.push(JSON.parse(JSON.stringify(command)));
    playlist=command.queueUpdateCommand.fetchContentsCommand.watchEndpoint.playlistId;
    watch.playlistId=playlist;
    nativeIds=[...providerIds];
  },
}};
const api = {getVideoData:()=>({video_id:'seed'}),getPlaylistId:()=>playlist};
const queue = {queue:{store:{store:{getState:()=>({queue:{selectedItemIndex:0,items:nativeIds.map(
  (videoId,index)=>({playlistPanelVideoRenderer:{videoId,navigationEndpoint:{watchEndpoint:{
    videoId,playlistId:playlist,index}}}}))}})}}}};
const main = vm.createContext({URL,URLSearchParams,AbortController,HTMLElement:class{},
  window:{addEventListener(){},performance:{getEntriesByType:()=>[{name:
    'https://music.youtube.com/watch?v=seed&tcPlayback='+token}]}},
  location:{href:'https://music.youtube.com/watch?v=seed',origin:'https://music.youtube.com'},
  document:{addEventListener(){},querySelectorAll:()=>[],querySelector:selector=>({
    'ytmusic-app':app,'ytmusic-player-queue':queue,'#movie_player':api,video,
  }[selector]||null)},
});
const chrome={storage:{local:{get:async key=>({[key]:saved[key]}),set:async state=>Object.assign(saved,state)}},
  scripting:{executeScript:async options=>{
    if(options.files) {
      vm.runInContext(fs.readFileSync('extension/radio_session.js','utf8'),main);
      return [];
    }
    return [{result:main.window.__tcRadioSession.update(options.args[0])}];
  }}};
const worker=vm.createContext({chrome,console,setTimeout,clearTimeout});
for(const name of ['intents','radio'])
  vm.runInContext(fs.readFileSync(`extension/worker/${name}.js`,'utf8'),worker);
const radio=vm.runInContext('createRadioSession',worker)({pickTab:async()=>({id:7}),
  send:frame=>sends.push(frame)});
(async()=>{
  for(const ids of [['seed','next','after'],['seed','next','after','appended'],
      ['seed','replacement','last']]) {
    providerIds=ids;
    await radio.update({playlist:'PL_SAVED',videoIds:ids,refresh:true,
      seedPlayback:{videoId:'seed',playbackId:token}});
    assert.deepEqual(nativeIds,ids,'build, append and replacement must change Music\'s queue');
    assert.equal(saved['radio-intent'],null,'native completion is consumed privately');
    assert.equal(video.currentTime,30);assert.equal(video.paused,false);
    assert.equal(api.getVideoData().video_id,'seed');
  }
  assert.equal(commands.length,3);
  for(const command of commands) {
    const anchor=command.queueUpdateCommand.fetchContentsCommand.watchEndpoint;
    assert.equal(anchor.videoId,'seed');assert.equal(anchor.playlistId,'PL_SAVED');
    assert.equal(anchor.index,undefined);assert.equal(anchor.startTimeSeconds,undefined);
  }
  assert.equal(sends.length,0,'the app must receive no queue receipt or snapshot');
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
    result = subprocess.run([node, '-e', script, endpoint_playlist], text=True,
                            capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('blocker', ['closed_tab', 'loading_document', 'superseded', 'endpoint_conflict'])
def test_forced_refresh_survives_transient_blockers_until_requested(blocker):
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required to exercise extension delivery')
    script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const blocker = process.argv[1];
let timer, ready = false, releaseTab, pickCount = 0;
const applied = [];
const context = vm.createContext({
  setTimeout: callback => { timer = callback; return callback; },
  clearTimeout: () => { timer = null; },
  chrome: {scripting: {executeScript: async options => {
    if (blocker === 'loading_document' && !ready) throw Error('Document is loading');
    if (!options.args) return [];
    const arg = options.args[0];
    applied.push(arg);
    if (blocker === 'endpoint_conflict' && !ready) {
      return [{result: {ok: true, playback_synced: false, refresh: 'waiting for current playback endpoint'}}];
    }
    return [{result: {ok: true, playback_synced: false, refresh: 'requested'}}];
  }}},
});
vm.runInContext(fs.readFileSync('extension/worker/intents.js', 'utf8'), context);
vm.runInContext(fs.readFileSync('extension/worker/radio.js', 'utf8'), context);
const session = vm.runInContext('createRadioSession', context)({pickTab: () => {
  pickCount++;
  if (blocker === 'superseded' && pickCount === 1) return new Promise(resolve => { releaseTab = resolve; });
  if (blocker === 'closed_tab' && !ready) return null;
  return {id: 7};
}});
const frame = {playlist: 'PL_FORCE', videoIds: ['a', 'b'], refresh: true};
(async () => {
  await session.stage(frame);
  if (blocker === 'superseded') {
    const first = session.reconciled('PL_FORCE');
    await session.update({...frame, videoIds: ['a', 'b', 'c']});
    releaseTab({id: 7});
    await first;
    assert.equal(applied.length, 1);
    assert.deepEqual(Array.from(applied[0].videoIds), ['a', 'b', 'c']);
    assert.equal(applied[0].forceRefresh, true, 'superseding frame for same playlist must keep forceRefresh');
  } else {
    await session.reconciled('PL_FORCE');
    assert.equal(typeof timer, 'function', 'retry must be scheduled after transient blocker');
    ready = true;
    const retry = timer; timer = null;
    retry();
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    const last = applied[applied.length - 1];
    assert(last, 'update must reach radio_session once blocker clears');
    assert.equal(last.forceRefresh, true, 'forceRefresh must remain latched until refresh is requested');
    // Subsequent unforced retry after refresh === 'requested' must clear forceRefresh back to false.
    const nextRetry = timer; timer = null;
    nextRetry();
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    assert.equal(applied[applied.length - 1].forceRefresh, false, 'forceRefresh clears once requested');
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([node, '-e', script, blocker], text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
