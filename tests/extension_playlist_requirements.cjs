const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function fixture() {
  const storage = {}, timers = new Map(), timerDelays = [], tracks = [], calls = [], reconciled = [];
  let serial = 0, nextHandle = 0, unavailable = false, lost = false, blocked, blockedEndpoint, invalid;
  const entryFor = videoId => ({videoId, setVideoId: `h-${++nextHandle}`});
  const trackIds = () => tracks.map(t => typeof t === 'string' ? t : t.videoId);
  const ensureEntries = () => {
    for (let i = 0; i < tracks.length; i++) {
      if (typeof tracks[i] === 'string') tracks[i] = entryFor(tracks[i]);
    }
  };
  const context = vm.createContext({structuredClone, URL, console,
    setTimeout(fn, ms) {timerDelays.push(ms); timers.set(++serial, fn); return serial;},
    clearTimeout(id) {timers.delete(id);},
    chrome: {storage: {local: {
      async get(key) {return {[key]: structuredClone(storage[key])};},
      async set(values) {Object.assign(storage, structuredClone(values));},
    }}},
  });
  vm.runInContext(fs.readFileSync('extension/worker/playlists.js', 'utf8'), context);
  const requests = {async handle(frame) {
    calls.push(structuredClone(frame));
    // Zero-read contract: playlists.js must never call /youtubei/v1/browse.
    assert(!frame.url.endsWith('/browse'), `unexpected /browse handshake call: ${frame.url}`);
    if (blocked && (!blockedEndpoint || frame.url.endsWith(blockedEndpoint))) await blocked;
    if (unavailable) return {status: 0, body: '{}'};
    assert.equal(frame.body.context.user.onBehalfOfUser, 'account');
    assert(frame.url.endsWith('/browse/edit_playlist'));
    ensureEntries();
    const actions = frame.body.actions;
    assert(actions.every(action => !('dedupeOption' in action)), 'duplicate override must never be set');
    for (const action of actions) {
      if (action.action === 'ACTION_ADD_VIDEO') {
        if (trackIds().includes(action.addedVideoId) || action.addedVideoId === invalid)
          return {status: 200, body: '{"status":"STATUS_FAILED"}'};
      }
    }
    const addedResults = [];
    for (const action of actions) {
      if (action.action === 'ACTION_ADD_VIDEO') {
        const entry = entryFor(action.addedVideoId);
        tracks.push(entry);
        addedResults.push({playlistEditVideoAddedResultData: {
          videoId: entry.videoId, setVideoId: entry.setVideoId,
        }});
      } else if (action.action === 'ACTION_REMOVE_VIDEO') {
        const idx = tracks.findIndex(t => t.setVideoId === action.setVideoId);
        if (idx < 0) return {status: 200, body: '{"status":"STATUS_FAILED"}'};
        tracks.splice(idx, 1);
      } else if (action.action === 'ACTION_MOVE_VIDEO_BEFORE') {
        const from = tracks.findIndex(t => t.setVideoId === action.setVideoId);
        const to = tracks.findIndex(t => t.setVideoId === action.movedSetVideoIdSuccessor);
        if (from < 0 || to < 0) return {status: 200, body: '{"status":"STATUS_FAILED"}'};
        const [moved] = tracks.splice(from, 1);
        const targetIdx = tracks.findIndex(t => t.setVideoId === action.movedSetVideoIdSuccessor);
        tracks.splice(targetIdx, 0, moved);
      }
    }
    if (lost) {lost = false; return {status: 0, body: '{}'};}
    const body = {status: 'STATUS_SUCCEEDED'};
    if (addedResults.length) body.playlistEditResults = addedResults;
    return {status: 200, body: JSON.stringify(body)};
  }};
  const create = () => vm.runInContext('createPlaylistRequirements', context)({
    requests, origin: 'https://music.youtube.com', onReconciled: playlist => reconciled.push(playlist)});
  const command = (items, extra = {}) => ({playlist: 'PL', context: {client: {clientName: 'WEB_REMIX'},
    user: {onBehalfOfUser: 'account'}}, items, ...extra});
  const item = (recordingId, videoId, videoIds = [videoId]) => ({recordingId, videoId, videoIds});
  return {storage, tracks, trackIds, calls, reconciled, timerDelays, create, command, item,
    set unavailable(value) {unavailable = value;},
    set lost(value) {lost = value;}, set blocked(value) {blocked = value;},
    set blockedEndpoint(value) {blockedEndpoint = value;}, set invalid(value) {invalid = value;}};
}

test('append-only adds write directly with zero browse reads and dedupe recording aliases via local ledger', async () => {
  const f = fixture(), worker = f.create();
  await worker.ensure(f.command([f.item(1, 'alternate', ['preferred', 'alternate'])]));
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['alternate']);
  assert.equal(f.calls.length, 1);
  assert(f.calls[0].url.endsWith('/browse/edit_playlist'));
  assert.deepEqual(f.storage['playlist-requirements'], []);

  // Re-ensuring the same recording via its alternate videoId is skipped locally with zero network calls.
  await worker.ensure(f.command([f.item(1, 'preferred', ['preferred', 'alternate'])]));
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['alternate']);
  assert.equal(f.calls.length, 1);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('a disconnected requirement survives extension restart and is applied without an app reply', async () => {
  const f = fixture(), worker = f.create();
  f.unavailable = true;
  await worker.ensure(f.command([f.item(1, 'one')])); await worker.tick();
  assert.equal(f.tracks.length, 0);
  assert.equal(f.storage['playlist-requirements'][0].items[0].videoId, 'one');
  f.unavailable = false;
  await f.create().tick();
  assert.deepEqual(f.trackIds(), ['one']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('a lost add reply never enables duplicate copies, including after restart', async () => {
  const f = fixture(), worker = f.create(), requirement = f.command([f.item(1, 'one')]);
  f.lost = true;
  await worker.ensure(requirement); await worker.tick();
  assert.deepEqual(f.trackIds(), ['one']);
  const restarted = f.create();
  await restarted.tick();
  assert.deepEqual(f.trackIds(), ['one']);
  await restarted.ensure(requirement); await restarted.tick();
  assert.deepEqual(f.trackIds(), ['one']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('a rejected early recording does not prevent later recordings from being saved', async () => {
  const f = fixture(), worker = f.create();
  f.invalid = 'song-0';
  const items = Array.from({length: 101}, (_, i) => f.item(i + 1, `song-${i}`));
  await worker.ensure(f.command(items)); await worker.tick();
  assert(f.trackIds().includes('song-100'), 'the later independent batch must progress');
  assert.equal(f.tracks.length, 100, 'rejected multi-item batch must fall back to single-item adds in the same turn');
  assert.deepEqual(f.storage['playlist-requirements'], [],
    'single-item STATUS_FAILED settles without looping forever');
});

test('completion of a cancelled in-flight add cannot erase a newer playlist requirement', async () => {
  const f = fixture(), worker = f.create();
  let release;
  f.blockedEndpoint = '/browse/edit_playlist';
  f.blocked = new Promise(resolve => release = resolve);
  await worker.ensure(f.command([f.item(1, 'one')]));
  await new Promise(setImmediate);
  assert(f.calls.some(call => call.url.endsWith('/browse/edit_playlist')));
  await worker.ensure(f.command([]));
  await worker.ensure(f.command([f.item(2, 'two')]));
  release(); f.blocked = null;
  await worker.tick();
  assert.equal(f.storage['playlist-requirements'][0].items[0].videoId, 'two');
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['one', 'two']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('the production worker receives ensure-playlist-items over its socket with zero browse reads and no reply', async () => {
  const {loadWorker} = require('./extension_worker.cjs');
  const storage = {}, replies = [], fetched = [], tracks = [];
  const event = () => ({addListener() {}});
  let socket;
  class Socket {
    static OPEN = 1; static CLOSED = 3;
    constructor() {socket = this; this.readyState = Socket.OPEN;}
    send(data) {replies.push(JSON.parse(data));}
  }
  const chrome = {
    storage: {local: {async get(key) {return {[key]: storage[key]};},
      async set(values) {Object.assign(storage, structuredClone(values));}}},
    runtime: {onMessage: event(), onStartup: event(), onInstalled: event(),
      getManifest: () => ({version: 'test'}), getURL: name => `https://extension.test/${name}`},
    tabs: {async query() {return [{id: 7, url: 'https://music.youtube.com/'}];},
      async sendMessage() {return {ok: true, receiverRevision: 34, mainVersion: 4, mainRevision: 30, mainAgeMs: 0};},
      onRemoved: event(), onUpdated: event()},
    alarms: {create() {}, onAlarm: event()},
    scripting: {async executeScript() {return [{result: {ok: true}}];}},
  };
  const worker = loadWorker({chrome, WebSocket: Socket, URL, console, structuredClone,
    setTimeout() {}, clearTimeout() {}, fetch: async () => ({ok: false})});
  worker.requests.handle = async frame => {
    fetched.push(frame);
    assert(frame.url.endsWith('/browse/edit_playlist'));
    tracks.push(...frame.body.actions.map(action => action.addedVideoId));
    return {status: 200, body: JSON.stringify({
      status: 'STATUS_SUCCEEDED',
      playlistEditResults: frame.body.actions.map((a, i) => ({
        playlistEditVideoAddedResultData: {videoId: a.addedVideoId, setVideoId: `sv-${i}`},
      })),
    })};
  };
  await socket.onmessage({data: JSON.stringify({type: 'ensure-playlist-items', playlist: 'PL',
    context: {client: {clientName: 'WEB_REMIX'}, user: {onBehalfOfUser: 'account'}},
    items: [{recordingId: 1, videoId: 'one', videoIds: ['one']}]})});
  await worker.playlists.tick();
  assert.deepEqual(tracks, ['one']);
  assert.equal(fetched.length, 1, 'single write with zero browse reads');
  assert.deepEqual(replies, []);
  assert.deepEqual(storage['playlist-requirements'], []);
});

test('reusing an existing playlist job refreshes context and resets single-item mode', async () => {
  const f = fixture(), worker = f.create();
  f.storage['playlist-requirements'] = [{
    key: JSON.stringify(['account', 'PL']),
    playlist: 'PL',
    context: {client: {clientName: 'WEB_REMIX', clientVersion: 'old'}, user: {onBehalfOfUser: 'account'}},
    single: true,
    items: [f.item(1, 'one')],
  }];
  let release;
  f.blocked = new Promise(resolve => { release = resolve; });
  await worker.ensure({
    playlist: 'PL',
    context: {client: {clientName: 'WEB_REMIX', clientVersion: 'new'}, user: {onBehalfOfUser: 'account'}},
    items: [f.item(1, 'one'), f.item(2, 'two')],
  });
  const saved = f.storage['playlist-requirements'][0];
  assert.equal(saved.context.client.clientVersion, 'new');
  assert.equal(saved.single, undefined);
  release(); f.blocked = null;
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['one', 'two']);
  assert.equal(f.calls.length, 1);
});

test('On Air seed + stream switches remove discarded tracks and append new ones with zero browse reads', async () => {
  const f = fixture(), worker = f.create();
  // Seed song was created with playlist/create (already present on YouTube, no local handle).
  f.tracks.push('seed-0');
  await worker.ensure(f.command([
    f.item(1, 'seed-0'), f.item(2, 'old-1'), f.item(3, 'old-2'),
  ], {exact: true}));
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['seed-0', 'old-1', 'old-2']);
  assert.deepEqual(f.reconciled, ['PL']);

  // Stream switch after restart: persisted handles let us remove old-1 & old-2 and add new-1 & new-2 directly.
  f.calls.length = 0;
  f.reconciled.length = 0;
  const restarted = f.create();
  await restarted.ensure(f.command([
    f.item(1, 'seed-0'), f.item(4, 'new-1'), f.item(5, 'new-2'),
  ], {exact: true}));
  await restarted.tick();
  assert.deepEqual(f.trackIds(), ['seed-0', 'new-1', 'new-2']);
  assert.equal(f.calls.length, 2, 'one remove batch + one add batch, zero browse reads');
  assert.deepEqual(f.calls[0].body.actions.map(a => [a.action, a.removedVideoId]), [
    ['ACTION_REMOVE_VIDEO', 'old-1'], ['ACTION_REMOVE_VIDEO', 'old-2'],
  ]);
  assert.deepEqual(f.calls[1].body.actions.map(a => [a.action, a.addedVideoId]), [
    ['ACTION_ADD_VIDEO', 'new-1'], ['ACTION_ADD_VIDEO', 'new-2'],
  ]);
  assert.deepEqual(f.reconciled, ['PL']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('exact reconciliation reorders tracks using captured handles with zero browse reads', async () => {
  const f = fixture(), worker = f.create();
  f.tracks.push('seed');
  await worker.ensure(f.command([f.item(1, 'seed'), f.item(2, 'c'), f.item(3, 'b')], {exact: true}));
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['seed', 'c', 'b']);

  f.calls.length = 0;
  f.reconciled.length = 0;
  await worker.ensure(f.command([f.item(1, 'seed'), f.item(3, 'b'), f.item(2, 'c')], {exact: true}));
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['seed', 'b', 'c']);
  assert.equal(f.calls.length, 1);
  assert.equal(f.calls[0].body.actions[0].action, 'ACTION_MOVE_VIDEO_BEFORE');
  assert.deepEqual(f.reconciled, ['PL']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('missing handles for unknown pre-existing rows never stall appends or trigger browse reads', async () => {
  const f = fixture(), worker = f.create();
  // Simulate extension reinstall: YouTube already has keep + unknown-stale, local ledger is empty.
  f.tracks.push('keep', 'unknown-stale');
  await worker.ensure(f.command([f.item(1, 'keep'), f.item(2, 'fresh')], {exact: true}));
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['keep', 'unknown-stale', 'fresh']);
  assert.deepEqual(f.reconciled, ['PL']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('permanently failing playlist requirement expires after bounded attempts instead of looping forever', async () => {
  const f = fixture(), worker = f.create();
  f.unavailable = true;
  await worker.ensure(f.command([f.item(1, 'one')]));
  for (let i = 0; i < 15; i++) await worker.tick();
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('control frames serialize so navigate cannot wipe a following radio-session or override pause-for-tv', async () => {
  const {loadWorker} = require('./extension_worker.cjs');
  const storage = {}, replies = [], events = [];
  const event = () => ({addListener() {}});
  let socket, releaseFirstStorage;
  let storageWrites = 0;
  class Socket {
    static OPEN = 1; static CLOSED = 3;
    constructor() {socket = this; this.readyState = Socket.OPEN;}
    send(data) {replies.push(JSON.parse(data));}
  }
  const chrome = {
    storage: {local: {
      async get(key) {return {[key]: storage[key]};},
      async set(values) {
        storageWrites++;
        if (storageWrites === 1) await new Promise(resolve => { releaseFirstStorage = resolve; });
        Object.assign(storage, structuredClone(values));
      },
    }},
    runtime: {onMessage: event(), onStartup: event(), onInstalled: event(),
      getManifest: () => ({version: 'test'}), getURL: name => `https://extension.test/${name}`},
    tabs: {
      async query() {return [{id: 7, url: 'https://music.youtube.com/watch?v=old'}];},
      async get(id) {return {id, url: 'https://music.youtube.com/watch?v=old'};},
      async update(id, props) {events.push(['update', props.url]); return {id, url: props.url};},
      async sendMessage(_id, msg) {
        events.push(['msg', msg.type]);
        if (msg.type === 'pause-for-tv') return {ok: true, paused: true};
        return {ok: true, receiverRevision: 34, mainVersion: 4, mainRevision: 30, mainAgeMs: 0};
      },
      onRemoved: event(), onUpdated: event(),
    },
    alarms: {create() {}, onAlarm: event()},
    scripting: {async executeScript() {return [{result: {ok: true, playback_synced: true}}];}},
  };
  loadWorker({chrome, WebSocket: Socket, URL, console, structuredClone,
    setTimeout() {}, clearTimeout() {}, fetch: async () => ({ok: false})});

  const nav = socket.onmessage({data: JSON.stringify({type: 'navigate', url: 'https://music.youtube.com/watch?v=new1'})});
  const radio = socket.onmessage({data: JSON.stringify({type: 'radio-session', playlist: 'PL', videoIds: ['new1'], refresh: true})});
  await new Promise(setImmediate);
  releaseFirstStorage();
  await Promise.all([nav, radio]);
  assert(events.some(e => e[0] === 'update' && e[1].includes('new1')));

  storageWrites = 0;
  const nav2 = socket.onmessage({data: JSON.stringify({type: 'navigate', url: 'https://music.youtube.com/watch?v=new2'})});
  const pause = socket.onmessage({data: JSON.stringify({id: 42, type: 'pause-for-tv'})});
  await new Promise(setImmediate);
  releaseFirstStorage();
  await Promise.all([nav2, pause]);
  const reply = replies.find(r => r.id === 42);
  assert(reply && JSON.parse(reply.body).paused === true);
  assert.equal(storage['navigation-intent'] ?? null, null);
});

test('superseding exact requirement during an in-flight write rescans immediately without timer delay', async () => {
  const f = fixture(), worker = f.create();
  let release;
  f.blocked = new Promise(resolve => { release = resolve; });
  f.blockedEndpoint = '/browse/edit_playlist';
  const firstEnsure = worker.ensure(f.command([f.item(1, 'keep'), f.item(2, 'mid')], {exact: true}));
  await new Promise(setImmediate);
  await worker.ensure(f.command([f.item(1, 'keep'), f.item(3, 'final')], {exact: true}));
  f.blocked = null;
  release();
  await firstEnsure;
  await worker.tick();
  assert.equal(f.timerDelays[0], 0, 'superseded in-flight job must reschedule at 0ms instead of 5000ms backoff');
  await worker.tick();
  assert(f.trackIds().includes('keep') && f.trackIds().includes('final'));
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('onReconciled passes forceRefresh=true into radio_session.js on the matching playlist', async () => {
  const {loadWorker} = require('./extension_worker.cjs');
  const storage = {}, updateArgs = [];
  const event = () => ({addListener() {}});
  let socket;
  class Socket {
    static OPEN = 1; static CLOSED = 3;
    constructor() {socket = this; this.readyState = Socket.OPEN;}
    send() {}
  }
  const chrome = {
    storage: {local: {
      async get(key) {return {[key]: structuredClone(storage[key])};},
      async set(values) {Object.assign(storage, structuredClone(values));},
    }},
    runtime: {onMessage: event(), onStartup: event(), onInstalled: event(),
      getManifest: () => ({version: 'test'}), getURL: name => `https://extension.test/${name}`},
    tabs: {
      async query() {return [{id: 7, url: 'https://music.youtube.com/watch?v=keep&list=PL'}];},
      async get(id) {return {id, url: 'https://music.youtube.com/watch?v=keep&list=PL'};},
      async sendMessage() {return {ok: true, receiverRevision: 34, mainVersion: 4, mainRevision: 30, mainAgeMs: 0};},
      onRemoved: event(), onUpdated: event(),
    },
    alarms: {create() {}, onAlarm: event()},
    scripting: {async executeScript({args}) {
      if (args) updateArgs.push(structuredClone(args[0]));
      return [{result: {ok: true, playback_synced: false}}];
    }},
  };
  const worker = loadWorker({chrome, WebSocket: Socket, URL, console, structuredClone,
    setTimeout() {}, clearTimeout() {}, fetch: async () => ({ok: false})});
  worker.requests.handle = async frame => {
    assert(frame.url.endsWith('/browse/edit_playlist'));
    return {status: 200, body: JSON.stringify({
      status: 'STATUS_SUCCEEDED',
      playlistEditResults: frame.body.actions.map((a, i) => ({
        playlistEditVideoAddedResultData: {videoId: a.addedVideoId, setVideoId: `sv-${i}`},
      })),
    })};
  };
  await socket.onmessage({data: JSON.stringify({type: 'radio-session', playlist: 'PL',
    videoIds: ['keep', 'fresh'], refresh: true})});
  await socket.onmessage({data: JSON.stringify({type: 'ensure-playlist-items', playlist: 'PL', exact: true,
    context: {client: {clientName: 'WEB_REMIX'}, user: {onBehalfOfUser: 'account'}},
    items: [{recordingId: 1, videoId: 'keep', videoIds: ['keep']}, {recordingId: 2, videoId: 'fresh', videoIds: ['fresh']}]})});
  await worker.playlists.tick();
  await new Promise(setImmediate);
  assert(updateArgs.some(arg => arg.playlist === 'PL' && arg.forceRefresh === true),
    'onReconciled must trigger radio_session.js with forceRefresh: true');
});

test('backed-off non-exact playlist failures do not block an exact On Air switch', async () => {
  const f = fixture(), worker = f.create();
  f.unavailable = true;
  await worker.ensure(f.command([f.item(1, 'mix-song')], {playlist: 'PL_MIX'}));
  await worker.tick();
  assert.equal(f.storage['playlist-requirements'].length, 1);
  assert.equal(f.storage['playlist-requirements'][0].attempts, 1);

  f.unavailable = false;
  f.calls.length = 0;
  await worker.ensure(f.command([f.item(1, 'keep'), f.item(2, 'new-next')], {playlist: 'PL_RADIO', exact: true}));
  await new Promise(setImmediate);
  await new Promise(setImmediate);
  assert(!f.calls.some(call => call.body?.playlistId === 'PL_MIX'),
    'backed-off failing Mix Tape job must not run during an exact On Air switch');
  assert.deepEqual(f.trackIds(), ['keep', 'new-next']);
  assert.deepEqual(f.reconciled, ['PL_RADIO']);
});

test('radio session defers premature refresh while fresh exact edit is pending and polls fast after onReconciled', async () => {
  const {loadWorker} = require('./extension_worker.cjs');
  const storage = {}, updateArgs = [], delays = [];
  const event = () => ({addListener() {}});
  let socket, releaseEdit;
  class Socket {
    static OPEN = 1; static CLOSED = 3;
    constructor() {socket = this; this.readyState = Socket.OPEN;}
    send() {}
  }
  const chrome = {
    storage: {local: {
      async get(key) {return {[key]: structuredClone(storage[key])};},
      async set(values) {Object.assign(storage, structuredClone(values));},
    }},
    runtime: {onMessage: event(), onStartup: event(), onInstalled: event(),
      getManifest: () => ({version: 'test'}), getURL: name => `https://extension.test/${name}`},
    tabs: {
      async query() {return [{id: 7, url: 'https://music.youtube.com/watch?v=keep&list=PL'}];},
      async get(id) {return {id, url: 'https://music.youtube.com/watch?v=keep&list=PL'};},
      async sendMessage() {return {ok: true, receiverRevision: 34, mainVersion: 4, mainRevision: 30, mainAgeMs: 0};},
      onRemoved: event(), onUpdated: event(),
    },
    alarms: {create() {}, onAlarm: event()},
    scripting: {async executeScript({args}) {
      if (args) updateArgs.push(structuredClone(args[0]));
      return [{result: {ok: true, playback_synced: false}}];
    }},
  };
  const worker = loadWorker({chrome, WebSocket: Socket, URL, console, structuredClone,
    setTimeout(fn, delay) { delays.push(delay); return delays.length; },
    clearTimeout() {}, fetch: async () => ({ok: false})});
  worker.requests.handle = async frame => {
    assert(frame.url.endsWith('/browse/edit_playlist'));
    await new Promise(resolve => { releaseEdit = resolve; });
    return {status: 200, body: JSON.stringify({
      status: 'STATUS_SUCCEEDED',
      playlistEditResults: frame.body.actions.map((a, i) => ({
        playlistEditVideoAddedResultData: {videoId: a.addedVideoId, setVideoId: `sv-${i}`},
      })),
    })};
  };
  await socket.onmessage({data: JSON.stringify({type: 'ensure-playlist-items', playlist: 'PL', exact: true,
    context: {client: {clientName: 'WEB_REMIX'}, user: {onBehalfOfUser: 'account'}},
    items: [{recordingId: 1, videoId: 'keep', videoIds: ['keep']}, {recordingId: 2, videoId: 'fresh', videoIds: ['fresh']}]})});
  await new Promise(setImmediate);
  await socket.onmessage({data: JSON.stringify({type: 'radio-session', playlist: 'PL',
    videoIds: ['keep', 'fresh'], refresh: true})});
  assert.equal(updateArgs.length, 1);
  assert.equal(updateArgs[0].refresh, false);
  assert.equal(updateArgs[0].forceRefresh, false);

  delays.length = 0;
  releaseEdit();
  await worker.playlists.tick();
  await new Promise(setImmediate);
  const forced = updateArgs.find(arg => arg.playlist === 'PL' && arg.refresh === true && arg.forceRefresh === true);
  assert(forced, 'onReconciled must immediately fire refresh=true with forceRefresh=true');
  assert(delays.some(delay => delay === 400), `expected fast 400ms follow-up poll, got ${JSON.stringify(delays)}`);
});

test('identical exact requirement arriving during an in-flight write does not cancel or restart it', async () => {
  const f = fixture(), worker = f.create();
  let release;
  f.blocked = new Promise(resolve => { release = resolve; });
  f.blockedEndpoint = '/browse/edit_playlist';
  const req = f.command([f.item(1, 'keep'), f.item(2, 'new1')], {exact: true});
  const firstEnsure = worker.ensure(req);
  await new Promise(setImmediate);
  await worker.ensure(req);
  f.blocked = null;
  release();
  await firstEnsure;
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['keep', 'new1']);
  assert.equal(f.calls.length, 1, 'identical exact frame must not force a second write');
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('settled playlist without remote mutation clears premature 8s radio refresh cooldown', async () => {
  const {loadWorker} = require('./extension_worker.cjs');
  const storage = {}, commands = [];
  const event = () => ({addListener() {}});
  let socket, clock = 10000;
  let playlist = 'PL', nativeIds = ['keep'], remoteIds = ['keep', 'already'];
  const watch = {videoId: 'keep', playlistId: 'PL'};
  const app = {polymerController: {
    getState: () => ({playerPage: {playerPageWatchNextResponse: {currentVideoEndpoint: {watchEndpoint: watch}}}}),
    handleQueueUpdateCommand(cmd) {
      commands.push(cmd);
      nativeIds = [...remoteIds];
    },
  }};
  const api = {getVideoData: () => ({video_id: 'keep'}), getPlaylistId: () => playlist};
  const queue = {queue: {store: {store: {getState: () => ({queue: {selectedItemIndex: 0, items: nativeIds.map(
    (videoId, index) => ({playlistPanelVideoRenderer: {videoId, navigationEndpoint: {watchEndpoint: {
      videoId, playlistId: playlist, index}}}}))}})}}}};
  const main = vm.createContext({
    URL, URLSearchParams, AbortController, HTMLElement: class {},
    Date: class extends Date { static now() { return clock; } },
    window: {addEventListener() {}, performance: {getEntriesByType: () => []}},
    location: {href: 'https://music.youtube.com/watch?v=keep&list=PL', origin: 'https://music.youtube.com'},
    document: {addEventListener() {}, querySelectorAll: () => [], querySelector: selector => ({
      'ytmusic-app': app, 'ytmusic-player-queue': queue, '#movie_player': api,
      video: {paused: false, currentTime: 5, duration: 180},
    }[selector] || null)},
  });
  class Socket {
    static OPEN = 1; static CLOSED = 3;
    constructor() {socket = this; this.readyState = Socket.OPEN;}
    send() {}
  }
  const chrome = {
    storage: {local: {
      async get(key) {return {[key]: structuredClone(storage[key])};},
      async set(values) {Object.assign(storage, structuredClone(values));},
    }},
    runtime: {onMessage: event(), onStartup: event(), onInstalled: event(),
      getManifest: () => ({version: 'test'}), getURL: name => `https://extension.test/${name}`},
    tabs: {
      async query() {return [{id: 7, url: 'https://music.youtube.com/watch?v=keep&list=PL'}];},
      async get(id) {return {id, url: 'https://music.youtube.com/watch?v=keep&list=PL'};},
      async sendMessage() {return {ok: true, receiverRevision: 34, mainVersion: 4, mainRevision: 30, mainAgeMs: 0};},
      onRemoved: event(), onUpdated: event(),
    },
    alarms: {create() {}, onAlarm: event()},
    scripting: {async executeScript({files, args}) {
      if (files) {
        if (!main.window.__tcRadioSession) {
          vm.runInContext(fs.readFileSync('extension/radio_session.js', 'utf8'), main);
        }
        return [];
      }
      return [{result: main.window.__tcRadioSession.update(args[0])}];
    }},
  };
  // Pre-seed local ledger so ensure-playlist-items sees remote already matches (mutated === false -> onSettled).
  storage['playlist-handles'] = [{
    key: JSON.stringify(['account', 'PL']),
    rows: [
      {videoId: 'keep', setVideoId: 'sv-1', matchIds: ['keep']},
      {videoId: 'already', setVideoId: 'sv-2', matchIds: ['already']},
    ],
  }];
  // Simulate an earlier pre-sync refresh attempt when remote only had ['keep'], arming the 8000ms cooldown.
  remoteIds = ['keep'];
  const worker = loadWorker({chrome, WebSocket: Socket, URL, console, structuredClone,
    Date: class extends Date { static now() { return clock; } },
    setTimeout: () => 1, clearTimeout() {}, fetch: async () => ({ok: false})});
  worker.requests.handle = async () => { throw Error('unexpected remote playlist write'); };

  await socket.onmessage({data: JSON.stringify({type: 'radio-session', playlist: 'PL',
    videoIds: ['keep', 'already'], refresh: true})});
  assert.equal(commands.length, 1, 'initial premature refresh fires and arms 8s cooldown');
  assert.deepEqual(nativeIds, ['keep']);

  // 500ms later (well inside the 8000ms cooldown), remote already reflects ['keep', 'already']
  // and ensure-playlist-items settles with mutated === false.
  clock += 500;
  remoteIds = ['keep', 'already'];
  await socket.onmessage({data: JSON.stringify({type: 'ensure-playlist-items', playlist: 'PL', exact: true,
    context: {client: {clientName: 'WEB_REMIX'}, user: {onBehalfOfUser: 'account'}},
    items: [
      {recordingId: 1, videoId: 'keep', videoIds: ['keep']},
      {recordingId: 2, videoId: 'already', videoIds: ['already']},
    ]})});
  await worker.playlists.tick();
  await new Promise(setImmediate);
  await new Promise(setImmediate);

  assert.equal(commands.length, 2, 'onSettled for unsynced active radio playlist must bypass 8s cooldown');
  assert.deepEqual(nativeIds, ['keep', 'already']);
});
