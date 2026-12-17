// Private frontend contract checks. No extension responses or media are needed.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');

const controllerSource = [
  'playback-sources.js',
  'playback-storage.js',
  'playback-radio.js',
  'playback-controller.js',
].map(file => fs.readFileSync('src/yt_playlist/web/static/' + file, 'utf8')).join('\n;\n');
const radioSource = fs.readFileSync('src/yt_playlist/web/static/radio.js', 'utf8');
const radioQueueSource = fs.readFileSync('src/yt_playlist/web/static/radio-queue.js', 'utf8');
const queueSlotDeliverySource = fs.readFileSync('src/yt_playlist/web/static/queue-slot-delivery.js', 'utf8');
const playlistQueueSource = fs.readFileSync('src/yt_playlist/web/static/playlist-queue.js', 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));
const reply = value => ({ok: true, json: async () => value});
const seed = {source: 'youtube', recordingId: 7, recordingKey: 'recording:7', videoId: 'seed', title: 'Seed'};
const saved = {...seed, playlistId: 42, occurrenceId: 17, radio: {episode_id: 'episode'}};
const complete = {launch_id: 'launch', pending: false, ok: true, active: true, app_owned: true,
  starting: false, episode_id: 'episode', local_id: 42, playlist_id: 'PLRADIO', entries: [saved], directions: []};

function environment(handler, {resolveEntry = () => saved} = {}) {
  const window = new EventTarget(), document = new EventTarget();
  window.navigator = {locks: {request: (_, __, callback) => Promise.resolve(callback({}))}};
  const values = new Map();
  const storage = {get length() { return values.size; }, key: index => [...values.keys()][index],
    getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key)};
  window.localStorage = storage;
  class CustomEvent extends Event { constructor(type, options) { super(type); this.detail = options?.detail; } }
  const calls = [];
  const fetch = async (path, options = {}) => {
    calls.push({path, options});
    if (path === '/radio/status') return reply({active: false});
    if (path.startsWith('/playback/playlist/')) return reply({entry: resolveEntry(path)});
    if (path === '/radio/stop') return reply({ok: true, active: false});
    if (path === '/commands/local-playback') return reply({ok: true});
    return handler(path, options);
  };
  const context = vm.createContext({window, document, fetch, URLSearchParams, URL, AbortController, AbortSignal,
    crypto: require('node:crypto').webcrypto, CustomEvent, performance, console, setTimeout, clearTimeout,
    sessionStorage: storage, radioArtwork: () => ({})});
  vm.runInContext(controllerSource, context);
  vm.runInContext(queueSlotDeliverySource, context);
  return {window, document, storage, calls, context, controller: window.playbackController};
}

test('seed preparation and identity attachment do not wait for extension output', async () => {
  let finish;
  const env = environment(async path => {
    if (path === '/radio/seed') return reply({ok: true, entry: seed});
    if (path === '/play') return reply({ok: true, playback_id: 'issued-intent'});
    if (path === '/radio/start') return new Promise(resolve => { finish = () => resolve(reply(complete)); });
    if (path.startsWith('/now-playing/toggle?')) return reply({ok: true});
    throw Error('Unexpected observation or command: ' + path);
  });
  const launch = env.controller.startRadio({recording_key: seed.recordingKey, launch_id: 'launch'});
  await flush();
  assert.equal(typeof finish, 'function', 'preparation was submitted without a single Now Playing reply');
  assert.equal(env.controller.state().entry.occurrenceId, undefined);
  assert(env.controller.state().starting, 'actual output is still unknown');
  finish();
  assert.equal((await launch).ok, true);
  assert.equal(env.controller.state().entry.occurrenceId, 17);
  assert.equal(env.calls.filter(call => call.path === '/play').length, 1);
  const before = env.calls.length;
  const sample = {video_id: 'seed', playback_id: 'issued-intent', snapshot_age: 0,
    paused: false, output_ready: true, volume: 100, position: 12};
  await env.controller.observeYouTube({connected: true, now_playing: sample}, performance.now() + 10);
  await env.controller.observeYouTube({connected: true, now_playing: {...sample, paused: true, ended: true}},
    performance.now() + 20);
  await env.controller.observeYouTube({connected: true, now_playing: {...sample, output_ready: false,
    playback_failure: 'youtube_unplayable'}}, performance.now() + 30);
  await flush();
  assert.equal(env.calls.length, before, 'observations cannot prepare, continue, retry, or complete commands');
  assert.equal(env.controller.state().entry.occurrenceId, 17);
  await env.controller.stop();
  assert(env.calls.at(-1).path.startsWith('/now-playing/toggle?action=pause&videoId=seed'));
  assert(!env.calls.at(-1).path.includes('confirm='));
});

for (const receipt of ['held', 'lost']) {
  test('seed preparation and saved identity do not wait for the /play HTTP receipt: ' + receipt, async () => {
    let command, preparation, finishReceipt;
    const env = environment(async (path, options) => {
      if (path === '/radio/seed') return reply({ok: true, entry: seed});
      if (path === '/play') {
        command = JSON.parse(options.body);
        if (command.radioLaunchId !== 'launch') return reply({ok: true, playback_id: 'newer-intent'});
        if (receipt === 'lost') throw Error('Playback HTTP response lost after dispatch');
        return new Promise(resolve => { finishReceipt = () => resolve(reply({ok: true, playback_id: command.playbackId})); });
      }
      if (path === '/radio/start') {
        preparation = JSON.parse(options.body);
        assert.match(command.playbackId, /^[a-f0-9]{32}$/);
        assert.equal(preparation.seed_playback_id, command.playbackId,
          'preparation uses the app request identity known before the HTTP response');
        return reply(complete);
      }
      if (path === '/radio/rotate' || path.startsWith('/now-playing/toggle?')) return reply({ok: true});
      throw Error('Unexpected observation or command: ' + path);
    });
    vm.runInContext(radioQueueSource, env.context);
    const result = await env.controller.startRadio({recording_key: seed.recordingKey, launch_id: 'launch'});
    assert.equal(result.ok, true);
    assert.equal(env.controller.state().entry.occurrenceId, 17,
      'the saved identity attaches while the audio command response is held or lost');
    assert.equal(env.controller.state().failed, undefined);
    assert(env.controller.state().starting, 'actual output remains unknown');
    assert.equal(env.calls.filter(call => call.path === '/radio/rotate').length, 1);
    // A newer app selection must remain selected even when the old receipt
    // finally arrives. No receipt handler may adopt or replay the old source.
    await env.controller.play([{...seed, videoId: 'newer', recordingId: 8}]);
    finishReceipt?.();
    await flush();
    assert.equal(env.controller.state().entry.videoId, 'newer');
    assert.equal(env.calls.filter(call => call.path === '/play').length, 2);
    assert.equal(env.calls.filter(call => call.path === '/radio/start').length, 1);
    assert(!env.calls.some(call => call.path === '/bridge/track-end' || call.path === '/radio/continue'));
    await env.controller.stop();
  });
}

test('a newer seed selection cancels the older launch before its own source lookup finishes', async () => {
  let finishFirst, finishLookup;
  const env = environment(async (path, options) => {
    if (path === '/radio/seed') {
      if (JSON.parse(options.body).launch_id === 'newer')
        return new Promise(resolve => { finishLookup = () => resolve(reply({ok: true, entry: seed})); });
      return reply({ok: true, entry: seed});
    }
    if (path === '/play') return reply({ok: true, playback_id: 'issued-intent'});
    if (path === '/radio/start') return new Promise(resolve => { finishFirst = () => resolve(reply(complete)); });
    if (path.startsWith('/now-playing/toggle?')) return reply({ok: true});
    throw Error('Unexpected request: ' + path);
  });
  const first = env.controller.startRadio({recording_key: seed.recordingKey, launch_id: 'launch'});
  await flush();
  const newer = env.controller.startRadio({recording_key: seed.recordingKey, launch_id: 'newer'});
  await flush();
  assert.deepEqual(env.calls.filter(call => call.path === '/radio/stop').map(call => JSON.parse(call.options.body)),
    [{launch_id: 'launch'}]);
  await env.controller.stop();
  finishLookup(); finishFirst();
  await newer;
  assert.equal((await first).cancelled, true);
  assert.equal(env.controller.state(), null, 'late old completion cannot reopen the stopped launch');
  assert.equal(env.calls.filter(call => call.path === '/play').length, 1);
});

for (const action of ['adopt', 'newer', 'stop']) {
  test('lost start response reconciles its original seed job: ' + action, async () => {
    let done = false;
    const env = environment(async path => {
      if (path === '/radio/seed') return reply({ok: true, entry: seed});
      if (path === '/play') return reply({ok: true, playback_id: 'issued-intent'});
      if (path === '/radio/start') throw Error('Response lost after admission');
      if (path === '/radio/launch/launch') return reply(done ? complete : {launch_id: 'launch', pending: true});
      if (path.startsWith('/now-playing/toggle?')) return reply({ok: true});
      throw Error('Unexpected observation or command: ' + path);
    });
    assert.equal((await env.controller.startRadio({recording_key: seed.recordingKey, launch_id: 'launch'})).pending, true);
    if (action === 'newer') await env.controller.play([{...seed, videoId: 'newer', recordingId: 8}]);
    if (action === 'stop') await env.controller.stop();
    done = true;
    const result = await env.controller.reconcileRadioLaunch('launch');
    if (action === 'adopt') {
      assert.equal(result.ok, true);
      assert.equal(env.controller.state().entry.occurrenceId, 17);
      await env.controller.startRadio({recording_key: seed.recordingKey, launch_id: 'launch'});
    } else {
      assert.equal(result.cancelled, true);
      assert.equal(env.controller.state()?.entry.videoId, action === 'newer' ? 'newer' : undefined);
      assert.equal(env.calls.filter(call => call.path === '/radio/stop').length, 1);
    }
    assert.equal(env.calls.filter(call => call.path === '/radio/start').length, 1);
    assert.equal(env.calls.filter(call => call.path === '/radio/seed').length, 1);
    assert.equal(env.calls.filter(call => call.path === '/play').length, action === 'newer' ? 2 : 1);
  });
}

for (const cancel of [false, true]) {
  test('playlist response recovery sends its original intent once; cancelled=' + cancel, async () => {
    let done = false;
    const env = environment(async path => {
      if (path === '/play') return reply({ok: true, playback_id: 'playlist-intent'});
      if (path === '/radio/start') throw Error('Response lost after admission');
      if (path === '/radio/launch/launch') return reply(done ? complete : {launch_id: 'launch', pending: true});
      if (path.startsWith('/now-playing/toggle?')) return reply({ok: true});
      throw Error('Unexpected observation or command: ' + path);
    });
    await env.controller.play([{...seed, videoId: 'previous'}]);
    assert.equal((await env.controller.startRadio({playlist_id: 42, launch_id: 'launch'})).pending, true);
    assert.equal(env.controller.state().entry.videoId, 'previous');
    assert.equal(env.calls.filter(call => call.path === '/play').length, 1);
    if (cancel) await env.controller.stop();
    done = true;
    const result = await env.controller.reconcileRadioLaunch('launch', {playlist_id: 42});
    if (cancel) {
      assert.equal(result.cancelled, true);
      assert.equal(env.controller.state(), null);
    } else {
      assert.equal(result.ok, true);
      assert.equal(env.controller.state().entry.occurrenceId, 17);
      await env.controller.reconcileRadioLaunch('launch');
    }
    assert.equal(env.calls.filter(call => call.path === '/radio/start').length, 1);
    assert.equal(env.calls.filter(call => call.path === '/play').length, cancel ? 1 : 2);
  });
}

test('pending launch keeps its existing presentation through loss and reload, then adopts job state', async () => {
  const env = environment(path => { throw Error('Unexpected request: ' + path); });
  let done = false, starts = 0, reads = 0;
  env.window.playbackController = {
    state: () => null,
    async startRadio() { starts++; throw Error('Lost HTTP response'); },
    async reconcileRadioLaunch(id) {
      assert.equal(id, 'launch'); reads++;
      return done ? complete : {launch_id: id, pending: true};
    },
  };
  vm.runInContext(radioSource, env.context);
  function mount() {
    const home = env.context.radioHome();
    home.$refs = {playlist: {replaceChildren() {}, querySelector() { return null; }, innerHTML: ''}};
    home.$dispatch = () => {};
    home.$nextTick = fn => fn();
    for (const name of ['fitSpace', 'markPlayingRow', 'syncArtworkMotion', 'animateQueues', 'loadSeeds',
      'prepareSession', 'refreshPlaylist']) home[name] = () => {};
    home.visible = true;
    return home;
  }
  const home = mount();
  // Keep a deterministic original ID without weakening real launch persistence.
  env.context.crypto = {randomUUID: () => 'launch'};
  await home.start({key: seed.recordingKey, title: seed.title});
  assert.equal(home.launchUncertain, true);
  assert.equal(home.launching, true);
  assert.equal(home.showSeeds, false);
  assert.equal(home.launchTracks[0].title, 'Seed');
  home.finishLaunch();
  assert.equal(home.showSeeds, false);
  const reloaded = mount();
  assert.equal(reloaded.launchAttempt, 'launch');
  assert.equal(reloaded.launching, true);
  assert.equal(reloaded.showSeeds, false);
  assert.equal(reloaded.launchTracks[0].title, 'Seed');
  reloaded.receiveState({active: false});
  await flush();
  assert.equal(reloaded.launchUncertain, true);
  assert.equal(starts, 1, 'reload must not resubmit preparation or Play');
  done = true;
  reloaded.receiveState(complete);
  await flush();
  assert.equal(reloaded.state.episode_id, 'episode');
  assert.equal(reloaded.launchUncertain, false);
  assert.equal(reloaded.launching, false);
  assert.equal(reloaded.showSeeds, false);
  assert.equal(env.storage.getItem('radio-launch'), null);
  assert(reads >= 3);
});

test('YouTube to local uses the pushed end and waits for confirmed silence', async () => {
  let takeover, release;
  const crossing = new Promise(resolve => { takeover = resolve; });
  const env = environment(async path => {
    if (path === '/play') return reply({ok: true, playback_id: 'mixed-intent'});
    if (path === '/home/tv/takeover') {
      takeover();
      return new Promise(resolve => { release = () => resolve(reply({ok: true})); });
    }
    throw Error('Unexpected request: ' + path);
  });
  let localStarts = 0;
  const controller = new env.controller.constructor({local: {
    async start() { localStarts++; }, async stop() {},
  }});
  await controller.play([seed, {source: 'local', mediaUrl: '/local-audio/next'}]);
  assert.equal(localStarts, 0);
  controller.observeYouTube({connected: true, last_end: {video_id: 'seed', playback_id: 'mixed-intent'}}, 100);
  await crossing;
  assert.equal(localStarts, 0, 'local cannot overlap unconfirmed YouTube silence');
  release();
  await flush();
  assert.equal(localStarts, 1);
  assert.equal(controller.state().entry.source, 'local');
  await controller.stop();
});

test('local completion releases local audio before the one-way YouTube dispatch', async () => {
  let end, sounding = false;
  const env = environment(async path => {
    if (path === '/bridge/track-end') return reply({connected: true});
    if (path === '/home/tv/takeover') return reply({ok: true});
    if (path === '/play') {
      assert.equal(sounding, false);
      return reply({ok: true, playback_id: 'mixed-intent'});
    }
    if (path.startsWith('/now-playing/toggle?')) return reply({ok: true});
    throw Error('Unexpected request: ' + path);
  });
  const controller = new env.controller.constructor({local: {
    async start(_, onEnded) { end = onEnded; sounding = true; },
    async stop() { sounding = false; },
  }});
  await controller.play([{source: 'local', mediaUrl: '/local-audio/first'}, seed]);
  const boundaryReads = env.calls.filter(call => call.path === '/bridge/track-end').length;
  end();
  await flush();
  assert.equal(controller.state().entry.source, 'youtube');
  assert.equal(env.calls.filter(call => call.path === '/play').length, 1);
  assert.equal(env.calls.filter(call => call.path === '/bridge/track-end').length, boundaryReads,
    'a final YouTube entry has no completion or readiness monitor');
  await controller.stop();
});

for (const kind of ['radio', 'mix']) {
  test('completed ' + kind + ' preparation arms a newly known local boundary without replay', async () => {
    let observations = 0;
    const env = environment(async path => {
      if (path === '/radio/seed' || path === '/home/generate/seed') return reply({ok: true, entry: seed});
      if (path === '/play') return reply({ok: true, playback_id: 'issued-intent'});
      if (path === '/radio/start') {
        assert.equal(observations, 0);
        return reply({...complete, entries: [saved, {source: 'local', mediaUrl: '/local-audio/next'}]});
      }
      if (path === '/bridge/track-end') { observations++; return reply({connected: true}); }
      if (path.startsWith('/now-playing/toggle?')) return reply({ok: true});
      throw Error('Unexpected request: ' + path);
    });
    if (kind === 'radio') {
      await env.controller.startRadio({recording_key: seed.recordingKey, launch_id: 'launch'});
    } else {
      await env.controller.startGenerated([seed], 'mix-launch');
      assert.equal(observations, 0);
      assert.equal(env.controller.attachGenerated('mix-launch', [saved,
        {source: 'local', mediaUrl: '/local-audio/next'}]), true);
    }
    await flush();
    assert.equal(observations, 0, 'even a newly known crossing requires no status requests');
    assert.equal(env.calls.filter(call => call.path === '/play').length, 1);
    await env.controller.stop();
  });
}

test('logical app slots rotate independently of output and dedupe native presentation', async () => {
  const second = {...saved, recordingId: 8, occurrenceId: 18, videoId: 'second',
    radio: {...saved.radio, position: 10}};
  const rotations = [], slots = [];
  const env = environment(async (path, options) => {
    if (path === '/radio/seed') return reply({ok: true, entry: seed});
    if (path === '/play') return reply({ok: true, playback_id: 'issued-intent'});
    if (path === '/radio/start' || path === '/radio/launch/launch')
      return reply({...complete, entries: [saved, second]});
    if (path === '/radio/rotate') {
      rotations.push(options);
      // Hold every app rotation receipt. Neither Play nor initial preparation
      // may wait for it, and there are still no extension output replies.
      return new Promise((_, reject) => options.signal.addEventListener('abort',
        () => reject(options.signal.reason), {once: true}));
    }
    if (path.startsWith('/now-playing/toggle?')) return reply({ok: true});
    throw Error('Unexpected provider-dependent work: ' + path);
  });
  env.window.addEventListener('queue-playing-slot', event => slots.push(event.detail.entry));
  vm.runInContext(radioQueueSource, env.context);
  vm.runInContext(radioQueueSource, env.context);
  assert.equal((await env.controller.startRadio({recording_key: seed.recordingKey, launch_id: 'launch'})).ok, true);
  assert.equal(rotations.length, 1);
  assert.deepEqual(JSON.parse(rotations[0].body), {episode_id: 'episode', occurrence_id: 17});
  assert.deepEqual(JSON.parse(JSON.stringify(slots[0])), {
    playlistId: 42, occurrenceId: 17, recordingId: 7, radio: {episode_id: 'episode'},
  });
  assert(env.controller.state().starting, 'rotation is independent of unknown actual output');
  await env.controller.reconcileRadioLaunch('launch');
  assert.equal(rotations.length, 1, 'repeated saved slot presentation does not rotate');
  const sample = entry => ({video_id: entry.videoId, playback_id: 'issued-intent', snapshot_age: 0,
    paused: false, output_ready: true, volume: 100, queue_entry: entry});
  const alternate = {...saved, videoId: 'alternate-seed', actualRecordingId: 70};
  await env.controller.observeYouTube({connected: true, now_playing: sample(alternate)}, performance.now() + 10);
  assert.equal(env.controller.state().entry.videoId, 'alternate-seed');
  assert.equal(rotations.length, 1, 'a different source of the same app occurrence is not a new slot');
  const later = {...second, occurrenceId: 19, videoId: 'later', radio: {...saved.radio, position: 11}};
  await env.controller.observeYouTube({connected: true, now_playing: {...sample(later), correcting_queue: true}},
    performance.now() + 15);
  assert.equal(rotations.length, 1, 'a transient wrong song must not advance the app slot');
  assert.equal(env.controller.state().entry.occurrenceId, 17);
  await env.controller.observeYouTube({connected: true, now_playing: sample(second)}, performance.now() + 20);
  assert.equal(env.controller.state().entry.occurrenceId, 18);
  assert.equal(rotations.length, 2);
  assert.deepEqual(JSON.parse(rotations[1].body), {episode_id: 'episode', occurrence_id: 18, forward_only: true});
  assert(rotations[0].signal.aborted, 'the new slot cancels obsolete delivery');
  await env.controller.observeYouTube({connected: true, now_playing: sample(second)}, performance.now() + 30);
  const earlier = {...saved, radio: {...saved.radio, position: 1}};
  await env.controller.observeYouTube({connected: true, now_playing: sample(earlier)}, performance.now() + 40);
  assert.equal(env.controller.state().entry.occurrenceId, 18);
  assert.equal(env.controller.state().entry.videoId, 'second');
  assert.equal(rotations.length, 2);
  await env.controller.stop();
  assert.equal(slots.at(-1), null);
  assert(rotations[1].signal.aborted, 'Stop cancels pending rotation delivery');
  assert.equal(env.calls.filter(call => call.path === '/play').length, 1);
  assert(!env.calls.some(call => call.path === '/radio/continue' || call.path === '/bridge/track-end'));
});

test('local queue completion publishes the same generic app slot contract', async () => {
  const first = {...saved, source: 'local', videoId: undefined, mediaUrl: '/local-audio/first'};
  const second = {...first, occurrenceId: 18, recordingId: 8, mediaUrl: '/local-audio/second'};
  let end;
  const bodies = [];
  const env = environment(async (path, options) => {
    if (path === '/bridge/track-end') return reply({connected: true});
    if (path === '/home/tv/takeover') return reply({ok: true});
    if (path === '/radio/rotate') { bodies.push(JSON.parse(options.body)); return reply({ok: true}); }
    if (path === '/radio/continue') return reply({ok: true, entries: [second]});
    throw Error('Unexpected request: ' + path);
  }, {resolveEntry: path => path.includes('/17?') ? first : second});
  const controller = new env.controller.constructor({local: {
    async start(_, onEnded) { end = onEnded; }, async stop() {},
  }});
  env.window.playbackController = controller;
  vm.runInContext(radioQueueSource, env.context);
  await controller.play([first, second]);
  assert.deepEqual(bodies, [{episode_id: 'episode', occurrence_id: 17}]);
  end(); end();
  await flush();
  const continuation = env.calls.find(call => call.path === '/radio/continue');
  assert.deepEqual(JSON.parse(continuation.options.body).exit, {reason: 'completed'});
  assert.equal(controller.state().entry.occurrenceId, 18);
  assert.deepEqual(bodies, [{episode_id: 'episode', occurrence_id: 17},
    {episode_id: 'episode', occurrence_id: 18}]);
  await controller.stop();
});

for (const action of ['stop', 'newer']) {
  test('internal rotation retry is cancelled by explicit ' + action, async () => {
    let rotations = 0, timerId = 0;
    const timers = new Map();
    const env = environment(async path => {
      if (path === '/radio/rotate') { rotations++; throw Error('Internal delivery interrupted'); }
      if (path === '/play') return reply({ok: true, playback_id: 'issued-intent'});
      if (path.startsWith('/now-playing/toggle?')) return reply({ok: true});
      throw Error('Unexpected request: ' + path);
    });
    env.context.setTimeout = fn => { timers.set(++timerId, fn); return timerId; };
    env.context.clearTimeout = id => timers.delete(id);
    vm.runInContext(radioQueueSource, env.context);
    await env.controller.play([saved]);
    await flush();
    assert.equal(rotations, 1);
    assert.equal(timers.size, 1);
    const lateRetry = [...timers.values()][0];
    if (action === 'stop') await env.controller.stop();
    else await env.controller.play([{...seed, videoId: 'newer', recordingId: 8}]);
    assert.equal(timers.size, 0);
    await lateRetry();
    assert.equal(rotations, 1, 'even an already queued stale timer cannot redeliver an obsolete slot');
  });
}

test('ordinary saved playlist adapter uses only app occurrences, independent of provider feedback', async () => {
  const first = {...saved, radio: undefined};
  const second = {...first, occurrenceId: 18, recordingId: 8, videoId: 'second'};
  const playlistSlots = [];
  const env = environment(async (path, options) => {
    if (path === '/playlists/playing-slot') {
      playlistSlots.push(options);
      return new Promise((_, reject) => options.signal.addEventListener('abort',
        () => reject(options.signal.reason), {once: true}));
    }
    if (path === '/play') return reply({ok: true, playback_id: 'issued-intent'});
    if (path.startsWith('/now-playing/toggle?')) return reply({ok: true});
    throw Error('Unexpected provider-dependent work: ' + path);
  }, {resolveEntry: path => path.includes('/17?') ? first : second});
  vm.runInContext(playlistQueueSource, env.context);
  vm.runInContext(playlistQueueSource, env.context);
  await env.controller.play([first, second]);
  assert(env.controller.state().starting, 'no output or maintenance receipt is required');
  assert.deepEqual(playlistSlots.map(options => JSON.parse(options.body)),
    [{playlist_id: 42, occurrence_id: 17}]);
  await env.controller.command('pause');
  assert.equal(playlistSlots.length, 1, 'publishing the same app slot is not a second rotation');
  await env.controller.command('play');
  const sample = {video_id: second.videoId, playback_id: 'issued-intent', snapshot_age: 0,
    paused: false, output_ready: true, volume: 100, queue_entry: second};
  await env.controller.observeYouTube({connected: true, now_playing: sample}, performance.now() + 20);
  assert.equal(env.controller.state().entry.occurrenceId, 18);
  assert.deepEqual(playlistSlots.map(options => JSON.parse(options.body)),
    [{playlist_id: 42, occurrence_id: 17}, {playlist_id: 42, occurrence_id: 18}]);
  assert(playlistSlots[0].signal.aborted);
  await env.controller.observeYouTube({connected: true, now_playing: sample}, performance.now() + 30);
  assert.equal(playlistSlots.length, 2);
  await env.controller.stop();
  assert(playlistSlots[1].signal.aborted);
  // The public boundary accepts normalized app identity only. Unsaved entries,
  // invalid IDs and On Air slots cannot invoke ordinary playlist maintenance.
  for (const entry of [{videoId: 'external'}, {...first, occurrenceId: -1},
    {...first, playlistId: '42'}, saved]) {
    env.window.dispatchEvent(new env.context.CustomEvent('queue-playing-slot', {detail: {entry}}));
  }
  assert.equal(playlistSlots.length, 2);
  assert(!env.calls.some(call => call.path === '/bridge/track-end' || call.path === '/radio/rotate'));
});

test('a Mix card started while On Air is active still issues its save after the seed dispatch', async () => {
  const mix = {source: 'youtube', recordingId: 9, recordingKey: 'recording:9', videoId: 'mixseed',
    title: 'Mix seed', nativePlaylist: 'PLMIX', nativeIndex: 0};
  const env = environment(async (path, options) => {
    if (path === '/radio/seed') return reply({ok: true, entry: seed});
    if (path === '/home/generate/seed') return reply({ok: true, entry: mix});
    if (path === '/play') return reply({ok: true, playback_id: JSON.parse(options.body).playbackId || 'issued'});
    if (path === '/radio/start') return reply(complete);
    if (path.startsWith('/now-playing/toggle?')) return reply({ok: true});
    throw Error('Unexpected observation or command: ' + path);
  });
  assert.equal((await env.controller.startRadio({recording_key: seed.recordingKey, launch_id: 'launch'})).ok, true);
  assert.equal(env.controller.state().entry.radio.episode_id, 'episode');
  const started = await env.controller.startGenerated([{recording_id: 9}], 'mix-launch', 'A mix');
  assert(started, 'the Mix save must be issued once the seed has been dispatched');
  const plays = env.calls.filter(call => call.path === '/play');
  assert.equal(plays.length, 2);
  assert(JSON.parse(plays[1].options.body).url.includes('list=PLMIX&index=0'));
  assert(env.calls.some(call => call.path === '/radio/stop'), 'On Air ends cleanly');
});
