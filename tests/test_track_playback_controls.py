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
  fetch: async (url, options) => { requests.push({url, options});
    return {ok:true,json:async () => ({ok:true,status:options.body.get('status')})}; }});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/rating-actions.js','utf8'), context);
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/player-card.js','utf8'), context);
const dock = vm.runInContext('playerStatus()', context);
const entry = {source:storage, recordingId:42, title:'Song', artist:'Artist', listeningChoice:'search:chosen',
  ...(storage === 'local' ? {mediaUrl:'/local-audio/one'} : {videoId:'youtube-video'})};
window.playbackController.state = () => ({entry:dock.mixedEntry || entry});
window.tcRatings.observe({recordingId:42}, 'INDIFFERENT');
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
  // Dislike advances immediately on click and never advances a second time when the rating response settles.
  dock.skipping = false;
  dock.mixedEntry = entry;
  dock.nowPlaying.likeStatus = 'INDIFFERENT';
  const rating = dock.rate('dislike');
  assert.deepEqual(commands,['next','next']);
  dock.mixedEntry = {...entry, recordingId:43};
  await rating;
  assert.deepEqual(commands,['next','next']);
})().catch(error => {console.error(error);process.exitCode=1;});
""", storage)


@pytest.mark.parametrize('scenario', ['paused', 'playing', 'changed', 'lagging_queue_item',
                                      'binding_conflict', 'wrong_queue_index',
                                      'duplicate', 'wrong_account', 'unknown_account'])
def test_cloud_seek_keeps_playback_state_and_checks_current_identity(scenario):
    run_node(r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const scenario = process.argv[1], handlers = {}, runtime = {}, messages = [];
let videoId = scenario === 'changed' ? 'other' : 'song', position = 10, seeks = 0, probes = 0;
const video = {paused:scenario !== 'playing', duration:200, seeking:false,
  get currentTime() {return position;}, set currentTime(value) {
    seeks++;position = value;
  }};
const window = {addEventListener: (name, fn) => {handlers[name]=fn;},
  postMessage: msg => {
    if (!msg.__tcSensorProbe) return;
    probes++;
    queueMicrotask(() => handlers.message({source:window,origin:'https://music.youtube.com',data:{__tcSensorVersion:4,
      __tcSensorRevision:8,__tcSensorProbeId:msg.__tcSensorProbe.id,
      __tcNow:{videoId, paused:video.paused, playlist:'PL', brandKnown:scenario!=='unknown_account',
        brandId:scenario==='wrong_account'?'other':'brand',
        bindingConflict:scenario==='binding_conflict',
        queueItem:scenario==='lagging_queue_item'?undefined:{videoId, index:scenario==='wrong_queue_index'?1:3}}}}));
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
  const command={type:'player-control',action:'seek',confirm:true,intentId:'retained-seek',
    videoId:'song',brandId:'brand',playlist:'PL',queueIndex:3,position:45};
  const result = await new Promise(resolve => runtime.receive(command, {}, resolve));
  const accepted = ['paused','playing','duplicate','lagging_queue_item','binding_conflict'].includes(scenario);
  assert.equal(result.ok, accepted);
  assert.equal(video.paused,scenario !== 'playing','seek does not play or pause');
  if (!accepted)
    assert.equal(position,10,'a stale or unbound control does not seek another output');
  if (result.ok) {
    assert.equal(result.position,45);
    assert.equal(probes,1,'seek must settle immediately without a 2s polling loop');
  }
  if(scenario==='duplicate') {
    position=55;
    const duplicate=await new Promise(resolve=>runtime.receive(command,{},resolve));
    assert.equal(duplicate.ok,true);
    assert.equal(seeks,1,'retry after a lost response must not seek twice');
    assert.equal(position,55,'playback can progress while a seek response is recovered');
  }
})().catch(error => {console.error(error);process.exitCode=1;});
""", scenario)


@pytest.mark.parametrize('scenario', [
    'play_silent_drm_no_meter', 'play_binding_conflict', 'play_lagging_queue_item',
    'play_direct_fallback_when_button_missing', 'pause_direct_fallback_when_button_missing',
    'play_wrong_song_rejected', 'play_wrong_queue_index_rejected',
])
def test_cloud_play_pause_enforces_directly_without_webaudio_metering(scenario):
    run_node(r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const scenario = process.argv[1], handlers = {}, runtime = {}, messages = [];
let buttonClicks = 0, directPlays = 0, directPauses = 0;
const isPause = scenario.startsWith('pause_');
const video = {
  paused: !isPause,
  ended: false,
  seeking: false,
  readyState: 1,
  currentTime: 0,
  duration: 200,
  mediaKeys: {drm: true},
  captureStream() { throw Error('WebAudio metering must never be called'); },
  play() { directPlays++; video.paused = false; return Promise.resolve(); },
  pause() { directPauses++; video.paused = true; },
};
const buttonAvailable = !scenario.endsWith('when_button_missing');
const playPauseButton = {
  disabled: false,
  getAttribute: () => null,
  querySelector: () => null,
  click() { buttonClicks++; video.paused = !video.paused; },
};
const window = {
  addEventListener: (name, fn) => { handlers[name] = fn; },
  postMessage: msg => {
    if (!msg.__tcSensorProbe) return;
    queueMicrotask(() => handlers.message({source: window, origin: 'https://music.youtube.com', data: {
      __tcSensorVersion: 4, __tcSensorRevision: 30, __tcSensorProbeId: msg.__tcSensorProbe.id,
      __tcNow: {
        videoId: scenario === 'play_wrong_song_rejected' ? 'other' : 'song',
        paused: video.paused, playlist: 'PL', brandKnown: true, brandId: 'brand',
        bindingConflict: scenario === 'play_binding_conflict',
        queueItem: scenario === 'play_lagging_queue_item' ? undefined
          : {videoId: 'song', index: scenario === 'play_wrong_queue_index_rejected' ? 1 : 3},
      },
    }}));
  },
};
const document = {
  addEventListener() {},
  removeEventListener() {},
  querySelector: query => query === 'video' ? video
    : query === 'ytmusic-player-bar #play-pause-button' && buttonAvailable ? playPauseButton : null,
};
vm.runInNewContext(fs.readFileSync('extension/content.js', 'utf8'), {
  window, document, performance, URL, Date, Intl, console,
  location: new URL('https://music.youtube.com/watch?v=song'),
  chrome: {runtime: {
    onMessage: {addListener: fn => { runtime.receive = fn; }},
    sendMessage: msg => { messages.push(msg); return Promise.resolve(); },
  }},
  setTimeout, clearTimeout, setInterval: () => 0,
});
(async () => {
  const result = await new Promise(resolve => runtime.receive({
    type: 'player-control', action: isPause ? 'pause' : 'play', confirm: true,
    videoId: 'song', brandId: 'brand', playlist: 'PL', queueIndex: 3,
  }, {}, resolve));
  const accepted = !scenario.endsWith('_rejected');
  assert.equal(result.ok, accepted);
  assert.equal(messages.some(m => m.type === 'native-playback-output'), false,
    'must not perform WebAudio/output handshake');
  if (accepted) {
    assert.equal(video.paused, isPause);
    assert.equal(buttonClicks, buttonAvailable ? 1 : 0);
    assert.equal(directPlays, !buttonAvailable && !isPause ? 1 : 0);
    assert.equal(directPauses, !buttonAvailable && isPause ? 1 : 0);
  } else {
    assert.equal(buttonClicks, 0);
    assert.equal(directPlays, 0);
    assert.equal(directPauses, 0);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
""", scenario)
