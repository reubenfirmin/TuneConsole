"""Keyboard shortcuts preserve native editing/activation; media controls target the exact video."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_keyboard_and_media_commands_share_current_playback_without_duplicate_listeners():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required to exercise playback controls')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const window = new EventTarget(), document = new EventTarget(), calls = [], handlers = {};
const session = {setActionHandler: (name,handler) => { handlers[name]=handler; }};
window.navigator = {mediaSession:session, locks:{request: (_, __, callback) => callback({})}};
window.MediaMetadata = class {constructor(data) {Object.assign(this,data);}};
let refreshes = 0, releaseNext, holdControl = false, timerId = 0;
const deadlines = new Map();
const confirmed = {ok:true,json:async () => ({ok:true})};
window.playbackStatus = {snapshot:{connected:true,now_playing:{video_id:'one',title:'Song',artist:'Artist',paused:false}},
  refresh: () => {refreshes++;}};
const context = vm.createContext({window,document,fetch: (url,options) => {
  calls.push({url,options});
  if (holdControl) return new Promise((resolve,reject) =>
    options.signal.addEventListener('abort', () => reject(Error('timeout')), {once:true}));
  return url.endsWith('/next') ? new Promise(resolve => {releaseNext=resolve;}) : Promise.resolve(confirmed);
}, URLSearchParams, AbortController, console,
  setTimeout: (fn,ms) => {deadlines.set(++timerId,{fn,ms}); return timerId;},
  clearTimeout: id => deadlines.delete(id)});
const source = fs.readFileSync('src/yt_playlist/web/static/playback-controls.js','utf8');
const controllerSource = [
  'playback-sources.js',
  'playback-storage.js',
  'playback-radio.js',
  'playback-controller.js',
].map(file => fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8')).join('\n;\n');
vm.runInContext(controllerSource,context);
const controller = window.playbackController;
vm.runInContext(controllerSource,context);
assert.equal(window.playbackController,controller);
vm.runInContext(source,context); vm.runInContext(source,context);
const key = (properties={}) => {
  const event = new Event('keydown',{cancelable:true});
  const {target,...keys}=properties;
  Object.assign(event,{key:' ',code:'Space',...keys});
  if(target) Object.defineProperty(event,'target',{value:target});
  document.dispatchEvent(event); return event;
};
const flush = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  assert.equal(session.playbackState,'playing'); assert.equal(session.metadata.title,'Song');
  assert(key().defaultPrevented); await flush();
  assert.equal(calls.length,1,'script remount does not duplicate a Space command');
  assert.equal(calls[0].url,'/now-playing/toggle?action=toggle'); assert.equal(refreshes,0);
  for (const property of ['repeat','isComposing','altKey','ctrlKey','metaKey','shiftKey']) {
    assert(!key({[property]:true}).defaultPrevented);
  }
  assert(!key({key:'x',code:'KeyX'}).defaultPrevented);
  const prevented = new Event('keydown',{cancelable:true});
  Object.assign(prevented,{key:' ',code:'Space'}); prevented.preventDefault();
  document.dispatchEvent(prevented); assert.equal(calls.length,1);
  // Each interactive target uses its own native action (including a nested editable element).
  for (const selector of ['input', 'button', '[contenteditable]:not([contenteditable="false"])',
      '[role="slider"]', '[role="checkbox"]', '[role="tab"]']) {
    const target = new EventTarget();
    target.closest = filter => filter.split(',').some(part => part.trim() === selector) ? target : null;
    const event = new Event('keydown',{cancelable:true}); Object.assign(event,{key:' ',code:'Space'});
    Object.defineProperty(event,'target',{value:target}); document.dispatchEvent(event);
    assert(!event.defaultPrevented);
  }
  assert.equal(calls.length,1);
  assert(key({key:'MediaPlayPause',code:''}).defaultPrevented); await flush();
  assert.equal(calls.length,2);
  handlers.play(); await flush(); assert.equal(calls.length,2,'play is idempotent while already playing');
  handlers.pause(); await flush(); assert.equal(calls.length,3);
  window.playbackStatus.snapshot.now_playing.paused = true;
  window.dispatchEvent(new Event('bridge-status')); assert.equal(session.playbackState,'paused');
  handlers.pause(); await flush(); assert.equal(calls.length,3);
  handlers.play(); await flush(); assert.equal(calls.length,4);
  handlers.nexttrack(); handlers.nexttrack(); await flush();
  assert.equal(calls.length,5,'duplicate media Next stays single while awaiting confirmation');
  assert.deepEqual(JSON.parse(calls.at(-1).options.body),{videoId:'one'});
  releaseNext(confirmed); await flush();
  window.playbackStatus.snapshot = {connected:false,now_playing:{video_id:'old'}};
  window.dispatchEvent(new Event('bridge-status'));
  assert.equal(session.playbackState,'none'); assert.equal(session.metadata,null);
  assert(!key().defaultPrevented); handlers.nexttrack(); assert.equal(calls.length,5);
  window.playbackStatus.snapshot = {connected:true,now_playing:null};
  assert(!key().defaultPrevented);
  // The live card expired after a long pause, but its owned player remains resumable.
  window.playbackStatus.snapshot.resumable_player = {video_id:'paused/song', title:'Paused song', paused:true};
  window.dispatchEvent(new Event('bridge-status'));
  assert.equal(session.playbackState,'paused'); assert.equal(session.metadata.title,'Paused song');
  assert(key().defaultPrevented); await flush();
  assert.equal(calls.at(-1).url,'/now-playing/toggle?action=toggle');
  handlers.play(); await flush();
  assert.equal(calls.at(-1).url,'/now-playing/toggle?action=play&videoId=paused%2Fsong&resume=true');
  const resumedCalls=calls.length;
  handlers.pause(); handlers.nexttrack(); await flush();
  assert.equal(calls.length,resumedCalls,'expired display cannot skip and pause is idempotent');
  window.playbackStatus.snapshot.connected=false;
  assert(!key().defaultPrevented); handlers.play(); assert.equal(calls.length,resumedCalls);
  // A stalled resume request is bounded by the 12s deadline so the user can
  // retake control afterward without stacking duplicate requests.
  const saved = {video_id:'saved-video',title:'Paused song',paused:true};
  window.playbackStatus.snapshot = {connected:true,resumable_player:saved};
  window.dispatchEvent(new Event('bridge-status'));
  assert.equal(session.playbackState,'paused');
  assert.equal(session.metadata.title,'Paused song');
  holdControl=true;
  const beforeRecovery=calls.length;
  assert(key().defaultPrevented); handlers.play(); handlers.nexttrack(); await flush();
  assert.equal(calls.length,beforeRecovery+1);
  assert.equal(calls.at(-1).url,'/now-playing/toggle?action=toggle');
  assert.equal(session.playbackState,'paused','dispatch is not playing confirmation');
  [...deadlines.values()].find(timer => timer.ms===12000).fn(); await flush();
  assert(calls.at(-1).options.signal.aborted);
  assert.equal(deadlines.size,0);
  holdControl=false; handlers.play(); await flush();
  assert.equal(calls.length,beforeRecovery+2,'the user can retake control after a stalled request');
  const recoveredCalls=calls.length;
  // Clicking a playback anchor leaves it focused, but anchors have no native Space action.
  window.playbackStatus.snapshot = {connected:true,now_playing:{video_id:'one',paused:false}};
  const anchor = {closest: filter => filter.split(',').some(part => part.trim() === 'a') ? anchor : null};
  assert(key({target:anchor}).defaultPrevented); await flush();
  assert.equal(calls.length,recoveredCalls+1);
  // Recording controls retain the same Space shortcut after a click. A held
  // key must not rearm their native click and relaunch the recording on keyup.
  const trackButton = {closest: filter => filter.split(',').some(part =>
    ['button', 'button.pl-play'].includes(part.trim())) ? trackButton : null};
  assert(key({target:trackButton}).defaultPrevented); await flush();
  assert.equal(calls.length,recoveredCalls+2);
  assert(key({target:trackButton,repeat:true}).defaultPrevented); await flush();
  assert.equal(calls.length,recoveredCalls+2);
  // Browsers without Media Session retain the keyboard shortcut.
  const plainWindow = new EventTarget(); plainWindow.playbackStatus = window.playbackStatus;
  const plainContext = vm.createContext({window:plainWindow,document:new EventTarget()});
  vm.runInContext(controllerSource,plainContext);
  vm.runInContext(source,plainContext);
})().catch(error => {console.error(error);process.exitCode=1;});
"""
    result = subprocess.run([node,'-e',script],cwd=Path(__file__).resolve().parents[1],
                            capture_output=True,text=True,timeout=20)
    assert result.returncode==0, result.stdout+result.stderr


@pytest.mark.parametrize('order', ['local-first', 'youtube-first'])
def test_mixed_queue_checks_output_only_at_source_crossings(order):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required to exercise the mixed queue')
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const window = new EventTarget(), document = new EventTarget();
window.navigator = {locks:{request: (_, __, callback) => callback({})}};
const starts = [];
const navigations = [];
const remoteRequests = [];
let localEnd, end, uncertainEnd, observation = 0, localPlaying = false, remotePlaying = null;
let remoteSamples = 0, sequence = 0, connected = true, elapsed = 0, failure, playbackId;
let remoteEnded = false, nativeTerminal = false, observationUnavailable = false, takeoverFails = false;
const send = json => ({ok: true, json: async () => json});
const fetch = async (path, options) => {
  if (path.startsWith('/playback/playlist/42/17?')) return send({entry: remoteA});
  if (path.startsWith('/playback/local-alternative/first-remote?')) {
    return send({entry: {source: 'youtube', videoId: 'first-remote'}});
  }
  if (path === 'test-sensor') {
    if (observationUnavailable) return send(null);
    const outputReady = remotePlaying != null && ++remoteSamples >= 2 && !remoteEnded;
    if (remotePlaying != null && remoteSamples === 1) {
      end = {sequence: ++sequence, video_id: remotePlaying, playback_id: 'previous'};
    }
    if (outputReady && remoteSamples === 2) {
      assert(!localPlaying);
      starts.push(remotePlaying);
    }
    const playing = connected && remotePlaying && {
      video_id: remotePlaying, playback_id: playbackId, paused: false,
      output_ready: outputReady, position: remoteSamples / 10, snapshot_age: 0, ended: nativeTerminal,
    };
    return send({connected, seen_at: ++observation, last_end: end, uncertain_end: uncertainEnd,
      playing, now_playing: playing});
  }
  if (path === '/play') {
    assert(!localPlaying);
    // A retry may replace an unconfirmed YouTube output without first claiming
    // that the old tab stopped; navigation itself takes over that source.
    remoteSamples = 0;
    remoteEnded = false;
    nativeTerminal = false;
    uncertainEnd = null;
    const request = JSON.parse(options.body);
    remoteRequests.push(request);
    const {url, continuation} = request;
    assert.equal(request.mixed, true);
    remotePlaying = new URL(url).searchParams.get('v');
    navigations.push([remotePlaying, continuation]);
    playbackId = 'playback-' + navigations.length;
    return send({ok: true, playback_id: playbackId});
  }
  assert(path === '/home/tv/takeover' || path.startsWith('/now-playing/toggle?'));
  if (takeoverFails) return send({ok: false, error: 'pause unconfirmed'});
  remotePlaying = null;
  return send({ok: true});
};
const CustomEvent = class extends Event { constructor(type, options = {}) { super(type); this.detail = options.detail; } };
const context = vm.createContext({window, document, fetch, CustomEvent, URLSearchParams, AbortSignal, AbortController,
  performance: {now: () => performance.now() + elapsed},
  setTimeout: (fn, ms) => setTimeout(fn, ms === 8000 ? 50 : ms), clearTimeout, console});
for (const file of ['playback-sources.js', 'playback-storage.js', 'playback-radio.js', 'playback-controller.js']) {
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
}
const local = {
  async start(entry, onEnded) {
    assert.equal(remotePlaying, null);
    assert(!localPlaying);
    localPlaying = true;
    localEnd = () => { onEnded(); onEnded(); };
    starts.push(entry.title);
  },
  async stop() { localPlaying = false; },
  async setPaused(paused) { localPlaying = !paused; },
};
const queue = new window.playbackController.constructor({local, report(state) {
  if (state.error) failure = state.error;
}});
const first = {source: 'local', title: 'first-local'};
const second = {source: 'local', title: 'second-local'};
const remoteA = {source: 'youtube', videoId: 'first-remote', playlistId: 42, occurrenceId: 17};
const remoteB = {source: 'youtube', videoId: 'second-remote'};
const entries = process.argv[1] === 'local-first' ? [first, remoteA, second] : [remoteA, first, remoteB];

async function pushStatus() {
  const status = await fetch('test-sensor').then(response => response.json());
  if (status) await queue.observeYouTube(status, performance.now() + elapsed + 1);
}
async function waitFor(index, finished = false) {
  for (let i = 0; i < 200; i++) {
    await pushStatus();
    const current = queue.state();
    if (finished ? current === null || (current?.entry.source === 'youtube' && remoteEnded && current.paused)
        : current?.index === index && !current.paused) return;
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  assert.fail('No playback confirmation for item ' + index + ': ' +
    JSON.stringify({state: queue.state(), failure: failure?.message, remotePlaying, localPlaying}));
}

(async () => {
  await queue.play(entries);
  for (const [index, entry] of entries.entries()) {
    await waitFor(index);
    if (entry.source === 'local') localEnd();
    else {
      await waitFor(index);
      for (let i = 0; i < 100 && remoteSamples < 3; i++) {
        await new Promise(resolve => setTimeout(resolve, 10));
      }
      assert(remoteSamples >= 3 && queue.state()?.index === index,
        'an end observed before the new output was ready must not advance the queue');
      end = {sequence: ++sequence, video_id: entry.videoId, playback_id: playbackId};
      remoteEnded = true;
      nativeTerminal = true;
    }
  }
  await waitFor(entries.length, true);
  assert.deepEqual(starts, entries.map(entry => entry.title || entry.videoId));
  assert.deepEqual(navigations, entries.flatMap((entry, index) =>
    entry.source === 'youtube' ? [[entry.videoId, index > 0]] : []));
  assert.deepEqual(remoteRequests.map(request => request.playlistId),
    entries.filter(entry => entry.source === 'youtube').map(entry => entry.playlistId ?? null));
  assert.deepEqual(remoteRequests.map(request => request.occurrenceId),
    entries.filter(entry => entry.source === 'youtube').map(entry => entry.occurrenceId ?? null));
  assert.equal(failure, undefined);

  await queue.play([remoteA, first]);
  await waitFor(0);
  connected = false;
  elapsed += 9000;
  await pushStatus();
  assert.equal(failure, undefined, 'telemetry gaps do not establish that audio stopped');
  assert(queue.state()?.index === 0 && !queue.state().paused && !queue.state().failed);
  assert(!localPlaying);
  connected = true;
  end = {sequence: ++sequence, video_id: remoteA.videoId, playback_id: playbackId};
  await waitFor(1);
  assert(localPlaying);

  await queue.play([first]);
  const external = {connected: true, now_playing: {
    video_id: 'external-remote', paused: false, snapshot_age: 4,
  }};
  await queue.observeYouTube(external, performance.now() + elapsed);
  assert(localPlaying, 'a heartbeat from before takeover must not stop local audio');
  external.now_playing.snapshot_age = 0;
  await queue.observeYouTube(external, performance.now() + elapsed + 1);
  assert(!localPlaying, 'a new YouTube start must release local audio');
  assert.equal(queue.state(), null);

  await queue.play([first, {...second, mediaUrl: '/local-audio/second',
    verifiedVideoId: remoteA.videoId, verifiedRecordingId: 'exact', generated: true,
    recordingKey: 'second-recording', radio: {seed: 'first-recording', source: 'all'}}]);
  localEnd();
  await waitFor(1);
  assert.equal(queue.state().entry.recordingKey, 'second-recording');
  assert.equal(queue.state().entry.radio.seed, 'first-recording');
  assert.equal(remoteRequests.at(-1).generated, true);
  assert.equal(remoteRequests.at(-1).continuation, true);
  await queue.stop();

  await queue.play([remoteA, first]);
  await waitFor(0);
  const skipped = 'previous-playback-token';
  const currentPlayback = playbackId;
  end = {sequence: ++sequence, video_id: remoteA.videoId, playback_id: skipped};
  await pushStatus();
  assert.equal(queue.state().index, 0, 'delayed end from the same video must not advance the queue');
  assert.equal(playbackId, currentPlayback);
  uncertainEnd = {sequence: ++sequence, video_id: remoteA.videoId,
    playback_id: playbackId, seen_at: observation};
  await pushStatus();
  uncertainEnd = null;
  await pushStatus();
  await new Promise(resolve => setTimeout(resolve, 60));
  assert.equal(queue.state().index, 0, 'a stale anonymous end must not interrupt audible playback');
  assert.equal(remotePlaying, remoteA.videoId);
  failure = undefined;
  remoteEnded = true;
  uncertainEnd = {sequence: ++sequence, video_id: remoteA.videoId,
    playback_id: playbackId, seen_at: observation};
  await pushStatus();
  assert.equal(queue.state().index, 0, 'an uncertain boundary must first reconcile remote silence');
  observationUnavailable = true;
  elapsed += 9000;
  await waitFor(1);
  assert(localPlaying, 'confirmed remote pause permits the next local entry to start');
  assert.equal(remotePlaying, null);
  assert.equal(failure, undefined);
  observationUnavailable = false;
  await queue.stop();

  await queue.play([remoteA, first]);
  await waitFor(0);
  takeoverFails = true;
  failure = undefined;
  remoteEnded = true;
  uncertainEnd = {sequence: ++sequence, video_id: remoteA.videoId,
    playback_id: playbackId, seen_at: observation};
  await pushStatus();
  observationUnavailable = true;
  elapsed += 9000;
  for (let i = 0; i < 200 && !queue.state()?.failed; i++) await new Promise(resolve => setTimeout(resolve, 10));
  assert.equal(queue.state()?.index, 0, 'unconfirmed pause must retain the current queue entry');
  assert(queue.state().failed && queue.state().paused);
  assert.equal(remotePlaying, remoteA.videoId);
  assert(!localPlaying, 'local audio cannot start before remote pause is confirmed');
  assert.match(failure?.message ?? '', /pause unconfirmed/);
  takeoverFails = false;
  observationUnavailable = false;
  await queue.command('next');
  await waitFor(1);
  assert.equal(remotePlaying, null);
  await queue.stop();
})().catch(error => {console.error(error); process.exit(1);});
"""
    result = subprocess.run([node, '-e', script, order], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=12)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize('action', ['next', 'stop', 'replace', 'pause'])
def test_user_command_interrupts_unconfirmed_youtube_start(action):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required to exercise playback handoff')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const window = new EventTarget(), document = new EventTarget(), operations = [], states = [];
window.navigator = {locks:{request: (_, __, callback) => callback({})}};
const [action] = process.argv.slice(1);
let sent = false, observed;
const waiting = new Promise(resolve => { observed = resolve; });
const confirmed = body => ({ok: true, json: async () => body});
const fetch = async (url, {signal}) => {
  if (url === '/play') {
    operations.push('youtube play');
    sent = true;
    setImmediate(observed);
    return confirmed({ok: true, playback_id: 'unconfirmed-start'});
  }
  assert(url === '/home/tv/takeover' || url.startsWith('/now-playing/toggle?'));
  assert(sent);
  operations.push('youtube stop');
  sent = false;
  return confirmed({ok: true});
};
const context = vm.createContext({window, document, fetch, URLSearchParams, AbortController, AbortSignal, performance,
  setTimeout, clearTimeout, console});
for (const file of ['playback-sources.js', 'playback-storage.js', 'playback-radio.js', 'playback-controller.js']) {
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
}
const local = {async start() {
  assert(!sent, 'local can only start after the remote stop is confirmed');
  operations.push('local play');
}};
const controller = new window.playbackController.constructor({local, report: state => states.push(state)});
const timeout = setTimeout(() => { throw Error('Playback command stalled'); }, 3000);
(async () => {
  const launching = controller.play([{source: 'youtube', videoId: 'waiting'}, {source: 'local'}]);
  await waiting;
  assert(controller.state().starting);
  const interrupt = {
    next: () => controller.command('next'),
    stop: () => controller.stop(),
    replace: () => controller.play([{source: 'local'}]),
    pause: () => controller.command('pause'),
  };
  await Promise.all([launching, interrupt[action]()]);
  assert(!states.some(state => state.error || (state.entry?.source === 'youtube' && !state.paused)));
  const expected = ['youtube play', 'youtube stop'];
  if (action === 'next' || action === 'replace') expected.push('local play');
  assert.deepEqual(operations, expected);
  if (action === 'pause') {
    assert.equal(controller.state().entry.videoId, 'waiting');
    assert(controller.state().paused && !controller.state().starting);
  } else {
    assert.equal(controller.state()?.entry.source, action === 'stop' ? undefined : 'local');
  }
})().catch(error => { console.error(error); process.exitCode = 1; })
  .finally(() => clearTimeout(timeout));
"""
    result = subprocess.run([node, '-e', script, action], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=8)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize('storage', ['local', 'youtube'])
@pytest.mark.parametrize('initial_failure', [False, True])
def test_saved_queue_keeps_unavailable_occurrences_for_retry_and_explicit_next(storage, initial_failure):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required to exercise playback recovery')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const [storage, initialFailure] = process.argv.slice(1);
const window = new EventTarget(), document = new EventTarget();
window.navigator = {locks: {request: (_, __, callback) => callback({})}};
const entries = [1, 2, 3].map(id => ({playlistId: 7, occurrenceId: id, recordingId: id, title: `Song ${id}`}));
const saved = new Map([['tuneconsole.playback.queue', JSON.stringify({entries, index: 0, position: 0})]]);
window.localStorage = {
  get length() { return saved.size; }, key(index) { return [...saved.keys()][index]; },
  getItem(key) { return saved.get(key) ?? null; },
  setItem(key, value) { saved.set(key, value); }, removeItem(key) { saved.delete(key); },
};
const starts = [], checks = [], errors = [];
let failing = initialFailure === 'true', recovered = false, ended;
const fetch = async url => {
  if (url === '/commands/local-playback') return {ok: true};
  if (url.includes('/continuation?')) return {ok: true, json: async () => ({entries: []})};
  const occurrence = Number(url.match(/playlist\/7\/(\d+)/)?.[1]);
  checks.push(occurrence);
  if (failing) { failing = false; return {ok: false}; }
  const entry = occurrence === 3 || occurrence === 1 && recovered ? {
    ...entries[occurrence - 1], source: storage, mediaUrl: '/local-audio/song', videoId: 'youtube-video',
  } : null;
  return {ok: true, json: async () => ({entry})};
};
const CustomEvent = class extends Event { constructor(type, options = {}) { super(type); this.detail = options.detail; } };
const context = vm.createContext({window, document, fetch, CustomEvent, URLSearchParams, AbortController, AbortSignal,
  performance, setTimeout, clearTimeout, console, crypto});
for (const file of ['playback-sources.js', 'playback-storage.js', 'playback-radio.js', 'playback-controller.js']) {
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
}
const source = {
  async start(entry, finish) { starts.push(entry.recordingId); ended = finish; },
  async stop() {}, async setPaused() {}, async pauseIfPlaying() {},
};
const queue = new window.playbackController.constructor({local: source, youtube: source, rememberQueue: true,
  report: state => { if (state.error) errors.push(state.error); }});
(async () => {
  assert.equal(queue.state().entry.occurrenceId, 1, 'an unavailable occurrence must not discard the queue');
  await queue.command('play');
  assert.equal(queue.state().index, 0, 'failed checks must not authorize skipping');
  assert(queue.state().failed && queue.state().paused);
  assert.equal(starts.length, 0);
  assert.deepEqual(checks, [1]);
  const held = JSON.parse(saved.get('tuneconsole.playback.queue'));
  assert.equal(held.index, 0);
  assert.equal(held.entries.length, 3);
  await queue.command('play');
  assert.equal(queue.state().index, 0, 'Retry must check the same saved occurrence');
  assert.deepEqual(checks, [1, 1]);
  assert.equal(starts.length, 0);
  recovered = true;
  await queue.command('play');
  assert.deepEqual(starts, [1], 'the same occurrence can play after its source recovers');
  ended();
  for (let i = 0; i < 100 && !queue.state()?.failed; i++) await new Promise(resolve => setTimeout(resolve, 5));
  assert.equal(queue.state().entry.occurrenceId, 2);
  assert(queue.state().failed && queue.state().paused);
  assert.deepEqual(starts, [1], 'a natural end must not silently skip unavailable successors');
  await queue.command('next');
  assert.equal(queue.state().entry.recordingId, 3);
  assert.deepEqual(starts, [1, 3]);
  assert.equal(errors.length, 3);
  assert.deepEqual(checks, [1, 1, 1, 2, 3]);
  ended();
  for (let i = 0; i < 100 && queue.state(); i++) await new Promise(resolve => setTimeout(resolve, 5));
  assert.equal(queue.state(), null);
  assert.equal(saved.has('tuneconsole.playback.queue'), false);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([node, '-e', script, storage, str(initial_failure).lower()],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=8)
    assert result.returncode == 0, result.stdout + result.stderr


def test_space_toggle_routes_directly_to_extension_even_with_stale_or_restored_youtube_queue():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required to exercise playback controls')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const window = new EventTarget(), document = new EventTarget();
const saved = new Map([['tuneconsole.playback.queue', JSON.stringify({
  entries: [
    {source: 'youtube', videoId: 'B23N2uNUrJE', playlistId: 1047, occurrenceId: 81274, title: 'Old Track'},
    {source: 'youtube', videoId: 'V5e79-sOH3Q', playlistId: 1047, occurrenceId: 81275, title: 'Current Track'},
  ],
  index: 0,
  position: 0,
  pauseRequested: true,
  playbackId: 'old-playback-id',
})]]);
window.localStorage = {
  get length() { return saved.size; }, key(index) { return [...saved.keys()][index]; },
  getItem(key) { return saved.get(key) ?? null; },
  setItem(key, value) { saved.set(key, value); }, removeItem(key) { saved.delete(key); },
};
// Simulate another tab holding the playback Web Lock: Space on this tab must still control YouTube.
window.navigator = {locks: {request: (_, __, callback) => callback(null)}};
const calls = [];
const fetch = async (url, options) => {
  calls.push({url, options});
  return {ok: true, json: async () => ({ok: true})};
};
let followUps = 0;
window.playbackStatus = {
  snapshot: {
    connected: true,
    now_playing: {
      video_id: 'V5e79-sOH3Q', title: 'Current Track', artist: 'Artist',
      paused: false, playback_id: 'live-playback-id', playlist_ytm_id: 'PLeECJOGtaH0g',
      queue_item: {index: 3},
    },
  },
  refresh() {},
  refreshSoon() { followUps++; },
};
const context = vm.createContext({window, document, fetch, URLSearchParams, AbortController,
  setTimeout, clearTimeout, console});
for (const file of ['playback-sources.js', 'playback-storage.js', 'playback-radio.js', 'playback-controller.js']) {
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
}
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/playback-controls.js', 'utf8'), context);
const pressSpace = () => {
  const event = new Event('keydown', {cancelable: true});
  Object.assign(event, {key: ' ', code: 'Space'});
  document.dispatchEvent(event);
  return event;
};
const flush = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  assert.equal(window.playbackController.state().entry.videoId, 'B23N2uNUrJE');
  // 1) Space sends server-resolved toggle without stale client paused/videoId, never restarting B23N2uNUrJE via /play.
  assert(pressSpace().defaultPrevented);
  await flush();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/now-playing/toggle?action=toggle');
  assert.equal(followUps, 0);

  // 2) Pressing Space again before the tab's snapshot updates still sends action=toggle so the server toggles live state.
  assert(pressSpace().defaultPrevented);
  await flush();
  assert.equal(calls.length, 2);
  assert.equal(calls[1].url, '/now-playing/toggle?action=toggle');
  assert.equal(followUps, 0);

  // 3) Targeted toggle keeps expectedVideo while still letting the server resolve play vs pause.
  assert.equal(await window.playbackController.command('toggle', 'V5e79-sOH3Q'), true);
  assert.equal(calls.length, 3);
  assert.equal(calls[2].url, '/now-playing/toggle?action=toggle&videoId=V5e79-sOH3Q');

  // 4) Resuming a paused resumable_player on the restored song via Space also uses /now-playing/toggle?action=toggle, never /play.
  window.playbackStatus.snapshot = {
    connected: true,
    now_playing: null,
    resumable_player: {video_id: 'B23N2uNUrJE', paused: true, ended: false},
  };
  assert(pressSpace().defaultPrevented);
  await flush();
  assert.equal(calls.length, 4);
  assert.equal(calls[3].url, '/now-playing/toggle?action=toggle');
  assert(!calls.some(call => call.url === '/play'), 'Space toggle must never dispatch /play');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=8)
    assert result.returncode == 0, result.stdout + result.stderr


def test_playback_status_never_polls_when_socket_unavailable():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required to exercise playback status')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const window = new EventTarget();
const document = Object.assign(new EventTarget(), {
  readyState: 'complete', hidden: false, getElementById: () => null,
});
let fetches = 0, timerId = 0;
const timeouts = new Map();
const fetch = async () => {
  fetches++;
  return {ok: true, json: async () => ({connected: true, now_playing: null})};
};
const context = vm.createContext({
  window, document, fetch, CustomEvent, AbortController,
  setInterval: () => 1, clearInterval: () => {},
  setTimeout: (fn, ms) => { const id = ++timerId; timeouts.set(id, {fn, ms}); return id; },
  clearTimeout: id => timeouts.delete(id),
});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/playback-status.js', 'utf8'), context);
const flush = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  await flush();
  assert.equal(fetches, 0);
  window.dispatchEvent(new Event('focus'));
  window.dispatchEvent(new Event('pageshow'));
  document.dispatchEvent(new Event('visibilitychange'));
  await flush();
  assert.equal(fetches, 0);
  assert.equal(timeouts.size, 0);
  window.playbackStatus.stop();
  assert.equal(timeouts.size, 0);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=8)
    assert result.returncode == 0, result.stdout + result.stderr


def test_observe_youtube_accepts_matching_playback_id_pause_under_http_latency():
    """#2427: matching playback_id proves post-acquisition ownership even when HTTP latency
    pushes requestedAt - age * 1000 earlier than local.acquiredAt."""
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required to exercise playback observation')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const window = new EventTarget(), document = new EventTarget();
window.navigator = {locks:{request: (_, __, callback) => callback({})}};
let now = 5000;
const fakePerformance = {now: () => now};
const confirmed = body => ({ok: true, json: async () => body});
const fetch = async url => {
  if (url === '/play') return confirmed({ok: true, playback_id: 'tok-current'});
  return confirmed({ok: true});
};
const context = vm.createContext({
  window, document, fetch, URLSearchParams, AbortController, AbortSignal,
  performance: fakePerformance, setTimeout, clearTimeout, console, CustomEvent,
});
for (const file of ['playback-sources.js', 'playback-storage.js', 'playback-radio.js', 'playback-controller.js']) {
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
}
const controller = new window.playbackController.constructor();
(async () => {
  await controller.play([{source: 'youtube', videoId: 'vid-1'}]);
  assert.equal(controller.state().starting, true);
  // First live snapshot clears awaitingOutput (paused -> false).
  await controller.observeYouTube({
    connected: true,
    now_playing: {video_id: 'vid-1', playback_id: 'tok-current', paused: false, output_ready: true, snapshot_age: 0.01},
  }, now + 5);
  assert.equal(controller.state().starting, false);
  assert.equal(controller.state().paused, false);

  // Subsequent pause snapshot with the exact same playback_id arrives with HTTP latency
  // making requestedAt - age * 1000 < acquiredAt (5000). It must still transition paused -> true.
  await controller.observeYouTube({
    connected: true,
    now_playing: {video_id: 'vid-1', playback_id: 'tok-current', paused: true, output_ready: true, snapshot_age: 0.5},
  }, now + 10);
  assert.equal(controller.state().paused, true);

  // A stale tokenless snapshot whose requestedAt - age * 1000 < acquiredAt must still be ignored.
  await controller.observeYouTube({
    connected: true,
    now_playing: {video_id: 'vid-1', paused: false, output_ready: true, snapshot_age: 0.5},
  }, now + 10);
  assert.equal(controller.state().paused, true);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=8)
    assert result.returncode == 0, result.stdout + result.stderr


def test_space_toggle_honors_state_flip_while_previous_command_response_is_pending():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required to exercise playback controls')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const window = new EventTarget(), document = new EventTarget();
const calls = [];
let resolveFirstToggle, resolveSecondToggle;
window.navigator = {locks: {request: (_, __, callback) => callback({})}};
window.playbackStatus = {
  snapshot: {connected: true, now_playing: {video_id: 'radiohead', paused: false, output_ready: true}},
};
const context = vm.createContext({
  window, document, URLSearchParams, AbortController, AbortSignal, console,
  setTimeout, clearTimeout,
  fetch: url => {
    calls.push(url);
    if (calls.length === 1) return new Promise(resolve => { resolveFirstToggle = resolve; });
    return new Promise(resolve => { resolveSecondToggle = resolve; });
  },
});
for (const file of ['playback-sources.js', 'playback-storage.js', 'playback-radio.js', 'playback-controller.js', 'playback-controls.js']) {
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8'), context);
}
const pressSpace = () => {
  const event = new Event('keydown', {cancelable: true});
  Object.assign(event, {key: ' ', code: 'Space'});
  document.dispatchEvent(event);
  return event;
};
const flush = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  // First Space while playing dispatches pause toggle, and remains pending.
  assert(pressSpace().defaultPrevented);
  await flush();
  assert.equal(calls.length, 1);

  // Duplicate Space while still on the exact same (video_id, paused) state stays deduplicated.
  assert(pressSpace().defaultPrevented);
  await flush();
  assert.equal(calls.length, 1);

  // Live WebSocket snapshot arrives showing paused=true BEFORE the first toggle HTTP handler finishes.
  window.playbackStatus.snapshot.now_playing.paused = true;
  // Second Space must NOT be dropped: state flipped to paused=true.
  assert(pressSpace().defaultPrevented);
  await flush();

  resolveFirstToggle({ok: true, json: async () => ({ok: true})});
  await flush();
  assert.equal(calls.length, 2, 'Space after state flip must dispatch instead of reusing pending toggle');
  resolveSecondToggle({ok: true, json: async () => ({ok: true})});
  await flush();
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=8)
    assert result.returncode == 0, result.stdout + result.stderr


def test_ownership_lock_waits_for_web_lock_release_and_inflight_acquire():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required to exercise ownership lock handoff')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');

let holderCallbackPromise;
let lockHeld = false;
let releaseAsyncLock;
let finishAsyncLockCallback;
const channels = [];

class FakeBroadcastChannel {
  constructor(name) {
    this.name = name;
    this.listeners = [];
    channels.push(this);
  }
  addEventListener(type, fn) { if (type === 'message') this.listeners.push(fn); }
  removeEventListener(type, fn) { if (type === 'message') this.listeners = this.listeners.filter(f => f !== fn); }
  postMessage(data) {
    for (const ch of channels) {
      if (ch !== this && ch.name === this.name) {
        for (const fn of [...ch.listeners]) fn({data});
      }
    }
  }
}

function makeEnv({asyncAcquire = false} = {}) {
  const window = new EventTarget();
  const document = new EventTarget();
  window.navigator = {
    locks: {
      request: async (_name, opts, fn) => {
        if (asyncAcquire) {
          await new Promise(resolve => { releaseAsyncLock = resolve; });
        }
        if (opts?.ifAvailable && lockHeld) return fn(null);
        lockHeld = true;
        try {
          await fn({name: _name});
          // Simulate browser LockManager async teardown after callback resolves.
          await new Promise(resolve => { finishAsyncLockCallback = resolve; });
        } finally {
          lockHeld = false;
        }
      },
    },
  };
  const context = vm.createContext({
    window, document, BroadcastChannel: FakeBroadcastChannel,
    crypto: {randomUUID: () => 'handoff-1', getRandomValues: a => a},
    setTimeout, clearTimeout, console,
  });
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/playback-sources.js', 'utf8'), context);
  return window.playbackSources;
}

(async () => {
  const events = [];
  let idle = false;
  const ownerSources = makeEnv();
  const owner = ownerSources.createOwnershipLock({
    onRelease: async () => { idle = true; events.push('onRelease'); },
    isIdle: () => idle,
  });
  let releaseInside;
  const heldDone = owner.whileOwned(() => new Promise(resolve => { releaseInside = resolve; }));
  await new Promise(resolve => setImmediate(resolve));
  assert(owner.hasLock());
  releaseInside();
  await heldDone;

  // Second tab requests handoff while owner still holds lock (not idle yet).
  const receiverSources = makeEnv();
  const receiver = receiverSources.createOwnershipLock({
    onRelease: async () => {},
    isIdle: () => true,
  });
  // Listen for the BroadcastChannel reply on the receiver channel.
  channels[1].addEventListener('message', ({data}) => {
    if (data?.kind === 'released') events.push('broadcast-released:' + lockHeld);
  });

  const handoffPromise = receiver.whileOwned(async () => {
    events.push('receiver-acquired:' + lockHeld);
    return true;
  }, () => false, true);

  await new Promise(resolve => setImmediate(resolve));
  // Owner released JS callback, but LockManager teardown hasn't finished yet!
  assert.equal(lockHeld, true);
  assert(!events.some(e => e.startsWith('broadcast-released:')),
    'released must NOT broadcast before navigator.locks finishes releasing');

  finishAsyncLockCallback();
  const acquired = await handoffPromise;
  assert.equal(acquired, true);
  assert(events.includes('broadcast-released:false'), events);
  assert(events.includes('receiver-acquired:true'), events);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=8)
    assert result.returncode == 0, result.stdout + result.stderr
