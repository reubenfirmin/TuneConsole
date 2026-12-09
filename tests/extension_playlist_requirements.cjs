const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function first(videos, continuation) {
  const contents = videos.map((entry, idx) => {
    const videoId = typeof entry === 'string' ? entry : entry.videoId;
    const setVideoId = typeof entry === 'string' ? `set-${videoId}-${idx}` : entry.setVideoId;
    return {playlistVideoRenderer: {videoId, ...(setVideoId ? {setVideoId} : {})}};
  });
  if (continuation) contents.push({continuationItemRenderer: {
    continuationEndpoint: {continuationCommand: {token: continuation}}}});
  return {contents: {twoColumnBrowseResultsRenderer: {tabs: [{tabRenderer: {
    content: {sectionListRenderer: {contents: [{itemSectionRenderer: {contents: [
      {playlistVideoListRenderer: {playlistId: 'PL', contents}},
    ]}}]}}}}]}}};
}

function fixture() {
  const storage = {}, timers = new Map(), timerDelays = [], tracks = [], calls = [], reconciled = [];
  let serial = 0, nextHandle = 0, stale = false, unavailable = false, lost = false, blocked, blockedEndpoint, invalid, browseReply, musicReply;
  const entryFor = videoId => ({videoId, setVideoId: `h-${++nextHandle}`});
  const trackIds = () => tracks.map(t => typeof t === 'string' ? t : t.videoId);
  const ensureEntries = () => {
    for (let i = 0; i < tracks.length; i++) {
      if (typeof tracks[i] === 'string') tracks[i] = entryFor(tracks[i]);
    }
  };
  const context = vm.createContext({structuredClone, URL, console,
    setTimeout(fn, ms) {timerDelays.push(ms); timers.set(++serial, fn); return serial;}, clearTimeout(id) {timers.delete(id);},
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
      if (frame.body.context.client.clientName !== 'WEB') {
        if (musicReply) {
          return {status: 200, body: JSON.stringify(typeof musicReply === 'function' ? musicReply() : musicReply)};
        }
        if (!browseReply) {
          ensureEntries();
          return {status: 200, body: JSON.stringify({contents: {twoColumnBrowseResultsRenderer: {secondaryContents: {
            sectionListRenderer: {contents: [{musicPlaylistShelfRenderer: {contents: (stale ? [] : tracks).map(t => ({
              musicResponsiveListItemRenderer: {
                playlistItemData: {videoId: t.videoId, playlistSetVideoId: t.setVideoId},
                menu: {menuRenderer: {items: [{menuServiceItemRenderer: {serviceEndpoint: {playlistEditEndpoint: {
                  actions: [{action: 'ACTION_REMOVE_VIDEO', setVideoId: t.setVideoId, removedVideoId: t.videoId}],
                }}}}]}},
              },
            }))}}]}}}}})};
        }
      }
      if (browseReply) return {status: 200, body: JSON.stringify(browseReply)};
      ensureEntries();
      const ids = trackIds();
      const data = frame.body.continuation
        ? {onResponseReceivedActions: [{appendContinuationItemsAction: {
          continuationItems: [{playlistVideoRenderer: {videoId: 'alternate', setVideoId: 'h-alt'}}]}}]}
        : first(stale ? [] : tracks, ids.includes('alternate') ? 'next' : null);
      return {status: 200, body: JSON.stringify(data)};
    }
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
    for (const action of actions) {
      if (action.action === 'ACTION_ADD_VIDEO') {
        tracks.push(entryFor(action.addedVideoId));
      } else if (action.action === 'ACTION_REMOVE_VIDEO') {
        const idx = tracks.findIndex(t => t.setVideoId === action.setVideoId);
        assert(idx >= 0, `missing setVideoId ${action.setVideoId}`);
        tracks.splice(idx, 1);
      } else if (action.action === 'ACTION_MOVE_VIDEO_BEFORE') {
        const from = tracks.findIndex(t => t.setVideoId === action.setVideoId);
        assert(from >= 0, `missing move setVideoId ${action.setVideoId}`);
        const [moved] = tracks.splice(from, 1);
        const to = tracks.findIndex(t => t.setVideoId === action.movedSetVideoIdSuccessor);
        assert(to >= 0, `missing successor ${action.movedSetVideoIdSuccessor}`);
        tracks.splice(to, 0, moved);
      }
    }
    if (lost) {lost = false; return {status: 0, body: '{}'};}
    return {status: 200, body: '{"status":"STATUS_SUCCEEDED"}'};
  }};
  const create = () => vm.runInContext('createPlaylistRequirements', context)({
    requests, origin: 'https://music.youtube.com', onReconciled: playlist => reconciled.push(playlist)});
  const command = (items, extra = {}) => ({playlist: 'PL', context: {client: {clientName: 'WEB_REMIX'},
    user: {onBehalfOfUser: 'account'}}, items, ...extra});
  const item = (recordingId, videoId, videoIds = [videoId]) => ({recordingId, videoId, videoIds});
  return {storage, tracks, trackIds, calls, reconciled, timerDelays, create, command, item,
    set stale(value) {stale = value;}, set unavailable(value) {unavailable = value;},
    set lost(value) {lost = value;}, set blocked(value) {blocked = value;},
    set blockedEndpoint(value) {blockedEndpoint = value;}, set invalid(value) {invalid = value;},
    set browseReply(value) {browseReply = value;}, set musicReply(value) {musicReply = value;}};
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
  assert.deepEqual(f.trackIds(), ['alternate']);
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
  assert.deepEqual(f.trackIds(), ['one']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('a lost add reply and stale reads never enable duplicate copies, including after restart', async () => {
  const f = fixture(), worker = f.create(), requirement = f.command([f.item(1, 'one')]);
  f.lost = true; f.stale = true;
  await worker.ensure(requirement); await worker.tick();
  assert.deepEqual(f.trackIds(), ['one']);
  const restarted = f.create();
  await restarted.tick();
  assert.deepEqual(f.trackIds(), ['one']);
  f.stale = false;
  await restarted.tick();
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
  assert.deepEqual(f.trackIds(), ['two']);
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
  assert.deepEqual(f.trackIds(), ['one', 'two']);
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
    assert.deepEqual(f.trackIds(), []);
    assert.equal(f.storage['playlist-requirements'][0].items[0].videoId, 'one');
  }
  assert.equal(f.calls.filter(call => call.url.endsWith('/browse/edit_playlist')).length, 0);
  f.browseReply = null;
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['one']);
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
  assert.deepEqual(f.trackIds(), ['alternate']);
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
  assert.deepEqual(f.trackIds(), ['one', 'two']);
  const edits = f.calls.filter(call => call.url.endsWith('/browse/edit_playlist'));
  assert.equal(edits.length, 1);
});

test('exact reconciliation removes discarded stream-switch tracks before adding new ones and triggers onReconciled', async () => {
  const f = fixture(), worker = f.create();
  f.tracks.push('played-0', 'played-1', 'played-2', 'old-3', 'old-4');
  await worker.ensure(f.command([
    f.item(1, 'played-0'), f.item(2, 'played-1'), f.item(3, 'played-2'),
    f.item(4, 'new-3'), f.item(5, 'new-4'),
  ], {exact: true}));
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['played-0', 'played-1', 'played-2', 'new-3', 'new-4']);
  const edits = f.calls.filter(call => call.url.endsWith('/browse/edit_playlist'));
  assert.equal(edits.length, 2);
  assert.deepEqual(edits[0].body.actions.map(a => [a.action, a.removedVideoId]), [
    ['ACTION_REMOVE_VIDEO', 'old-3'], ['ACTION_REMOVE_VIDEO', 'old-4'],
  ]);
  assert.deepEqual(edits[1].body.actions.map(a => [a.action, a.addedVideoId]), [
    ['ACTION_ADD_VIDEO', 'new-3'], ['ACTION_ADD_VIDEO', 'new-4'],
  ]);
  assert.deepEqual(f.reconciled, ['PL']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('exact reconciliation falls back to WEB_REMIX handles when lockupViewModel omits setVideoId', async () => {
  const f = fixture(), worker = f.create();
  f.tracks.push(
    {videoId: 'keep', setVideoId: 'sv-keep'},
    {videoId: 'stale', setVideoId: 'sv-stale'},
  );
  const lockupReply = first([]);
  lockupReply.header = {playlistHeaderRenderer: {playlistId: 'PL'}};
  lockupReply.contents.twoColumnBrowseResultsRenderer.tabs[0].tabRenderer.content.sectionListRenderer
    .contents[0].itemSectionRenderer.contents = ['keep', 'stale'].map(videoId => ({lockupViewModel: {
      contentId: videoId, contentType: 'LOCKUP_CONTENT_TYPE_VIDEO',
      rendererContext: {commandContext: {onTap: {innertubeCommand: {
        watchEndpoint: {videoId, playlistId: 'PL'}}}}},
    }}));
  f.browseReply = lockupReply;
  f.musicReply = () => ({contents: {twoColumnBrowseResultsRenderer: {secondaryContents: {
    sectionListRenderer: {contents: [{musicPlaylistShelfRenderer: {contents: f.tracks.map(t => ({
      musicResponsiveListItemRenderer: {
        playlistItemData: {videoId: t.videoId, playlistSetVideoId: t.setVideoId},
        menu: {menuRenderer: {items: [{menuServiceItemRenderer: {serviceEndpoint: {playlistEditEndpoint: {
          actions: [{action: 'ACTION_REMOVE_VIDEO', setVideoId: t.setVideoId, removedVideoId: t.videoId}],
        }}}}]}},
      },
    }))}}]}}}}});
  await worker.ensure(f.command([f.item(1, 'keep')], {exact: true}));
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['keep']);
  assert.equal(f.calls.filter(c => c.url.endsWith('/browse') && c.body.context.client.clientName === 'WEB_REMIX').length, 1);
  assert.deepEqual(f.reconciled, ['PL']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('exact reconciliation reorders out-of-order tracks with ACTION_MOVE_VIDEO_BEFORE', async () => {
  const f = fixture(), worker = f.create();
  f.tracks.push('a', 'c', 'b');
  await worker.ensure(f.command([f.item(1, 'a'), f.item(2, 'b'), f.item(3, 'c')], {exact: true}));
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['a', 'b', 'c']);
  const edits = f.calls.filter(call => call.url.endsWith('/browse/edit_playlist'));
  assert.equal(edits.length, 1);
  assert.equal(edits[0].body.actions[0].action, 'ACTION_MOVE_VIDEO_BEFORE');
  assert.deepEqual(f.reconciled, ['PL']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('exact reconciliation preserves deliberate repeats without sending DEDUPE_OPTION_SKIP', async () => {
  const f = fixture(), worker = f.create();
  f.tracks.push('one', 'two', 'one');
  await worker.ensure(f.command([f.item(1, 'one'), f.item(2, 'two'), f.item(1, 'one')], {exact: true}));
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['one', 'two', 'one']);
  assert.equal(f.calls.filter(call => call.url.endsWith('/browse/edit_playlist')).length, 0);
  assert.deepEqual(f.reconciled, []);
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
        return {ok: true, receiverRevision: 11, mainVersion: 4, mainRevision: 11, mainAgeMs: 0};
      },
      onRemoved: event(), onUpdated: event(),
    },
    alarms: {create() {}, onAlarm: event()},
    scripting: {async executeScript() {return [{result: {ok: true, playback_synced: true}}];}},
  };
  loadWorker({chrome, WebSocket: Socket, URL, console, structuredClone,
    setTimeout() {}, clearTimeout() {}, fetch: async () => ({ok: false})});

  // Fire navigate and radio-session back-to-back without awaiting the first.
  const nav = socket.onmessage({data: JSON.stringify({type: 'navigate', url: 'https://music.youtube.com/watch?v=new1'})});
  const radio = socket.onmessage({data: JSON.stringify({type: 'radio-session', playlist: 'PL', videoIds: ['new1'], refresh: true})});
  await new Promise(setImmediate);
  releaseFirstStorage();
  await Promise.all([nav, radio]);
  // radio-session must survive navigate's radio.cancel().
  assert(events.some(e => e[0] === 'update' && e[1].includes('new1')));

  // Fire navigate followed immediately by pause-for-tv: pause-for-tv must win.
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

test('exact reconciliation matches WEB_REMIX counterpart/title_watch IDs without remove-readd thrash', async () => {
  const f = fixture(), worker = f.create();
  f.musicReply = () => ({contents: {twoColumnBrowseResultsRenderer: {secondaryContents: {
    sectionListRenderer: {contents: [{musicPlaylistShelfRenderer: {contents: [
      {musicResponsiveListItemRenderer: {
        playlistItemData: {videoId: 'BpzJgFM78us', playlistSetVideoId: 'sv-0'},
      }},
      {musicResponsiveListItemRenderer: {
        playlistItemData: {videoId: 'Izvb_hYd1io', playlistSetVideoId: 'sv-1'},
      }},
      {musicResponsiveListItemRenderer: {
        playlistItemData: {videoId: 'Xn37eZ3rTfs', playlistSetVideoId: 'sv-2'},
        flexColumns: [{musicResponsiveListItemFlexColumnRenderer: {text: {runs: [
          {navigationEndpoint: {watchEndpoint: {videoId: 'lnHEm3zSGrE'}}},
        ]}}}],
        menu: {menuRenderer: {items: [{menuServiceItemRenderer: {serviceEndpoint: {playlistEditEndpoint: {
          actions: [{action: 'ACTION_REMOVE_VIDEO', setVideoId: 'sv-2', removedVideoId: 'Xn37eZ3rTfs'}],
        }}}}]}},
      }},
    ]}}]}},
  }}});
  await worker.ensure(f.command([
    f.item(1, 'BpzJgFM78us'), f.item(2, 'Izvb_hYd1io'), f.item(3, 'lnHEm3zSGrE'),
  ], {exact: true}));
  await worker.tick();
  assert.equal(f.calls.filter(c => c.url.endsWith('/browse/edit_playlist')).length, 0);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('superseding exact requirement during an in-flight tick rescans immediately without timer delay', async () => {
  const f = fixture(), worker = f.create();
  f.tracks.push('keep', 'old');
  let release;
  f.blocked = new Promise(resolve => { release = resolve; });
  f.blockedEndpoint = '/browse';
  const firstEnsure = worker.ensure(f.command([f.item(1, 'keep'), f.item(2, 'mid')], {exact: true}));
  await new Promise(setImmediate);
  await worker.ensure(f.command([f.item(1, 'keep'), f.item(3, 'final')], {exact: true}));
  f.blocked = null;
  release();
  await firstEnsure;
  await worker.tick();
  assert.equal(f.timerDelays[0], 0, 'superseded in-flight job must reschedule at 0ms instead of 5000ms backoff');
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['keep', 'final']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('non-exact membership read accepts lockupViewModel with pageHeaderRenderer (no playlistHeaderRenderer)', async () => {
  const f = fixture(), worker = f.create();
  f.tracks.push('existing');
  const reply = first([]);
  reply.header = {pageHeaderRenderer: {pageTitle: 'My Playlist'}};
  reply.contents.twoColumnBrowseResultsRenderer.tabs[0].tabRenderer.content.sectionListRenderer
    .contents[0].itemSectionRenderer.contents = [{lockupViewModel: {
      contentId: 'existing', contentType: 'LOCKUP_CONTENT_TYPE_VIDEO',
      rendererContext: {commandContext: {onTap: {innertubeCommand: {
        watchEndpoint: {videoId: 'existing', playlistId: 'PL'}}}}},
    }}];
  f.browseReply = reply;
  await worker.ensure(f.command([f.item(1, 'existing'), f.item(2, 'added')]));
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['existing', 'added']);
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
      async sendMessage() {return {ok: true, receiverRevision: 11, mainVersion: 4, mainRevision: 11, mainAgeMs: 0};},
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
    if (frame.url.endsWith('/browse')) {
      return {status: 200, body: JSON.stringify({contents: {twoColumnBrowseResultsRenderer: {secondaryContents: {
        sectionListRenderer: {contents: [{musicPlaylistShelfRenderer: {contents: [
          {musicResponsiveListItemRenderer: {
            playlistItemData: {videoId: 'keep', playlistSetVideoId: 'sv-keep'},
          }},
          {musicResponsiveListItemRenderer: {
            playlistItemData: {videoId: 'old', playlistSetVideoId: 'sv-old'},
            menu: {menuRenderer: {items: [{menuServiceItemRenderer: {serviceEndpoint: {playlistEditEndpoint: {
              actions: [{action: 'ACTION_REMOVE_VIDEO', setVideoId: 'sv-old', removedVideoId: 'old'}],
            }}}}]}},
          }},
        ]}}]}},
      }}})};
    }
    return {status: 200, body: '{"status":"STATUS_SUCCEEDED"}'};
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
  f.tracks.push('keep', 'old-next');
  await worker.ensure(f.command([f.item(1, 'keep'), f.item(2, 'new-next')], {playlist: 'PL_RADIO', exact: true}));
  await new Promise(setImmediate);
  await new Promise(setImmediate);
  // PL_RADIO must reconcile immediately without touching backed-off PL_MIX.
  assert(!f.calls.some(call => call.body?.browseId === 'VLPL_MIX'),
    'backed-off failing Mix Tape job must not run during an exact On Air switch');
  assert.deepEqual(f.trackIds(), ['keep', 'new-next']);
  assert.deepEqual(f.reconciled, ['PL_RADIO']);
});

test('exact stream switch skips redundant post-add browse when prefix and appended suffix are already ordered', async () => {
  const f = fixture(), worker = f.create();
  f.tracks.push('keep', 'old-1', 'old-2');
  await worker.ensure(f.command([
    f.item(1, 'keep'), f.item(2, 'new-1'), f.item(3, 'new-2'),
  ], {exact: true}));
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['keep', 'new-1', 'new-2']);
  const browses = f.calls.filter(call => call.url.endsWith('/browse'));
  assert.equal(browses.length, 1, 'prefix-ordered stream switch must not issue a redundant post-add browse');
  assert.deepEqual(f.reconciled, ['PL']);
  assert.deepEqual(f.storage['playlist-requirements'], []);
});

test('radio session defers premature refresh while fresh exact edit is pending and polls fast after onReconciled', async () => {
  const {loadWorker} = require('./extension_worker.cjs');
  const storage = {}, updateArgs = [], delays = [];
  const event = () => ({addListener() {}});
  let socket, releaseBrowse;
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
      async sendMessage() {return {ok: true, receiverRevision: 11, mainVersion: 4, mainRevision: 11, mainAgeMs: 0};},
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
    if (frame.url.endsWith('/browse')) {
      await new Promise(resolve => { releaseBrowse = resolve; });
      return {status: 200, body: JSON.stringify({contents: {twoColumnBrowseResultsRenderer: {secondaryContents: {
        sectionListRenderer: {contents: [{musicPlaylistShelfRenderer: {contents: [
          {musicResponsiveListItemRenderer: {playlistItemData: {videoId: 'keep', playlistSetVideoId: 'sv-keep'}}},
          {musicResponsiveListItemRenderer: {
            playlistItemData: {videoId: 'old', playlistSetVideoId: 'sv-old'},
            menu: {menuRenderer: {items: [{menuServiceItemRenderer: {serviceEndpoint: {playlistEditEndpoint: {
              actions: [{action: 'ACTION_REMOVE_VIDEO', setVideoId: 'sv-old', removedVideoId: 'old'}],
            }}}}]}},
          }},
        ]}}]}},
      }}})};
    }
    return {status: 200, body: '{"status":"STATUS_SUCCEEDED"}'};
  };
  await socket.onmessage({data: JSON.stringify({type: 'ensure-playlist-items', playlist: 'PL', exact: true,
    context: {client: {clientName: 'WEB_REMIX'}, user: {onBehalfOfUser: 'account'}},
    items: [{recordingId: 1, videoId: 'keep', videoIds: ['keep']}, {recordingId: 2, videoId: 'fresh', videoIds: ['fresh']}]})});
  await new Promise(setImmediate);
  await socket.onmessage({data: JSON.stringify({type: 'radio-session', playlist: 'PL',
    videoIds: ['keep', 'fresh'], refresh: true})});
  // While the exact edit is still in flight, expected is updated without firing a premature /next refresh.
  assert.equal(updateArgs.length, 1);
  assert.equal(updateArgs[0].refresh, false);
  assert.equal(updateArgs[0].forceRefresh, false);

  delays.length = 0;
  releaseBrowse();
  await worker.playlists.tick();
  await new Promise(setImmediate);
  const forced = updateArgs.find(arg => arg.playlist === 'PL' && arg.refresh === true && arg.forceRefresh === true);
  assert(forced, 'onReconciled must immediately fire refresh=true with forceRefresh=true');
  assert(delays.some(delay => delay === 400), `expected fast 400ms follow-up poll, got ${JSON.stringify(delays)}`);
});

test('exact batch STATUS_FAILED immediately falls back to single-item adds in the same pass and uses 1s retry backoff', async () => {
  const f = fixture(), worker = f.create();
  // Simulate stale read: 'already' is on YouTube so batch [already, fresh] rejects with STATUS_FAILED,
  // while single-item add of 'fresh' succeeds immediately in the same pass.
  f.tracks.push('keep');
  f.invalid = 'already';
  await worker.ensure(f.command([
    f.item(1, 'keep'), f.item(2, 'already'), f.item(3, 'fresh'),
  ], {exact: true}));
  for (let i = 0; i < 6; i++) await new Promise(setImmediate);
  assert.deepEqual(f.trackIds(), ['keep', 'fresh']);
  assert.deepEqual(f.reconciled, ['PL'], 'partial single-item progress must still fire onReconciled immediately');
  assert(f.timerDelays.some(delay => delay > 0 && delay <= 1000),
    `exact retry must use <=1000ms initial backoff, got ${JSON.stringify(f.timerDelays)}`);
});

test('identical exact requirement arriving during an in-flight pass does not cancel or restart it', async () => {
  const f = fixture(), worker = f.create();
  f.tracks.push('keep', 'old');
  let release;
  f.blocked = new Promise(resolve => { release = resolve; });
  f.blockedEndpoint = '/browse';
  const req = f.command([f.item(1, 'keep'), f.item(2, 'new1')], {exact: true});
  const firstEnsure = worker.ensure(req);
  await new Promise(setImmediate);
  await worker.ensure(req);
  f.blocked = null;
  release();
  await firstEnsure;
  await worker.tick();
  assert.deepEqual(f.trackIds(), ['keep', 'new1']);
  assert.equal(f.calls.filter(c => c.url.endsWith('/browse')).length, 1,
    'identical exact frame must not force a second browse');
  assert.deepEqual(f.storage['playlist-requirements'], []);
});
