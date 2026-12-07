const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function first(videos, continuation) {
  const contents = videos.map(videoId => ({playlistVideoRenderer: {videoId}}));
  if (continuation) contents.push({continuationItemRenderer: {
    continuationEndpoint: {continuationCommand: {token: continuation}}}});
  return {contents: {twoColumnBrowseResultsRenderer: {tabs: [{tabRenderer: {
    content: {sectionListRenderer: {contents: [{itemSectionRenderer: {contents: [
      {playlistVideoListRenderer: {playlistId: 'PL', contents}},
    ]}}]}}}}]}}};
}

function fixture() {
  const storage = {}, timers = new Map(), tracks = [], calls = [];
  let serial = 0, stale = false, unavailable = false, lost = false, blocked, blockedEndpoint, invalid, browseReply;
  const context = vm.createContext({structuredClone, URL, console,
    setTimeout(fn) {timers.set(++serial, fn); return serial;}, clearTimeout(id) {timers.delete(id);},
    chrome: {storage: {local: {
      async get(key) {return {[key]: structuredClone(storage[key])};},
      async set(values) {Object.assign(storage, structuredClone(values));},
    }}},
  });
  vm.runInContext(fs.readFileSync('extension/worker/playlists.js', 'utf8'), context);
  const requests = {async handle(frame) {
    calls.push(structuredClone(frame));
    if (blocked && (!blockedEndpoint || frame.url.endsWith(blockedEndpoint))) await blocked;
    if (unavailable) return {status: 0, body: '{}'};
    assert.equal(frame.body.context.user.onBehalfOfUser, 'account');
    if (frame.url.endsWith('/browse')) {
      if (browseReply) return {status: 200, body: JSON.stringify(browseReply)};
      const data = frame.body.continuation
        ? {onResponseReceivedActions: [{appendContinuationItemsAction: {
          continuationItems: [{playlistVideoRenderer: {videoId: 'alternate'}}]}}]}
        : first(stale ? [] : tracks, tracks.includes('alternate') ? 'next' : null);
      return {status: 200, body: JSON.stringify(data)};
    }
    assert(frame.url.endsWith('/browse/edit_playlist'));
    const actions = frame.body.actions;
    assert(actions.every(action => !('dedupeOption' in action)), 'duplicate override must never be set');
    if (actions.some(action => tracks.includes(action.addedVideoId) || action.addedVideoId === invalid))
      return {status: 200, body: '{"status":"STATUS_FAILED"}'};
    tracks.push(...actions.map(action => action.addedVideoId));
    if (lost) {lost = false; return {status: 0, body: '{}'};}
    return {status: 200, body: '{"status":"STATUS_SUCCEEDED"}'};
  }};
  const create = () => vm.runInContext('createPlaylistRequirements', context)({
    requests, origin: 'https://music.youtube.com'});
  const command = items => ({playlist: 'PL', context: {client: {clientName: 'WEB_REMIX'},
    user: {onBehalfOfUser: 'account'}}, items});
  const item = (recordingId, videoId, videoIds = [videoId]) => ({recordingId, videoId, videoIds});
  return {storage, tracks, calls, create, command, item,
    set stale(value) {stale = value;}, set unavailable(value) {unavailable = value;},
    set lost(value) {lost = value;}, set blocked(value) {blocked = value;},
    set blockedEndpoint(value) {blockedEndpoint = value;}, set invalid(value) {invalid = value;},
    set browseReply(value) {browseReply = value;}};
}

test('dispatch returns while browser work is held; all pages and recording aliases prevent a second copy', async () => {
  const f = fixture(), worker = f.create();
  f.tracks.push('alternate');
  let release;
  f.blocked = new Promise(resolve => release = resolve);
  await worker.ensure(f.command([f.item(1, 'preferred', ['preferred', 'alternate'])]));
  await new Promise(setImmediate);
  assert.equal(f.calls.length, 1);
  assert.equal(f.calls[0].body.context.client.clientName, 'WEB');
  assert.equal(f.storage['playlist-requirements'].length, 1);
  release(); f.blocked = null;
  await worker.tick();
  assert.deepEqual(f.tracks, ['alternate']);
  assert.equal(f.calls.filter(call => call.url.endsWith('/browse/edit_playlist')).length, 0);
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
  assert.deepEqual(f.tracks, ['one']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('a lost add reply and stale reads never enable duplicate copies, including after restart', async () => {
  const f = fixture(), worker = f.create(), requirement = f.command([f.item(1, 'one')]);
  f.lost = true; f.stale = true;
  await worker.ensure(requirement); await worker.tick();
  assert.deepEqual(f.tracks, ['one']);
  const restarted = f.create();
  await restarted.tick();
  assert.deepEqual(f.tracks, ['one']);
  f.stale = false;
  await restarted.tick();
  await restarted.ensure(requirement); await restarted.tick();
  assert.deepEqual(f.tracks, ['one']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('a rejected early recording does not prevent later recordings from being saved', async () => {
  const f = fixture(), worker = f.create();
  f.invalid = 'song-0';
  const items = Array.from({length: 101}, (_, i) => f.item(i + 1, `song-${i}`));
  await worker.ensure(f.command(items)); await worker.tick();
  assert(f.tracks.includes('song-100'), 'the later independent batch must progress');
  await worker.tick();
  assert.equal(f.tracks.length, 100);
  assert.deepEqual(f.storage['playlist-requirements'][0].items.map(item => item.videoId), ['song-0']);
  f.invalid = null;
  await f.create().tick();
  assert.equal(f.tracks.length, 101);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('a newer playlist replaces unfinished additions while the old read is pending', async () => {
  const f = fixture(), worker = f.create();
  let release;
  f.blocked = new Promise(resolve => release = resolve);
  await worker.ensure(f.command([f.item(1, 'one')]));
  await new Promise(setImmediate);
  await worker.ensure(f.command([f.item(2, 'two')]));
  release(); f.blocked = null;
  await worker.tick();
  assert.deepEqual(f.tracks, ['two']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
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
  assert.deepEqual(f.tracks, ['one', 'two']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('an incomplete or wrong playlist read never licenses an add', async () => {
  const f = fixture(), worker = f.create();
  for (const reply of [
    first([], 'loop'),
    {contents: {unrelatedSidebar: {playlistVideoListRenderer: {playlistId: 'PL', contents: []}}}},
    first([]),
  ]) {
    if (!reply.contents.unrelatedSidebar && !JSON.stringify(reply).includes('loop'))
      reply.contents.twoColumnBrowseResultsRenderer.tabs[0].tabRenderer.content.sectionListRenderer
        .contents[0].itemSectionRenderer.contents[0].playlistVideoListRenderer.playlistId = 'OTHER';
    f.browseReply = reply;
    await worker.ensure(f.command([f.item(1, 'one')])); await worker.tick();
    assert.deepEqual(f.tracks, []);
    assert.equal(f.storage['playlist-requirements'][0].items[0].videoId, 'one');
  }
  assert.equal(f.calls.filter(call => call.url.endsWith('/browse/edit_playlist')).length, 0);
  f.browseReply = null;
  await worker.tick();
  assert.deepEqual(f.tracks, ['one']);
});

test('the modern playlist view recognizes another source of the recording', async () => {
  const f = fixture(), worker = f.create();
  f.tracks.push('alternate');
  const response = first([]);
  response.header = {playlistHeaderRenderer: {playlistId: 'PL'}};
  response.contents.twoColumnBrowseResultsRenderer.tabs[0].tabRenderer.content.sectionListRenderer
    .contents[0].itemSectionRenderer.contents = [{lockupViewModel: {
      contentId: 'alternate', contentType: 'LOCKUP_CONTENT_TYPE_VIDEO',
      rendererContext: {commandContext: {onTap: {innertubeCommand: {
        watchEndpoint: {videoId: 'alternate', playlistId: 'PL'}}}}},
    }}];
  f.browseReply = response;
  await worker.ensure(f.command([f.item(1, 'preferred', ['preferred', 'alternate'])])); await worker.tick();
  assert.deepEqual(f.tracks, ['alternate']);
  assert.equal(f.calls.filter(call => call.url.endsWith('/browse/edit_playlist')).length, 0);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('the production worker receives the command over its socket and sends no acknowledgement', async () => {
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
      async sendMessage() {return {ok: true, receiverRevision: 10, mainVersion: 4, mainRevision: 10, mainAgeMs: 0};},
      onRemoved: event(), onUpdated: event()},
    alarms: {create() {}, onAlarm: event()},
    scripting: {async executeScript() {return [{result: {ok: true}}];}},
  };
  const worker = loadWorker({chrome, WebSocket: Socket, URL, console, structuredClone,
    setTimeout() {}, clearTimeout() {}, fetch: async () => ({ok: false})});
  worker.requests.handle = async frame => {
    fetched.push(frame);
    if (frame.url.endsWith('/browse')) return {status: 200, body: JSON.stringify(first(tracks))};
    tracks.push(...frame.body.actions.map(action => action.addedVideoId));
    return {status: 200, body: '{"status":"STATUS_SUCCEEDED"}'};
  };
  await socket.onmessage({data: JSON.stringify({type: 'ensure-playlist-items', playlist: 'PL',
    context: {client: {clientName: 'WEB_REMIX'}, user: {onBehalfOfUser: 'account'}},
    items: [{recordingId: 1, videoId: 'one', videoIds: ['one']}]})});
  await worker.playlists.tick();
  assert.deepEqual(tracks, ['one']);
  assert.equal(fetched.length, 2);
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
  assert.deepEqual(f.tracks, ['one', 'two']);
  const edits = f.calls.filter(call => call.url.endsWith('/browse/edit_playlist'));
  assert.equal(edits.length, 1);
});
