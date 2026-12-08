const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function fixture() {
  const storage = {}, timers = new Map(), calls = [];
  let serial = 0, unavailable = false, blocked;
  const context = vm.createContext({structuredClone, URL, console,
    setTimeout(fn) {timers.set(++serial, fn); return serial;},
    clearTimeout(id) {timers.delete(id);},
    chrome: {storage: {local: {
      async get(key) {return {[key]: structuredClone(storage[key])};},
      async set(values) {Object.assign(storage, structuredClone(values));},
    }}},
  });
  vm.runInContext(fs.readFileSync('extension/worker/ratings.js', 'utf8'), context);
  const requests = {async handle(frame) {
    calls.push(structuredClone(frame));
    if (blocked) await blocked;
    if (unavailable) return {status: 0, body: '{}'};
    return {status: 200, body: '{}'};
  }};
  const create = () => vm.runInContext('createSongRatings', context)({
    requests, origin: 'https://music.youtube.com'});
  const command = (videoId, rating, brand = 'account') => ({
    type: 'rate-song', videoId, rating,
    context: {client: {clientName: 'WEB_REMIX'}, user: brand ? {onBehalfOfUser: brand} : {}},
  });
  return {storage, calls, create, command,
    set unavailable(value) {unavailable = value;},
    set blocked(value) {blocked = value;}};
}

test('rate-song maps endpoints, preserves brand context, and coalesces newer clicks while in flight', async () => {
  const f = fixture(), worker = f.create();
  let release;
  f.blocked = new Promise(resolve => release = resolve);
  await worker.rate(f.command('song-1', 'LIKE', 'brand-a'));
  await new Promise(setImmediate);
  assert.equal(f.calls.length, 1);
  assert.equal(f.calls[0].url, 'https://music.youtube.com/youtubei/v1/like/like');
  assert.deepEqual(f.calls[0].body.target, {videoId: 'song-1'});
  assert.equal(f.calls[0].body.context.user.onBehalfOfUser, 'brand-a');
  // A newer click while the first request is in flight replaces the stored desired rating.
  await worker.rate(f.command('song-1', 'INDIFFERENT', 'brand-a'));
  release(); f.blocked = null;
  await worker.tick();
  await worker.tick();
  assert.deepEqual(f.calls.map(c => c.url.split('/youtubei/v1/')[1]), ['like/like', 'like/removelike']);
  assert.deepEqual(f.storage['song-ratings'], []);
});

test('a failed rate-song survives extension restart and retries cleanly', async () => {
  const f = fixture(), worker = f.create();
  f.unavailable = true;
  await worker.rate(f.command('song-2', 'DISLIKE', 'brand-b'));
  await worker.tick();
  assert.equal(f.storage['song-ratings'].length, 1);
  assert.equal(f.storage['song-ratings'][0].rating, 'DISLIKE');
  f.unavailable = false;
  await f.create().tick();
  assert.equal(f.calls.at(-1).url, 'https://music.youtube.com/youtubei/v1/like/dislike');
  assert.deepEqual(f.storage['song-ratings'], []);
});

test('production worker accepts one-way rate-song and rate frames with zero socket replies', async () => {
  const {loadWorker} = require('./extension_worker.cjs');
  const storage = {}, replies = [], fetched = [];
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
    return {status: 200, body: '{}'};
  };
  await socket.onmessage({data: JSON.stringify({type: 'rate-song', videoId: 'v1', rating: 'LIKE',
    context: {client: {clientName: 'WEB_REMIX'}, user: {onBehalfOfUser: 'account'}}})});
  await worker.songRatings.tick();
  assert.equal(fetched.length, 1);
  assert.equal(fetched[0].url, 'https://music.youtube.com/youtubei/v1/like/like');
  assert.equal(fetched[0].body.target.videoId, 'v1');
  assert.equal(fetched[0].body.context.user.onBehalfOfUser, 'account');
  assert.deepEqual(replies, []);
  assert.deepEqual(storage['song-ratings'], []);

  // One-way native rate control frames (mirror_rating) must also be accepted without an id or reply.
  await socket.onmessage({data: JSON.stringify({type: 'rate', action: 'like', videoId: 'v1',
    likeStatus: 'LIKE', brandId: 'account', skip: false})});
  assert.deepEqual(replies, []);
});

test('permanently failing song rating expires after bounded attempts', async () => {
  const f = fixture(), worker = f.create();
  f.unavailable = true;
  await worker.rate(f.command('v1', 'LIKE'));
  for (let i = 0; i < 15; i++) await worker.tick();
  assert.deepEqual(f.storage['song-ratings'], []);
});
