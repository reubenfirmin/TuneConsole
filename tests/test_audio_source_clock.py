"""Sampling targets follow the song clock even when native media spans songs."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_local_curve_distinguishes_late_delivery_from_missing_audio():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for source-clock checks')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
async function check(skipped) {
  const stats = {}, levels = [], window = new EventTarget();
  const media = Object.assign(new EventTarget(), {
    currentTime: 0, duration: 2, readyState: 4, playbackRate: 1, volume: 1,
    getAttribute() { return this.src; },
    play() { this.dispatchEvent(new Event('play')); },
    captureStream() { return {getAudioTracks: () => [{stats}], getTracks: () => []}; }
  });
  window.playbackStatus = {sendLocalLevels(id, play, count, rows) { levels.push(...rows); }};
  let deliver;
  class MediaStreamTrackProcessor {
    readable = {getReader: () => ({
      read() { return new Promise(resolve => {deliver = resolve}); }, async cancel() {}
    })};
  }
  vm.runInNewContext(fs.readFileSync('src/yt_playlist/web/static/playback-sources.js', 'utf8'), {
    window, document: {body: {appendChild: el => el}, createElement: () => media},
    MediaStreamTrackProcessor, performance, setTimeout, clearTimeout
  });
  const source = window.playbackSources.localSource(() => {});
  await source.start({mediaUrl: '/local-audio/test'}, () => {}, null, () => {});
  // Three blocks of output latency. The first callbacks arrive in a burst,
  // and the clock is late by one block on the first full buffer boundary.
  for (let block = skipped; block < 48; block++) {
    media.currentTime = Math.max(.02, (block - 3) * .032) + (block === 6 ? .032 : 0);
    Object.assign(stats, {deliveredFrames: (block - skipped + 1) * 32,
      latency: 96, minimumLatency: skipped ? 96 : 0});
    deliver({value: {sampleRate: 1000, numberOfFrames: 32, numberOfChannels: 2,
      copyTo(arr, {planeIndex, frameOffset, frameCount}) {
        for (let i = 0; i < frameCount; i++) {
          const sample = block * 32 + frameOffset + i;
          arr[i] = sample % 1000 < 500 ? (planeIndex ? .5 : .25) : 0;
        }
      }, close() {}}});
    await new Promise(resolve => setImmediate(resolve));
  }
  media.dispatchEvent(new Event('pause'));
  assert.deepEqual(JSON.parse(JSON.stringify(levels.slice(0, 3))),
    [[0, .15625, .5], [1, 0, 0], [2, .15625, .5]]);
}
check(0).then(() => check(2));
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_curve_recovers_a_blocked_reader_on_verified_song_progress():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for source-clock checks')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const window = new EventTarget(), sent = [], tracks = [];
const media = Object.assign(new EventTarget(), {
  currentTime: 1234, currentSrc: 'audio', paused: false, readyState: 4, volume: 1, playbackRate: 1,
  captureStream() {
    const track = Object.assign(new EventTarget(), {
      stop() { this.stopped = true; }, getSettings() { return {sampleRate: 48000}; }
    });
    tracks.push(track);
    return Object.assign(new EventTarget(), {getVideoTracks: () => [],
      getAudioTracks: () => [track], getTracks: () => [track]});
  }
});
const location = {origin: 'https://music.youtube.com'};
let connect;
const chrome = {runtime: {id: 'test', onConnect: {addListener(fn){connect = fn}, removeListener(){}},
  async sendMessage(msg) { sent.push(msg); }}};
let deliver;
class MediaStreamTrackProcessor {
  readable = {getReader: () => ({
    read() { return new Promise(resolve => {deliver = resolve}); },
    async cancel() {}
  })};
}
vm.runInNewContext(fs.readFileSync('extension/audio_capture.js', 'utf8'), {
  window, document: {querySelector: () => media, querySelectorAll: () => [media]},
  location, chrome, MediaStreamTrackProcessor, performance, navigator: {},
  MediaStream: class {}, MediaRecorder: class {
    static isTypeSupported() { return true; }
    start() { this.state = 'recording'; }
    stop() { this.state = 'inactive'; }
  },
  setInterval, clearInterval, setTimeout, clearTimeout
});
function excerpt() {
  let disconnect, receive;
  connect({name: 'tc-audio-preview-capture', sender: {id: 'test'},
    onDisconnect: {addListener(fn){disconnect = fn}},
    onMessage: {addListener(fn){receive = fn}},
    postMessage(msg){assert.ok(!msg.error, msg.error)}});
  receive({type: 'capture', id: 'excerpt', video_id: 'song'});
  return disconnect;
}
// No timeupdate notifications, as in a background tab. The ordinary player
// report carries an independent, verified per-song clock.
async function report(position, amplitude = .5) {
  media.currentTime = 1234 + position;
  const now = {position, videoId: 'song', durationVideoId: 'song', duration: 521,
    listeningId: 'replay', videoVerified: true, outputReady: true};
  window.dispatchEvent(Object.assign(new Event('message'), {source: window, origin: location.origin,
    data: {__tcSensorVersion: 4, __tcSensorRevision: 11, __tcNow: now}}));
  if (amplitude != null) deliver({value: {numberOfChannels: 1, sampleRate: 16, numberOfFrames: position < .5 ? 4 : 8,
    copyTo(arr) {arr.fill(amplitude)}, close(){}}});
  await new Promise(resolve => setImmediate(resolve));
}
(async () => {
  try {
    await report(0, 0);
    await report(.25, 1);
    assert.equal(sent.length, 0);
    await report(.5);
    assert.equal(sent.length, 1);
    await report(1, .25);
    await report(1.5, 0);
    assert.equal(sent.length, 3);
    await report(2);
    assert.deepEqual(JSON.parse(JSON.stringify(sent.map(msg => msg.levels))),
      [[[0, .5, 1]], [[1, .25, .5]], [[2, .0625, .25]], [[3, 0, 0]]]);
    await report(108);
    await report(110, null);
    await report(112);
    assert.equal(tracks.length, 3);
    assert.ok(tracks[0].stopped);
    for (let t = 112.5; t < 521; t += .5) await report(t);
    media.dispatchEvent(new Event('ended'));
    assert.deepEqual(sent.map(msg => msg.levels[0][0]), [0, 1, 2, 3, 4, 216,
      ...Array.from({length: 818}, (_, i) => i + 224)]);
    assert.ok(sent.every(msg => msg.bucketCount === 1042 && msg.playId === 'replay'));
    // A Vibe excerpt can start before the first verified meter reading.
    // Restarting the meter must leave that recording intact.
    const disconnect = excerpt();
    const shared = tracks.at(-1);
    await report(0);
    assert.equal(tracks.length, 4);
    media.dispatchEvent(new Event('error'));
    assert.ok(!shared.stopped);
    await report(.5);
    assert.equal(tracks.length, 4);
    disconnect();
    assert.ok(!shared.stopped);
    media.dispatchEvent(new Event('pause'));
    assert.ok(shared.stopped);
  } finally { window.__tcAudioCapture.stop(); }
  assert.ok(tracks.every(track => track.stopped));
})();
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_source_waits_for_song_clock_and_rejects_stale_or_changed_sources():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for source-clock checks')
    script = r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('extension/audio_capture.js','utf8');
const event=()=>({listeners:[],addListener(fn){this.listeners.push(fn)},removeListener(fn){
  this.listeners=this.listeners.filter(value=>value!==fn)}});
function fixture() {
  let now=0,captures=0,next=1,oldStopped=0;
  const timers=new Map(),listeners=new Map();
  const media={currentTime:1692,currentSrc:'stream',srcObject:null,paused:false,
    ended:false,readyState:4,isConnected:true,playbackRate:1,
    captureStream(){captures++;throw Error('Reached native capture')}};
  const elements=[media];
  const window={__tcBridgeLoaded:{},
    __tcAudioCapture:{revision:5,stop(){oldStopped++}},
    addEventListener(type,fn){listeners.set(type,fn)},removeEventListener(type){listeners.delete(type)}};
  const chrome={runtime:{id:'extension',onConnect:event()}};
  const context=vm.createContext({window,chrome,location:{origin:'https://music.youtube.com'},
    document:{querySelectorAll:()=>elements},Date:class extends Date{static now(){return now}},
    MediaRecorder:class {static isTypeSupported(){return true}},
    setInterval(fn){const id=next++;timers.set(id,fn);return id},clearInterval(id){timers.delete(id)}});
  vm.runInContext(source,context);
  assert.equal(oldStopped,1,'on-demand injection upgrades the old capture controller');
  assert.equal(window.__tcAudioCapture.revision,12);
  vm.runInContext(source,context);
  assert.equal(chrome.runtime.onConnect.listeners.length,1,'same-revision reinjection is idempotent');
  const port={name:'tc-audio-preview-capture',sender:{id:'extension'},onMessage:event(),
    onDisconnect:event(),sent:[],postMessage(data){this.sent.push(data)}};
  chrome.runtime.onConnect.listeners[0](port);
  return {media,elements,port,get captures(){return captures},
    status(position,videoId='song') {listeners.get('message')({source:window,origin:'https://music.youtube.com',data:{
      __tcSensorVersion:4,__tcSensorRevision:11,__tcNow:{videoId,position,paused:false}}})},
    start(){port.onMessage.listeners[0]({type:'capture',id:'check',video_id:'song',not_before:30},port)},
    tick(ms,delta=ms/1000){now+=ms;media.currentTime+=delta;
      for(const fn of [...timers.values()])fn()},
    running(){return window.__tcAudioCapture.inspect().running},
    close(){window.__tcAudioCapture.stop();
      assert.equal(window.__tcAudioCapture,undefined);
      assert.equal(chrome.runtime.onConnect.listeners.length,0);
      assert.equal(timers.size,0)}};
}
const offset=fixture();offset.media.currentTime+=29;offset.status(29);offset.start();
assert.equal(offset.captures,0,'raw media at 1721 seconds must not satisfy a 30-second song target');
offset.tick(750);assert.equal(offset.captures,0);
offset.tick(250);assert.equal(offset.captures,1,JSON.stringify(offset.port.sent));offset.close();
for(const missing of [undefined,null,NaN]) {
  const f=fixture();f.status(missing);f.start();f.tick(31000);
  assert.equal(f.captures,0,'missing song clocks cannot fall back to native currentTime');
  f.status(31);f.tick(0);assert.equal(f.captures,1);f.close();
}
const stale=fixture();stale.status(0);stale.start();stale.tick(31000);
assert.equal(stale.captures,0,'stale player clocks cannot authorize capture');
stale.status(31);stale.tick(0);assert.equal(stale.captures,1);stale.close();
const jump=fixture();jump.status(29);jump.start();jump.tick(10,500);
assert.equal(jump.captures,0,'native timeline jumps require a fresh song-clock anchor');
jump.status(29);jump.tick(1000);assert.equal(jump.captures,1);jump.close();
for(const change of [f=>f.status(0,'other'),f=>{f.media.paused=true},
    f=>{f.media.currentSrc='other'},f=>{f.media.srcObject={}},f=>{f.media.isConnected=false}]) {
  const f=fixture();f.status(0);f.start();change(f);f.tick(100);
  assert.equal(f.captures,0);assert.equal(f.running(),false);
  assert.match(f.port.sent.at(-1).error,/Playback changed/);f.close();
}
const disconnected=fixture();disconnected.status(0);disconnected.start();
disconnected.port.onDisconnect.listeners[0]();disconnected.tick(31000);
assert.equal(disconnected.captures,0);assert.equal(disconnected.running(),false);disconnected.close();
// A short buffer/source replacement must not consume a whole sampler retry.
const buffering=fixture();buffering.media.readyState=1;buffering.status(31);buffering.start();
assert.equal(buffering.port.sent.at(-1).type,'waiting');
assert.equal(buffering.running(),true);assert.equal(buffering.captures,0);
buffering.tick(500);buffering.media.readyState=4;buffering.status(31);buffering.tick(0);
assert.equal(buffering.captures,1,'capture resumes as soon as the same song has ready media');
buffering.close();
for(const change of [f=>f.elements.splice(0),f=>{f.media.paused=true},
    f=>{f.media.ended=true},f=>{f.media.readyState=1}]) {
  const f=fixture();change(f);f.status(31);f.start();f.tick(3000);
  assert.equal(f.captures,0);assert.equal(f.running(),false);
  const failure=f.port.sent.at(-1);
  assert.match(failure.error,/music_media_unavailable/);
  assert.match(failure.error,/elements=\d/);
  assert.match(failure.error,/paused=|elements=0/);
  assert(failure.error.length<=500,'only bounded media state leaves the music tab');f.close();
}
const replaced=fixture();replaced.elements.splice(0);replaced.status(31);replaced.start();
replaced.elements.push(replaced.media);replaced.status(31);replaced.tick(250);
assert.equal(replaced.captures,1);replaced.close();
for(const cancel of [f=>f.port.onDisconnect.listeners[0](),f=>f.status(0,'other')]) {
  const f=fixture();f.media.readyState=1;f.status(31);f.start();cancel(f);f.tick(3000);
  assert.equal(f.captures,0);assert.equal(f.running(),false);f.close();
}
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
