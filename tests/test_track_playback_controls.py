"""Track controls have the same behavior whichever source supplies the audio."""
from pathlib import Path
import shutil
import subprocess

import pytest


def run_node(script, *arguments):
    if not (node := shutil.which('node')):
        pytest.skip('Node.js is required to exercise playback controls')
    result = subprocess.run([node, '-e', script, *arguments], cwd=Path(__file__).parents[1],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


def test_shared_player_confirms_the_recording_across_a_source_change():
    run_node(r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const callbacks = {}, sent = [];
let state = {entry:{source:'youtube', videoId:'verified-alternative', recordingId:42}, paused:false};
class Socket {
  static OPEN = 1;
  readyState = 1;
  addEventListener(name, fn) { callbacks[name] = fn; }
  send(value) { sent.push(JSON.parse(value)); }
}
const window = new EventTarget();
window.playbackController = {state:() => state, play:async () => {}};
const context = vm.createContext({window, document:new EventTarget(), WebSocket:Socket,
  location:new URL('http://127.0.0.1/'), setTimeout, clearTimeout, console});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/music-client-player.js','utf8'), context);
const command = {id:'choice', entries:[{source:'local', mediaUrl:'/local-audio/original', recordingId:42}]};
(async () => {
  await callbacks.message({data:JSON.stringify(command)});
  assert.equal(sent.at(-1).status,'playing');
  assert.equal(sent.at(-1).video_id,'verified-alternative');
  state = {...state, paused:true};
  await callbacks.message({data:JSON.stringify(command)});
  assert.equal(sent.at(-1).status,'unavailable');
  state = {entry:{...state.entry, recordingId:43}, paused:false};
  await callbacks.message({data:JSON.stringify(command)});
  assert.equal(sent.at(-1).status,'unavailable');
})().catch(error => {console.error(error);process.exitCode=1;});
""")


@pytest.mark.parametrize('storage', ['local', 'youtube'])
def test_queue_rating_updates_the_recording_and_advances_once(storage):
    run_node(r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const storage = process.argv[1], requests = [], events = [], commands = [];
const window = Object.assign(new EventTarget(), {
  dispatchEvent: e => events.push(e), playbackStatus: {refresh() {}, progress: () => null},
  playbackController: {command: action => commands.push(action)}});
const context = vm.createContext({window, location: new URL('http://localhost/'), URL,
  crypto:require('node:crypto').webcrypto,
  URLSearchParams, AbortSignal, CustomEvent, console, document: {querySelector: () => null},
  fetch: async (url, options) => { requests.push({url, options}); return {ok:true,json:async () => ({ok:true})}; }});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/rating-actions.js','utf8'), context);
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/player-card.js','utf8'), context);
const dock = vm.runInContext('playerStatus()', context);
const entry = {source:storage, recordingId:42, title:'Song', artist:'Artist', listeningChoice:'search:chosen',
  ...(storage === 'local' ? {mediaUrl:'/local-audio/one'} : {videoId:'youtube-video'})};
window.playbackController.state = () => ({entry:dock.mixedEntry || entry});
dock.confirmedRatings['recording:42'] = 'INDIFFERENT';
// The initial rating was already read. Progress and repeated state events must not reset it.
dock.mixedEntry = entry;
window.playbackStatus.snapshot = {connected:true, now_playing:{video_id:'youtube-video',
  recording_id:42, likeStatus:'INDIFFERENT', paused:false}};
dock.applyQueue({entry, paused:false});
(async () => {
  await dock.rate('like');
  assert.equal(requests.length,1);
  assert.equal(requests[0].url,'/track/recording/42/rating');
  assert.equal(requests[0].options.body.get('status'),'LIKE');
  assert.equal(requests[0].options.body.get('advance'),'false');
  assert.equal(requests[0].options.body.get('listening_choice'),'search:chosen');
  assert.equal(dock.nowPlaying.likeStatus,'LIKE');
  assert.equal(events.at(-1).detail.recordingId,42);
  dock.applyQueue({entry, paused:false});
  assert.equal(dock.nowPlaying.likeStatus,'LIKE');
  assert.deepEqual(commands,[]);
  await dock.rate('dislike');
  assert.equal(requests[1].options.body.get('status'),'DISLIKE');
  assert.deepEqual(commands,['next']);
  assert.equal(dock.skipping,false);
  // An old response must not advance a song selected in the meantime.
  dock.skipping = false;
  dock.mixedEntry = entry;
  dock.nowPlaying.likeStatus = 'INDIFFERENT';
  const rating = dock.rate('dislike');
  dock.mixedEntry = {...entry, recordingId:43};
  await rating;
  assert.deepEqual(commands,['next']);
})().catch(error => {console.error(error);process.exitCode=1;});
""", storage)


@pytest.mark.parametrize('scenario', ['paused', 'playing', 'changed', 'changed_during_seek'])
def test_cloud_seek_keeps_playback_state_and_checks_current_identity(scenario):
    run_node(r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const scenario = process.argv[1], handlers = {}, runtime = {}, messages = [];
let videoId = scenario === 'changed' ? 'other' : 'song', position = 10;
const video = {paused:scenario !== 'playing', duration:200, seeking:false,
  get currentTime() {return position;}, set currentTime(value) {
    position = value;
    if (scenario === 'changed_during_seek') videoId='other';
  }};
const window = {addEventListener: (name, fn) => {handlers[name]=fn;},
  postMessage: msg => {
    if (!msg.__tcSensorProbe) return;
    queueMicrotask(() => handlers.message({source:window,data:{__tcSensorVersion:4,
      __tcSensorRevision:8,__tcSensorProbeId:msg.__tcSensorProbe.id,
      __tcNow:{videoId, paused:video.paused, playlist:'PL', brandId:'brand',
        queueItem:{videoId, index:3}}}}));
  }};
const document = {addEventListener() {}, querySelector: query => query === 'video' ? video : null};
vm.runInNewContext(fs.readFileSync('extension/content.js','utf8'), {
  window, document, performance, URL, Date, Intl, console,
  location:new URL('https://music.youtube.com/watch?v=song'),
  chrome:{runtime:{onMessage:{addListener: fn => {runtime.receive=fn;}},
    sendMessage: msg => {messages.push(msg);return Promise.resolve();}}},
  setTimeout,clearTimeout,setInterval:()=>0,
});
(async () => {
  const result = await new Promise(resolve => runtime.receive({type:'player-control',action:'seek',
    videoId:'song',playlist:'PL',queueIndex:3,position:45}, {}, resolve));
  assert.equal(result.ok,['paused','playing'].includes(scenario));
  assert.equal(video.paused,scenario !== 'playing','seek does not play or pause');
  if (scenario === 'changed') assert.equal(position,10,'a stale control does not seek a different song');
  if (result.ok) assert.equal(result.position,45);
})().catch(error => {console.error(error);process.exitCode=1;});
""", scenario)
