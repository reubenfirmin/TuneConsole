"""Exercise the content sensor with alternating MediaSession and DOM reports."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_paused_metadata_sources_do_not_emit_plays_until_resume():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the extension content script")

    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const messages = [];
const listeners = {};
const intervals = [];
let now = 0;
let playPauseClicks = 0;
const video = { paused: true, currentTime: 12, duration: 200 };
let thumbnail = "https://i.ytimg.com/vi/v1/hqdefault.jpg";
let likeStatus = "";
let ratingButtons = null;
const probes = [], timeouts = new Map();
let timerSerial = 0;
const playbackId = "0123456789abcdef0123456789abcdef";
const window = { addEventListener: (type, fn) => {
    listeners[type] = type === "message"
      ? ev => fn({origin: "https://music.youtube.com", ...ev}) : fn;
  },
  postMessage: msg => probes.push(msg),
  performance: {getEntriesByType: () => [{name: `https://music.youtube.com/watch?v=v1&tcPlayback=${playbackId}`}]},
};
const document = {
  addEventListener() {},
  querySelector(selector) {
    if (selector === "video") return video;
    if (selector === "ytmusic-player-bar #play-pause-button") return {
      querySelector: () => null, click() { playPauseClicks++; video.paused = !video.paused; }};
    if (selector === ".title.ytmusic-player-bar") return { textContent: "Exoskeleton (Official)" };
    if (selector === ".byline.ytmusic-player-bar") return { textContent: "GAUPA • Album" };
    if (selector === "img.image.ytmusic-player-bar") return { src: thumbnail };
    if (selector === "ytmusic-player-bar ytmusic-like-button-renderer") {
      return {getAttribute: () => likeStatus, querySelector: selector => ratingButtons && ({
        getAttribute: () => ratingButtons[selector.includes('dislike') ? 'dislike' : 'like']})};
    }
    if (selector.startsWith('ytmusic-player-bar a[href*="/browse/MPRE"]')) {
      return { href: "https://music.youtube.com/browse/MPRE_album" };
    }
    return null;
  },
};
const context = {
  window, document, URL,
  location: { href: "https://music.youtube.com/watch?v=v1&list=PL1" },
  chrome: { runtime: {
    onMessage: { addListener: fn => { listeners.runtime = fn; } },
    sendMessage: msg => { messages.push(msg); return Promise.resolve(); },
  } },
  setInterval: fn => intervals.push(fn),
  setTimeout(fn) { const id = ++timerSerial; timeouts.set(id, fn); return id; },
  clearTimeout: id => timeouts.delete(id),
  Date: { now: () => now },
  Intl: { DateTimeFormat: () => ({resolvedOptions: () => ({timeZone: "America/Costa_Rica"})}) },
  fetch: async () => ({status: 200, text: async () => "{}"}),
  console: { log() {}, warn() {} },
};
vm.runInNewContext(fs.readFileSync("extension/content.js", "utf8"), context);
const control = (action, videoId='v1', actualVideo='v1') => {
  listeners.runtime({type:'player-control',resumeOnly:true,action,videoId}, {}, () => {});
  const probe=probes.at(-1).__tcSensorProbe;
  listeners.message({source:window,data:{__tcSensorVersion:4,__tcSensorRevision:8,
    __tcSensorProbeId:probe.id,__tcNow:{videoId:actualVideo,paused:video.paused}}});
};
now=16*60*1000;
control('play'); assert.equal(playPauseClicks,1); assert.equal(video.paused,false);
control('play'); assert.equal(playPauseClicks,1,'Play must not toggle an already playing video');
control('pause'); assert.equal(playPauseClicks,2); assert.equal(video.paused,true);
control('play','v1','other'); assert.equal(playPauseClicks,2,'a changed video cannot resume from stale state');
control('toggle'); assert.equal(playPauseClicks,3); assert.equal(video.paused,false);
let tvPause;
listeners.runtime({type:'pause-for-tv'}, {}, reply => {tvPause=reply;});
assert.equal(tvPause.ok,true); assert.equal(tvPause.paused,true);
assert.equal(video.paused,true); assert.equal(playPauseClicks,4);
listeners.runtime({type:'pause-for-tv'}, {}, reply => {tvPause=reply;});
assert.equal(playPauseClicks,4,'TV takeover must never resume an already paused player');
video.paused=true; messages.length=0; now=0;
// A resync can precede the first MAIN tick. Unknown account is presence, never a main-account play.
video.paused = false;
listeners.runtime({type: "resync-now"}, {}, () => {});
assert.equal(messages.at(-1).type, "now-heartbeat");
messages.length = 0;
video.paused = true;
const main = (paused, playlist = "PL1", queueItem = nativeItem) => listeners.message({
  source: window,
  data: { __tcSensorVersion: 4, __tcSensorRevision: 8,
    __tcNow: { title: "Exoskeleton", artist: "GAUPA", videoId: "v1", playlist, paused, queueItem,
      correctingQueue: true,
      position: video.currentTime, duration: video.duration,
      brandKnown: true, brandId: "brand-A", metadataVerified: true } },
});
const nativeItem = {videoId: 'planned', playlist: 'PL1', index: 6};
main(true, 'PL1', nativeItem);
assert.equal(messages.at(-1).queueItem, nativeItem, 'presence carries the native queue correspondence');
assert.equal(messages.at(-1).correctingQueue, true);
now = 6000;
intervals[0]();  // DOM fallback after the main sensor was throttled
assert.equal(messages.at(-1).queueItem, nativeItem, 'a matching fresh fallback keeps the planned slot');
main(true);
assert.deepEqual(messages.map(m => m.type), ["now-heartbeat", "now-heartbeat", "now-heartbeat"]);
assert(messages.every(m => m.paused));
assert.equal(messages[0].position, 12);
assert.equal(messages[2].duration, 200);
assert.equal(messages[1].position, null, 'DOM fallback cannot use the media stream clock');
assert.equal(messages[1].duration, null);
assert(messages.every(m => m.playlist === "PL1" && m.albumBrowseId === "MPRE_album"));
video.paused = false;
main(false, 'PL1', nativeItem);
assert.equal(messages.at(-1).queueItem, nativeItem, 'plays carry the same queue correspondence');
assert.equal(messages.at(-1).correctingQueue, true);
assert.equal(messages.at(-1).timeZone, "America/Costa_Rica");
assert.equal(messages.at(-1).position, 12);
assert.equal(messages.at(-1).duration, 200);
now = 12000;
intervals[0]();  // different DOM title for the same playing video
assert.deepEqual(messages.map(m => m.type), [
  "now-heartbeat", "now-heartbeat", "now-heartbeat", "play", "now-heartbeat",
]);
assert(messages.every(m => m.playlist === "PL1" && m.albumBrowseId === "MPRE_album"));
// A queue change on the same song is context, not another play.
context.location.href = "https://music.youtube.com/watch?v=v1&list=PL2";
main(false, "PL2");
assert.equal(messages.at(-1).type, "now-heartbeat");
assert.equal(messages.at(-1).playlist, "PL2");
// A different queue confirmed by the player does get one play for this video.
const verifiedQueue = (playlist, album) => listeners.message({source: window,
  data: {__tcSensorVersion: 4, __tcSensorRevision: 8, __tcNow: {
    title: "Exoskeleton", artist: "GAUPA", videoId: "v1", playlist, paused: false,
    brandKnown: true, brandId: "brand-A", metadataVerified: true, videoVerified: true,
    playerBar: album && {videoId: "v1", albumBrowseId: album},
}}});
verifiedQueue('PL2');
assert.equal(messages.at(-1).type, 'play');
assert.equal(messages.at(-1).playlist, 'PL2');
verifiedQueue('PL2');
assert.equal(messages.at(-1).type, 'now-heartbeat');
verifiedQueue('');
assert.equal(messages.at(-1).type, 'now-heartbeat');
verifiedQueue('PL2');
assert.equal(messages.at(-1).type, 'now-heartbeat');
verifiedQueue('', 'MPRE_other');
assert.equal(messages.at(-1).type, 'play');
assert.equal(messages.at(-1).albumBrowseId, 'MPRE_other');
verifiedQueue('', 'MPRE_other');
assert.equal(messages.at(-1).type, 'now-heartbeat');
context.location.href = "https://music.youtube.com/watch?v=v1";
main(true, "");
assert.equal(messages.at(-1).playlist, "");
// An explicit context clear must not resurrect a playlist from the old page URL.
context.location.href = "https://music.youtube.com/watch?v=v1&list=PL_old";
listeners.message({source: window, data: {__tcSensorVersion: 4, __tcSensorRevision: 8, __tcNow: {
  title: "Exoskeleton", artist: "GAUPA", videoId: "v1", playlist: "", paused: false,
  metadataVerified: true,
  brandKnown: true, brandId: "brand-A",
}}});
assert.equal(messages.at(-1).playlist, "");
// Reports without context cannot borrow the queue of a different video.
listeners.message({source: window, data: {__tcSensorVersion: 4, __tcSensorRevision: 8, __tcNow: {
  title: "Autoplay", artist: "Artist", videoId: "v2", paused: false,
  metadataVerified: true,
  brandKnown: true, brandId: "brand-A",
}}});
assert.equal(messages.at(-1).playlist, "");
// Browsing a different watch page must not supply the fallback's identity or queue.
main(false, "PL1");
context.location.href = "https://music.youtube.com/watch?v=other&list=PL_other";
now = 18000;
intervals[0]();
assert.equal(messages.at(-1).type, "now-heartbeat");
assert.equal(messages.at(-1).videoId, "v1");
assert.equal(messages.at(-1).playlist, "PL1");
// Unknown artwork cannot turn the browsed URL into a persisted play.
thumbnail = "https://lh3.googleusercontent.com/artwork";
now = 24000;
intervals[0]();
assert.equal(messages.at(-1).type, "now-heartbeat");
assert.equal(messages.at(-1).videoId, "");
assert.equal(messages.at(-1).playlist, "");
// An interval left behind by a pre-update sensor cannot override the new sensor.
const count = messages.length;
listeners.message({source: window, data: {__tcNow: {
  title: "Wrong song", artist: "Artist", videoId: "other", paused: false,
}}});
assert.equal(messages.length, count);
// A new DOM song during MAIN throttling restores presence with the last verified account.
thumbnail = "https://i.ytimg.com/vi/v3/hqdefault.jpg";
now = 30000;
intervals[0]();
assert.equal(messages.at(-1).type, "now-heartbeat");
assert.equal(messages.at(-1).metadataVerified, false);
assert.equal(messages.at(-1).videoId, "v3");
assert.equal(messages.at(-1).brandId, "brand-A");
// Regular but incomplete MAIN snapshots must allow DOM fallback, even at a 2s cadence.
for (const id of ["v4", "v5"]) {
  thumbnail = `https://i.ytimg.com/vi/${id}/hqdefault.jpg`;
  now += 2000;
  listeners.message({source: window, data: {__tcSensorVersion: 4, __tcSensorRevision: 8, __tcNow: {
    title: "Stale MediaSession title", videoId: "", brandKnown: true, brandId: "brand-A",
  }}});
  intervals[0]();
  const presence = messages.at(-1);
  assert.equal(presence.type, "now-heartbeat");
  assert.equal(presence.metadataVerified, false);
  assert.equal(presence.videoId, id);
  assert.equal(presence.title, "Exoskeleton (Official)");
  assert.equal(presence.brandId, "brand-A");
}
const accountReport = (brandKnown, brandId) => listeners.message({source: window,
  data: {__tcSensorVersion: 4, __tcSensorRevision: 8, __tcNow: {title: "", videoId: "", brandKnown, brandId}}});
// Explicit account uncertainty invalidates the cache and cannot advance play deduplication.
accountReport(false, "");
assert.equal(messages.at(-1).type, "now-heartbeat");
thumbnail = "https://i.ytimg.com/vi/v6/hqdefault.jpg";
intervals[0]();
assert.equal(messages.at(-1).type, "now-heartbeat");
const beforeUnknownEvent = messages.length;
listeners.message({source: window, data: {__tcSensorVersion: 4,
  __tcPlayer: {kind: "tick", videoId: "v6", brandKnown: false, brandId: ""}}});
assert.equal(messages.length, beforeUnknownEvent);
const unknownEnd = outputEnded => listeners.message({source: window, data: {__tcSensorVersion: 4,
  __tcPlayer: {kind: "ended", videoId: "LK1yhCZmbB8", brandKnown: false, outputEnded}}});
unknownEnd(false);
assert.equal(messages.length, beforeUnknownEvent);
unknownEnd(true);
assert.equal(messages.length, beforeUnknownEvent + 1);
assert.equal(messages.at(-1).kind, "mixed-ended");
assert.equal(messages.at(-1).videoId, "LK1yhCZmbB8");
assert.equal(messages.at(-1).playbackId, playbackId, "a changed route cannot relabel the departing document");
accountReport(true, "brand-B");
assert.equal(messages.at(-1).type, "now-heartbeat");
const verifiedAccountPlay = brandId => listeners.message({source: window, data: {
  __tcSensorVersion: 4, __tcSensorRevision: 8, __tcNow: {title:"Song", artist:"Artist", videoId:"v6",
    brandKnown:true, brandId, metadataVerified:true, paused:false}}});
verifiedAccountPlay("brand-B");
assert.equal(messages.at(-1).type, "play");
assert.equal(messages.at(-1).brandId, "brand-B");
// The same video on a different account must be recorded for that account too.
accountReport(true, "");
assert.equal(messages.at(-1).type, "now-heartbeat");
verifiedAccountPlay("");
assert.equal(messages.at(-1).type, "play");
assert.equal(messages.at(-1).brandId, "");
video.muted = true;
now += 6000;
intervals[0]();
assert.equal(messages.at(-1).muted, true);
// A new playing ID must not inherit the previous bar's explicit rating or album.
video.muted = false;
likeStatus = "LIKE";
const snapshot = (videoId, playerBar, metadataVerified = true) => listeners.message({source: window,
  data: {__tcSensorVersion: 4, __tcSensorRevision: 8, __tcNow: {
    title: "Next song", artist: metadataVerified ? "Artist" : "Video channel",
    videoId, playerBar, metadataVerified,
    paused: false, brandKnown: true, brandId: "brand-A",
  }}});
snapshot("v7"); // The DOM still shows liked v6.
assert.equal(messages.at(-1).videoId, "v7");
assert.equal(messages.at(-1).likeStatus, "");
assert.equal(messages.at(-1).albumBrowseId, "");
snapshot("v10", undefined, false);
assert.equal(messages.at(-1).type, "now-heartbeat", 'unverified channel credits cannot be persisted');
snapshot("v10", {videoId: "v10", likeStatus: "INDIFFERENT", albumBrowseId: "MPRE_v10"});
const verifiedPlays = messages.filter(m => m.type === "play" && m.videoId === "v10");
assert.equal(verifiedPlays.length, 1, 'verified metadata must still record the first play');
assert.equal(verifiedPlays[0].artist, "Artist");
thumbnail = "https://i.ytimg.com/vi/v7/hqdefault.jpg";
likeStatus = "INDIFFERENT";
snapshot("v7");
assert.equal(messages.at(-1).likeStatus, "INDIFFERENT");
likeStatus = '';
snapshot('v7');
assert.equal(messages.at(-1).likeStatus, '', 'unloaded buttons cannot establish not-liked playback');
ratingButtons = {like: 'false', dislike: 'false'};
snapshot('v7');
assert.equal(messages.at(-1).likeStatus, 'INDIFFERENT');
ratingButtons = null;
assert(!messages.some(m => m.type === "play" && m.videoId === "v7" && m.likeStatus === "LIKE"));
// MAIN can identify a bar backed by album art; use the rating captured with that ID rather than
// re-reading the independently changing DOM after the message was posted.
likeStatus = "DISLIKE";
snapshot("v8", {videoId: "v8", likeStatus: "LIKE", albumBrowseId: "MPRE_v8"});
assert.equal(messages.at(-1).likeStatus, "LIKE");
assert.equal(messages.at(-1).albumBrowseId, "MPRE_v8");
snapshot("v9", {videoId: "v8", likeStatus: "LIKE", albumBrowseId: "MPRE_v8"});
assert.equal(messages.at(-1).likeStatus, "");
assert.equal(messages.at(-1).albumBrowseId, "");
// Native video proof is independent of recording credits. The backend can use a known
// catalog video, while an unknown video must be retried once its credits hydrate.
const nativeSnapshot = (metadataVerified, brandKnown = true, paused = false) =>
  listeners.message({source: window, data: {__tcSensorVersion: 4, __tcSensorRevision: 10,
    __tcNow: {title: 'Native title', artist: 'Channel', videoId: 'native-id',
      videoVerified: true, metadataVerified, brandKnown, brandId: 'brand-A', paused,
      playerBar: {videoId: 'old-id', likeStatus: 'DISLIKE'}}}});
nativeSnapshot(false, false);
assert.equal(messages.at(-1).type, 'now-heartbeat');
nativeSnapshot(false, true, true);
assert.equal(messages.at(-1).type, 'now-heartbeat');
nativeSnapshot(false);
assert.equal(messages.at(-1).type, 'play');
assert.equal(messages.at(-1).videoVerified, true);
assert.equal(messages.at(-1).metadataVerified, false);
assert.equal(messages.at(-1).likeStatus, '');
nativeSnapshot(false);
assert.equal(messages.at(-1).type, 'now-heartbeat');
nativeSnapshot(true);
assert.equal(messages.at(-1).type, 'play');
assert.equal(messages.at(-1).metadataVerified, true);
const replaySnapshot = (paused, outputReady = true) => listeners.message({source: window, data: {
  __tcSensorVersion: 4, __tcSensorRevision: 10, __tcNow: {
    title: 'Replay song', artist: 'Artist', videoId: 'replay-id', playlist: 'PL_REPLAY',
    videoVerified: true, metadataVerified: true, brandKnown: true, brandId: 'brand-A', paused, outputReady,
  }}});
replaySnapshot(false);
assert.equal(messages.at(-1).type, 'play');
const replayPlays = () => messages.filter(m => m.type === 'play' && m.videoId === 'replay-id');
const initialReplays = replayPlays().length;
const playerFrame = p => listeners.message({source: window,
  data: {__tcSensorVersion: 4, __tcPlayer: {
    videoId: 'replay-id', playlist: 'PL_REPLAY', brandKnown: true, brandId: 'brand-A', ...p,
  }}});
replaySnapshot(false);
assert.equal(replayPlays().length, initialReplays, 'a continuous report is only presence');
playerFrame({kind: 'ended', outputEnded: false});
playerFrame({kind: 'native-playing', playingSource: 'media-event'});
replaySnapshot(false);
assert.equal(replayPlays().length, initialReplays, 'an unconfirmed end cannot open a replay');
playerFrame({kind: 'ended', outputEnded: true});
replaySnapshot(true);
assert.equal(replayPlays().length, initialReplays, 'a stopped song is not another listen');
playerFrame({kind: 'native-playing', playingSource: 'media-event'});
replaySnapshot(false, false);
assert.equal(replayPlays().length, initialReplays, 'a start without ready output remains presence');
replaySnapshot(false);
assert.equal(replayPlays().length, initialReplays + 1, 'a trusted same-song restart reaches the bridge');
replaySnapshot(false);
assert.equal(replayPlays().length, initialReplays + 1, 'later samples remain presence');
// Health pings ask MAIN for an immediate sample. An incomplete reply still proves MAIN liveness;
// a legacy sensor cannot satisfy the versioned handshake.
let health;
assert.equal(listeners.runtime({type: "sensor-ping", main: true}, {}, r => { health = r; }), true);
assert.equal(health, undefined);
const probeId = probes.at(-1).__tcSensorProbe.id;
listeners.message({source: window, data: {__tcSensorVersion: 3, __tcSensorProbeId: probeId,
  __tcNow: {title: "Legacy", videoId: "old"}}});
assert.equal(health, undefined);
listeners.message({source: window, data: {__tcSensorVersion: 4, __tcSensorProbeId: probeId,
  __tcSensorRevision: 7, __tcNow: {title: "Outdated implementation", videoId: "old"}}});
assert.equal(health, undefined, 'same protocol with an obsolete revision cannot satisfy a probe');
listeners.message({source: window, data: {__tcSensorVersion: 4, __tcSensorProbeId: probeId, __tcSensorRevision: 8,
  __tcNow: {title: "", videoId: "", brandKnown: false}}});
assert.equal(health.ok, true);
assert.equal(health.mainVersion, 4);
assert.equal(health.mainRevision, 8);
assert.equal(health.receiverRevision,
  Number(fs.readFileSync('extension/content.js','utf8').match(/const RECEIVER_REVISION = (\d+)/)[1]));
assert.equal(health.mainAgeMs, 0);
assert.equal(health.capture.hasVideo, false);
assert.equal(health.capture.accountKnown, false);
assert.equal(timeouts.size, 0);
// A live but unverified player must expose the missing identity boundary on the next probe,
// without exposing credit/account values or converting its heartbeat into an exact play.
health = undefined;
listeners.runtime({type: "sensor-ping", main: true}, {}, r => { health = r; });
listeners.message({source: window, data: {__tcSensorVersion: 4, __tcSensorRevision: 8,
  __tcSensorProbeId: probes.at(-1).__tcSensorProbe.id, __tcNow: {
    title: "Private song", artist: "Private artist", videoId: "private-video", brandId: "private-account",
    brandKnown: true, metadataVerified: false, paused: false, muted: false,
    playerBar: {videoId: "", ratingVideoId: "private-video", title: "Private song", artist: "Private artist",
      binding: {barIds: [], targetIds: ["private-video"], sources: [{source: "bar.data", present: true,
        keys: ["videoDetails"], targetKeys: [], data: {secret: "private-value"}}]}},
  }}});
assert.equal(messages.at(-1).type, "now-heartbeat");
assert.equal(health.capture.metadataVerified, false);
assert.equal(health.capture.accountKnown, true);
assert.equal(health.capture.barHasVideo, false);
assert.equal(health.capture.ratingMatchesVideo, true);
assert.equal(health.capture.barTitleMatches, true);
assert.equal(health.capture.barArtistMatches, true);
assert.equal(health.capture.barCandidates, 0);
assert.equal(health.capture.ratingCandidates, 1);
assert.equal(health.capture.sources[0].keys[0], "videoDetails");
assert(!JSON.stringify(health.capture).includes("private"));
now += 20000;
health = undefined;
listeners.runtime({type: "sensor-ping", main: true}, {}, r => { health = r; });
[...timeouts.values()][0](); // MAIN did not answer the next probe.
assert.equal(health.mainAgeMs, 20000);
assert.equal(health.capture, null, 'an unanswered probe must not reuse older capture evidence');
assert.equal(timeouts.size, 0);
// Curation identity belongs to the request, independently of current player/account snapshots.
const beforeCuration = messages.length;
for (const brandKnown of [undefined, false]) listeners.message({source:window, data:{__tcCuration:{
  kind:'rate', brandId:'', brandKnown, phase:'settled', success:true,
}}});
assert.equal(messages.length, beforeCuration, 'unknown and legacy curation cannot reach the worker');
for (const brandId of ['', 'original-request-account']) listeners.message({source:window, data:{__tcCuration:{
  kind:'rate', brandKnown:true, brandId, phase:'settled', success:true,
}}});
assert.equal(messages.length, beforeCuration + 2);
assert.equal(messages.at(-2).brandId, '');
assert.equal(messages.at(-1).brandId, 'original-request-account', 'forward the captured identity unchanged');
(async () => {
  const reply = await new Promise(resolve => listeners.runtime({
    type: "fetch", method: "POST", url: "https://music.youtube.com/youtubei/v1/browse",
    body: {browseId: "FEmusic_history"},
  }, {}, resolve));
  assert.equal(reply.status, 200);
  assert.equal(reply.timeZone, "America/Costa_Rica");
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run([node, "-e", script], cwd=root, text=True, capture_output=True,
                            check=False)
    assert result.returncode == 0, result.stderr


def test_main_sensor_uses_player_identity_and_preserves_exit_context():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the extension main-world sensor")

    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const messages = [], handlers = new Map(), timers = new Map();
let serial = 0, now = 30000, available = true, playlist = 'PL_playing';
let data = {video_id: 'playing', title: 'Song', author: 'Artist'};
let playerResponse = null;
let playerState = 1;
let queueState = null;
let showingAd = false;
let config = {LOGGED_IN: true, DELEGATED_SESSION_ID: 'brand-A'};
let bar = null;
let ratingAttribute = 'LIKE', ratingButtons = null;
let nextControl = null;
const windowHandlers = new Map();
const video = {
  paused: false, currentTime: 12, duration: 200, muted: false, volume: 0.5,
  addEventListener(type, fn) { handlers.set(type, fn); },
  removeEventListener(type, fn) { if (handlers.get(type) === fn) handlers.delete(type); },
};
const player = {getVideoData: () => data, getPlaylistId: () => playlist,
  getCurrentTime: () => video.currentTime, getDuration: () => video.duration,
  getPlayerState: () => playerState,
  getPlayerResponse: () => playerResponse};
const window = {__tcNowPoller: true, postMessage: msg => messages.push(msg),
  addEventListener: (type, fn) => {
    assert(!windowHandlers.has(type), `duplicate ${type} listener`);
    windowHandlers.set(type, fn);
  },
  removeEventListener: (type, fn) => {
    if (windowHandlers.get(type) === fn) windowHandlers.delete(type);
  },
  ytcfg: {get: key => config?.[key]}};
const location = {href: 'https://music.youtube.com/watch?v=browsed&list=PL_browsed'};
const navigator = {mediaSession: {metadata: {title: 'Song', artist: 'Artist', artwork: []}}};
const context = {
  window, location, navigator, URL,
  document: {querySelector(selector) {
    if (selector === 'video') return video;
    if (selector === '#movie_player' && available) return player;
    if (selector === '#movie_player.ad-showing, #movie_player.ad-interrupting' && showingAd) return player;
    if (selector === 'ytmusic-player-queue') return {queue: {store: {store: {
      getState: () => ({queue: queueState})}}}};
    if (selector === 'ytmusic-player-bar .next-button') return nextControl;
    if (selector === 'ytmusic-player-bar') return bar;
    if (selector === '.title.ytmusic-player-bar' && bar) return {textContent: bar.title};
    if (selector === '.byline.ytmusic-player-bar' && bar) return {textContent: bar.artist + ' • Album'};
    if (selector === 'img.image.ytmusic-player-bar' && bar) return {src: bar.thumbnail};
    if (selector === 'ytmusic-player-bar ytmusic-like-button-renderer' && bar) {
      return {data: {target: {videoId: bar.ratingVideoId || bar.data.videoId}},
        getAttribute: () => ratingAttribute, querySelector: selector => ratingButtons && ({
          getAttribute: () => ratingButtons[selector.includes('dislike') ? 'dislike' : 'like']})};
    }
    if (selector.startsWith('ytmusic-player-bar a[href*="/browse/MPRE"]') && bar) {
      return {href: 'https://music.youtube.com/browse/MPRE_album'};
    }
    return null;
  }},
  Date: {now: () => now},
  setInterval(fn) { timers.set(++serial, fn); return serial; },
  clearInterval(id) { timers.delete(id); },
};
const source = fs.readFileSync('extension/nowplaying_main.js', 'utf8');
vm.runInNewContext(source, context);
const checkWindowListeners = () =>
  assert.deepEqual([...windowHandlers.keys()].sort(), ['click', 'message', 'playing']);
checkWindowListeners();
const sensorRevision = window.__tcNowPoller.revision;
const tick = () => [...timers.values()].forEach(fn => fn());
const latest = () => messages.filter(m => m.__tcNow).at(-1).__tcNow;
const exits = () => messages.filter(m => m.__tcPlayer?.kind === 'track_exit');
tick();
const nextRequests = () => messages.filter(m => m.__tcPlayer?.kind === 'next');
nextControl = {contains: target => target === nextControl, querySelector: () => null,
               getAttribute: () => '', disabled: false};
const click = trusted => windowHandlers.get('click')({isTrusted: trusted, target: nextControl,
  composedPath: () => [nextControl]});
click(false);
assert.equal(nextRequests().length, 0, 'synthetic queue repairs are not explicit user skips');
video.currentTime = 1;
click(true);
assert.equal(nextRequests().length, 1);
assert.equal(nextRequests()[0].__tcPlayer.videoId, 'playing');
assert.equal(nextRequests()[0].__tcPlayer.position, 1, 'an immediate explicit skip is retained');
assert.equal(nextRequests()[0].__tcPlayer.brandId, 'brand-A');
nextControl.disabled = true;
click(true);
assert.equal(nextRequests().length, 1, 'a disabled native control is not a request');
nextControl = null;
video.currentTime = 12;
window.__tcRadioSession = {checkAdvance: sample => sample.videoId === 'playing'};
tick();
assert.equal(latest().correctingQueue, true);
window.__tcRadioSession.checkAdvance = () => { throw Error('Music rebuilding queue'); };
tick();
assert.equal(latest().correctingQueue, false);
delete window.__tcRadioSession;
assert.equal(latest().videoId, 'playing');
assert.equal(latest().playlist, 'PL_playing');
assert.equal(latest().position, 12);
queueState = {selectedItemIndex: 0, items: [{playlistPanelVideoWrapperRenderer: {
  primaryRenderer: {playlistPanelVideoRenderer: {videoId: 'planned',
    navigationEndpoint: {watchEndpoint: {videoId: 'planned', playlistId: 'PL_playing', index: 6}}}},
  counterpart: [{counterpartRenderer: {playlistPanelVideoRenderer: {videoId: 'playing'}}}]
}}]};
tick();
assert.equal(latest().queueItem.videoId, 'planned');
assert.deepEqual([...latest().queueItem.videoIds], ['planned', 'playing']);
assert.equal(latest().queueItem.playlist, 'PL_playing');
assert.equal(latest().queueItem.index, 6);
queueState.items[0].playlistPanelVideoWrapperRenderer = {
  primaryRenderer: {playlistPanelVideoRenderer: {videoId: 'playing',
    navigationEndpoint: {watchEndpoint: {videoId: 'playing', playlistId: 'VLPL_playing', index: 6}}}},
  counterpart: [{counterpartRenderer: {playlistPanelVideoRenderer: {videoId: 'NRSAe5IKS2w'}}}]
};
tick();
assert.equal(latest().queueItem.videoId, 'playing');
assert.deepEqual([...latest().queueItem.videoIds], ['playing', 'NRSAe5IKS2w']);
assert.equal(latest().queueItem.playlist, 'PL_playing');
assert.equal(latest().queueItem.index, 6);
queueState.items[0].playlistPanelVideoWrapperRenderer = {
  primaryRenderer: {playlistPanelVideoRenderer: {videoId: 'playing'}},
  counterpart: [{counterpartRenderer: {playlistPanelVideoRenderer: {videoId: 'NRSAe5IKS2w',
    navigationEndpoint: {watchEndpoint: {videoId: 'NRSAe5IKS2w', playlistId: 'RDAMPLPL_playing', index: 7}}}}}]
};
tick();
assert.equal(latest().queueItem.videoId, 'playing');
assert.deepEqual([...latest().queueItem.videoIds], ['playing', 'NRSAe5IKS2w']);
assert.equal(latest().queueItem.playlist, 'PL_playing');
assert.equal(latest().queueItem.index, 7);
queueState.items[0].playlistPanelVideoWrapperRenderer = {
  primaryRenderer: {playlistPanelVideoRenderer: {videoId: 'planned',
    navigationEndpoint: {watchEndpoint: {videoId: 'planned', playlistId: 'PL_playing', index: 6}}}},
  counterpart: [{counterpartRenderer: {playlistPanelVideoRenderer: {videoId: 'playing'}}}]
};
queueState.selectedItemIndex = 1;
tick();
assert.equal(latest().queueItem, undefined, 'an invalid selected item cannot borrow a neighboring slot');
queueState.selectedItemIndex = 0;
queueState.items[0].playlistPanelVideoWrapperRenderer.counterpart[0]
  .counterpartRenderer.playlistPanelVideoRenderer.videoId = 'unrelated';
tick();
assert.equal(latest().queueItem, undefined, 'an unrelated recording cannot claim the planned row');
queueState.items[0].playlistPanelVideoWrapperRenderer.counterpart[0]
  .counterpartRenderer.playlistPanelVideoRenderer.videoId = 'playing';
queueState.items[0].playlistPanelVideoWrapperRenderer.primaryRenderer
  .playlistPanelVideoRenderer.navigationEndpoint.watchEndpoint.playlistId = 'PL_other';
tick();
assert.equal(latest().queueItem, undefined, 'a stale queue cannot supply another playlist position');
video.readyState = 4;
tick();
assert.equal(latest().outputReady, true, 'a stale queue must not reject identified, playing audio');
assert.equal(latest().bindingConflict, false);
queueState.items[0].playlistPanelVideoWrapperRenderer.counterpart = [];
tick();
assert.equal(latest().outputReady, true, 'a lagging selected song must not reject the actual player');
assert.equal(latest().queueItem, undefined);
video.readyState = 0;
tick();
assert.equal(latest().playbackFailure, undefined, 'buffering alone cannot prove a song unplayable');
video.error = {code: 4};
tick();
assert.equal(latest().playbackFailure, 'media_unsupported');
video.error = {code: 2};
tick();
assert.equal(latest().playbackFailure, undefined, 'a transient network failure cannot skip the song');
video.error = null;
video.readyState = 4;
playerResponse = {videoDetails: {videoId: 'playing'}, playabilityStatus: {status: 'UNPLAYABLE'}};
tick();
assert.equal(latest().playbackFailure, 'youtube_unplayable');
assert.equal(latest().outputReady, false);
playerResponse.videoDetails.videoId = 'previous-song';
tick();
assert.equal(latest().playbackFailure, undefined, 'another song failure cannot skip this song');
playerResponse = null;
queueState = null;
assert.equal(latest().duration, undefined, 'missing full-song metadata must leave length unknown');
location.href = 'https://music.youtube.com/browse/VLPL_other';
video.currentTime = 30;
video.readyState = 4;
now += 2000;
tick();
assert.equal(exits().length, 0, 'browsing must not synthesize a track exit');
assert.equal(latest().videoId, 'playing');
assert.equal(latest().playlist, 'PL_playing');
assert.equal(latest().position, 30, 'each heartbeat samples the player clock');
assert.equal(latest().outputReady, true);
const nativeQueueStarts = () => messages.map(m => m.__tcPlayer).filter(p => p?.kind === 'native-playing');
playlist = 'PL_metadata';
tick();
assert.equal(nativeQueueStarts().at(-1).newQueueStart, false,
  'a new queue label in a continuous sample is not a new occurrence');
playlist = 'PL_playing';
tick();
playlist = 'PL_new';
video.currentTime = 0;
windowHandlers.get('playing')({isTrusted: true, target: video});
assert.equal(nativeQueueStarts().at(-1).newQueueStart, true,
  'a trusted start after the same song clock resets identifies another queue occurrence');
playlist = 'PL_playing';
video.currentTime = 30;
tick();
showingAd = true;
video.ended = true;
tick();
assert.equal(latest().outputReady, false);
assert.equal(latest().ended, false);
handlers.get('ended')({isTrusted: true});
assert.equal(messages.at(-1).__tcPlayer.outputEnded, false);
assert.equal(messages.at(-1).__tcPlayer.ended, false, 'an ad ending is not the song ending');
showingAd = false;
video.ended = false;
tick();
handlers.get('ended')({isTrusted: false});
assert.equal(messages.at(-1).__tcPlayer.outputEnded, false);
video.currentTime = 42;
handlers.get('pause')();
assert.equal(messages.at(-1).__tcPlayer.position, 42, 'events sample position between polls');
// Music can finish one song without ending its underlying media stream.
video.paused = true;
video.currentTime = 199;
playerState = 2;
tick();
assert.equal(latest().ended, false, 'a listener pause near the end is not completion');
playerState = 0;
tick();
assert.equal(latest().ended, true, 'the native song end does not require video.ended');
assert.equal(latest().outputReady, false);
playerResponse = {videoDetails: {videoId: 'other-song'}};
tick();
assert.equal(latest().ended, false, 'conflicting song identity cannot complete this entry');
playerResponse = null;
handlers.get('pause')();
assert.equal(messages.at(-1).__tcPlayer.ended, true, 'state events retain song completion');
showingAd = true;
tick();
assert.equal(latest().ended, false, 'an advertisement player state cannot complete the song');
showingAd = false;
playerState = 1;
video.paused = false;
video.currentTime = 200;
video.ended = true;
tick();
assert.equal(latest().outputReady, false);
assert.equal(latest().ended, true);
data = {video_id: 'next', title: 'Next', author: 'Artist'};
playlist = 'PL_next';
video.currentTime = 200;
handlers.get('ended')({isTrusted: true});
assert.equal(messages.at(-1).__tcPlayer.kind, 'ended');
assert.equal(messages.at(-1).__tcPlayer.videoId, 'playing', 'ended belongs to the observed track');
assert.equal(messages.at(-1).__tcPlayer.ended, true);
assert.equal(messages.at(-1).__tcPlayer.outputEnded, true,
  'sampling the ended element before its native event must not lose completion');
const beforeReplay = messages.filter(m => m.__tcPlayer?.kind === 'native-playing').length;
data = {video_id: 'playing', title: 'Song', author: 'Artist'};
playlist = 'PL_playing';
video.currentTime = 0;
video.ended = false;
windowHandlers.get('playing')({isTrusted: true, target: video});
assert.equal(messages.filter(m => m.__tcPlayer?.kind === 'native-playing').length, beforeReplay + 1,
  'a trusted completed end releases the same-song native-start guard');
data = {video_id: 'next', title: 'Next', author: 'Artist'};
playlist = 'PL_next';
delete video.readyState;
video.currentTime = 3;
tick();
assert.equal(exits().length, 1);
assert.equal(exits()[0].__tcPlayer.videoId, 'playing');
assert.equal(exits()[0].__tcPlayer.playlist, 'PL_playing');
assert.equal(exits()[0].__tcPlayer.position, 200);
assert.equal(latest().videoId, 'next');
assert.equal(latest().playlist, 'PL_next');
assert.equal(latest().position, 3, 'new tracks do not inherit the last exit position');
assert.equal(latest().title, 'Next', 'new video must not inherit the old MediaSession title');
assert.equal(latest().artist, 'Artist');
assert.equal(latest().thumbnail, '');
// A stale thumbnail explicitly tied to the old video must not authorize its metadata either.
navigator.mediaSession.metadata.artwork = [{src: 'https://i.ytimg.com/vi/playing/hqdefault.jpg'}];
tick();
assert.equal(latest().title, 'Next');
navigator.mediaSession.metadata = {title: 'Next (Audio)', artist: 'Recording artist',
  artwork: [{src: 'https://i.ytimg.com/vi/next/hqdefault.jpg'}]};
tick();
assert.equal(latest().title, 'Next (Audio)');
assert.equal(latest().artist, 'Recording artist', 'verified MediaSession preserves richer credits');
// Official album art has no video ID. A matching MAIN-world player-bar identity authorizes its
// artwork and artist credit even when the player reports a channel and MediaSession is stale.
data.author = 'Video channel';
navigator.mediaSession.metadata = {title: 'Old song', artist: 'Old artist',
  artwork: [{src: 'https://lh3.googleusercontent.com/old-album=w544'}]};
bar = {data: {videoId: 'next'}, title: 'Next (Album)', artist: 'Recording artist',
  thumbnail: 'https://lh3.googleusercontent.com/next-album=w544'};
tick();
assert.equal(latest().title, 'Next (Album)');
assert.equal(latest().artist, 'Recording artist');
assert.equal(latest().thumbnail, bar.thumbnail);
assert.equal(latest().metadataVerified, true);
assert.equal(latest().playerBar.likeStatus, 'LIKE');
assert.equal(latest().playerBar.albumBrowseId, 'MPRE_album');
ratingAttribute = '';
tick();
assert.equal(latest().playerBar.likeStatus, '', 'unloaded controls do not establish a neutral rating');
ratingButtons = {like: 'false', dislike: 'false'};
tick();
assert.equal(latest().playerBar.likeStatus, 'INDIFFERENT');
ratingButtons.like = 'true';
tick();
assert.equal(latest().playerBar.likeStatus, 'LIKE');
ratingButtons = {like: 'false', dislike: 'true'};
tick();
assert.equal(latest().playerBar.likeStatus, 'DISLIKE');
ratingAttribute = 'LIKE';
ratingButtons = null;
bar.data.videoId = 'playing'; // The bar itself has not caught up to the playing ID.
tick();
assert.equal(latest().title, 'Next');
assert.equal(latest().artist, 'Video channel');
assert.equal(latest().thumbnail, '');
assert.equal(latest().metadataVerified, false);
bar.data.videoId = 'next';
bar.thumbnail = 'https://i.ytimg.com/vi/playing/hqdefault.jpg';
tick();
assert.equal(latest().playerBar.videoId, '', 'conflicting bar bindings must not authorize metadata');
assert.equal(latest().playerBar.likeStatus, '');
bar.thumbnail = 'https://lh3.googleusercontent.com/next-album=w544';
bar.ratingVideoId = 'playing';
tick();
assert.equal(latest().playerBar.likeStatus, '', 'a stale rating target must not rate the next song');
bar = null;
data.author = 'Artist';
// Official album artwork has no embedded video ID, but a matching player response
// can provide it without authorizing stale MediaSession titles or channel credits.
playerResponse = {videoDetails: {videoId: 'next', thumbnail: {thumbnails: [
  {url: 'https://yt3.googleusercontent.com/album=w120'},
  {url: 'https://yt3.googleusercontent.com/album=w544'},
]}}};
tick();
assert.equal(latest().thumbnail, 'https://yt3.googleusercontent.com/album=w544');
assert.equal(latest().title, 'Next');
assert.equal(latest().artist, 'Artist');
assert.equal(latest().metadataVerified, false, 'artwork alone must not validate recording credits');
assert.equal(latest().videoVerified, true, 'native video proof does not authorize channel credits');
playerResponse.videoDetails.videoId = 'playing';
tick();
assert.equal(latest().thumbnail, '', 'a stale player response must not supply the previous artwork');
playerResponse = {videoDetails: {videoId: 'next', thumbnail: {thumbnails: []}}};
tick();
assert.equal(latest().thumbnail, '');
playerResponse = null;
playlist = '';
tick();
assert.equal(latest().playlist, '', 'an actual queue clear must stay clear');
available = false;
tick();
assert.equal(latest().videoId, '', 'unknown player state must not borrow a browsed ID');
assert.equal(latest().videoVerified, false);
assert.equal(latest().playlist, '');
assert.equal(exits().length, 1);
available = true;
navigator.mediaSession.metadata = null;
tick();
assert.equal(latest().title, 'Next', 'player metadata can cover an absent MediaSession');
assert.equal(latest().brandKnown, true);
assert.equal(latest().brandId, 'brand-A');
config = null;
tick();
assert.equal(latest().brandKnown, false, 'uninitialized config is not the main account');
config = {LOGGED_IN: true};
tick();
assert.equal(latest().brandKnown, true);
assert.equal(latest().brandId, '', 'signed-in non-delegated config verifies the main account');
video.volume = 0;
const ticks = () => messages.filter(m => m.__tcPlayer?.kind === 'tick');
const tickCount = ticks().length;
now += 30000;
tick();
assert.equal(latest().muted, true);
assert.equal(ticks().length, tickCount, 'zero-volume playback cannot emit listening ticks');
handlers.get('play')();
assert.equal(messages.at(-1).__tcPlayer.muted, true, 'state carries mute before its next heartbeat');
assert.equal(messages.at(-1).__tcPlayer.volume, 0);
video.volume = .5; video.muted = true;
now += 30000;
tick();
assert.equal(ticks().length, tickCount, 'media-muted playback cannot emit listening ticks');
video.muted = false;
tick();
assert.equal(ticks().length, tickCount + 1, 'audible partial playback resumes native listening evidence');
assert.equal(ticks().at(-1).__tcPlayer.muted, false);
assert.equal(ticks().at(-1).__tcPlayer.paused, false);
assert(messages.every(m => m.__tcSensorVersion === 4));
// A continuous media stream cannot stand in for unavailable or changing per-song timing.
const originalPosition = player.getCurrentTime, originalDuration = player.getDuration;
video.currentTime = 650; video.duration = 720;
player.getCurrentTime = () => 17;
player.getDuration = () => 240;
tick();
assert.equal(latest().position, 17);
assert.equal(latest().duration, undefined);
player.getDuration = () => { throw new Error('Buffered duration is unavailable'); };
tick();
assert.equal(latest().position, 17, 'elapsed time never depends on a buffered duration getter');
player.getCurrentTime = () => {
  data = {...data, video_id: 'clock-changed'};
  return 18;
};
tick();
assert.equal(latest().position, null, 'a clock sampled across a song change is unknown');
assert.equal(latest().duration, undefined);
player.getCurrentTime = undefined;
tick();
assert.equal(latest().videoId, 'clock-changed');
assert.equal(latest().position, null, 'a missing player API must not borrow the media clock');
assert.equal(latest().duration, undefined);
player.getCurrentTime = () => { throw new Error('Player is changing'); };
tick();
assert.equal(latest().videoId, 'clock-changed', 'a timing error must preserve song identity');
assert.equal(latest().position, null);
assert.equal(latest().duration, undefined);
player.getCurrentTime = originalPosition;
player.getDuration = originalDuration;
now += 60000; // A background timer may have been throttled; an explicit probe samples immediately.
windowHandlers.get('message')({source: window, origin: 'https://music.youtube.com',
  data: {__tcSensorProbe: {version: 4, id: 7}}});
assert.equal(messages.at(-1).__tcSensorProbeId, 7);
assert.equal(window.__tcNowPoller.lastSampleAt, now);
vm.runInNewContext(source, context);
assert.equal(timers.size, 1, 'reinjection must not add another interval');
assert.equal(handlers.size, 9);
delete window.__tcNowPoller.revision; // An implementation upgrade keeps the wire protocol.
vm.runInNewContext(source, context);
assert.equal(timers.size, 1, 'the revised sensor replaces a healthy predecessor without duplicate timers');
assert.equal(handlers.size, 9);
assert.equal(window.__tcNowPoller.revision, sensorRevision);
window.__tcNowPoller.version = 1; // a future version replaces the existing sensor in place
vm.runInNewContext(source, context);
tick();
assert.equal(timers.size, 1);
assert.equal(handlers.size, 9);
const stoppedPlaying = windowHandlers.get('playing');
window.__tcNowPoller.stop();
assert.equal(timers.size, 0);
assert.equal(handlers.size, 0);
assert.equal(windowHandlers.size, 0);
playlist = 'PL_restarted';
vm.runInNewContext(source, context);
assert.equal(timers.size, 1, 'a stopped sensor must restart even at the same version');
checkWindowListeners();
const playing = windowHandlers.get('playing');
assert.notEqual(playing, stoppedPlaying);
const nativeStarts = () => messages.map(msg => msg.__tcPlayer).filter(event => event?.kind === 'native-playing');
const startCount = nativeStarts().length;
const event = {isTrusted: true, target: video};
stoppedPlaying(event);
playing({isTrusted: false, target: video});
assert.equal(nativeStarts().length, startCount);
playing(event);
playing(event);
assert.equal(nativeStarts().length, startCount + 1);
const {videoId, playlist: nativePlaylist, playingAt, playingSource} = nativeStarts().at(-1);
assert.deepEqual({videoId, nativePlaylist, playingAt, playingSource}, {
  videoId: 'clock-changed', nativePlaylist: 'PL_restarted', playingAt: now, playingSource: 'media-event',
});
// Full song metadata can schedule collection without borrowing a buffered endpoint.
for (const length of ['195', 195, 195.5]) {
  playerResponse = {videoDetails: {videoId: data.video_id, lengthSeconds: length}};
  tick();
  assert.equal(latest().duration, Number(length));
  assert.equal(latest().position, video.currentTime);
}
for (const length of [undefined, null, '', ' ', '0x30', 'NaN', 'Infinity', '-1', 0, -1,
                       Infinity, NaN, true, [], {}, 86401]) {
  playerResponse = {videoDetails: {videoId: data.video_id, lengthSeconds: length}};
  tick();
  assert.equal(latest().duration, undefined, 'invalid full length must remain unknown');
}
playerResponse = {videoDetails: {videoId: 'stale-response', lengthSeconds: '240'}};
tick();
assert.equal(latest().duration, undefined, 'another song cannot supply the length');
const responseId = data.video_id;
player.getPlayerResponse = () => {
  data = {...data, video_id: 'duration-changed'};
  return {videoDetails: {videoId: responseId, lengthSeconds: '195'}};
};
tick();
assert.equal(latest().duration, undefined, 'a changing response getter cannot attach stale length');
"""
    result = subprocess.run([node, "-e", script], cwd=Path(__file__).resolve().parents[1],
                            text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr


def test_main_sensor_releases_replaced_media_and_stopped_callbacks():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required to exercise the extension main-world sensor')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const messages = [], timers = new Map(), windowHandlers = new Map();
let serial = 0, video, data = {video_id:'first', title:'First', author:'Artist'}, playlist = 'old-queue';
function media(position = 12) {
  const handlers = new Map();
  return {handlers, paused:true, muted:false, volume:.5, currentTime:position, duration:200,
    addEventListener(type, fn) { assert(!handlers.has(type)); handlers.set(type, fn); },
    removeEventListener(type, fn) { assert.equal(handlers.get(type), fn); handlers.delete(type); }};
}
video = media();
const player = {getVideoData:() => data, getPlaylistId:() => playlist,
  getCurrentTime:() => video?.currentTime};
const window = {postMessage:msg => messages.push(msg),
  addEventListener(type, fn) { assert(!windowHandlers.has(type)); windowHandlers.set(type, fn); },
  removeEventListener(type, fn) {
    if (windowHandlers.has(type)) { assert.equal(windowHandlers.get(type), fn); windowHandlers.delete(type); }
  }};
const context = {window, navigator:{}, URL, Date:{now:() => 30000},
  document:{querySelector:selector => selector === 'video' ? video : selector === '#movie_player' ? player : null},
  setInterval(fn) { timers.set(++serial, fn); return serial; }, clearInterval(id) { timers.delete(id); }};
const source = fs.readFileSync('extension/nowplaying_main.js', 'utf8');
const inject = () => vm.runInNewContext(source, context);
const poll = () => [...timers.values()].forEach(fn => fn());
const events = () => messages.filter(msg => msg.__tcPlayer && msg.__tcPlayer.kind !== 'listening')
  .map(msg => msg.__tcPlayer);
inject();
assert.equal(video.handlers.size, 9);
assert.equal(events().length, 0, 'binding a paused element must not manufacture a play');
for (let i = 0; i < 200; i++) {
  const old = video, stale = [...old.handlers.values()];
  video = media();
  stale.forEach(fn => fn()); // Replacement can precede the next periodic sample.
  assert.equal(events().length, 0);
  poll();
  assert.equal(old.handlers.size, 0);
  assert.equal(video.handlers.size, 9);
  stale.forEach(fn => fn());
  video = null;
  poll();
  assert.equal(events().length, 0);
  video = media();
  poll();
}
// Adopt the replacement identity only after reporting the previous track's exit.
video.currentTime = 73;
poll();
const old = video, stalePlay = old.handlers.get('play');
video = media(3); data = {video_id:'second', title:'Second', author:'Artist'}; playlist = 'new-queue';
poll();
assert.equal(old.handlers.size, 0);
assert.equal(events().length, 1);
assert.equal(events()[0].kind, 'track_exit');
assert.equal(events()[0].videoId, 'first');
assert.equal(events()[0].playlist, 'old-queue');
assert.equal(events()[0].position, 73);
stalePlay();
assert.equal(events().length, 1);
video.paused = false;
video.handlers.get('play')();
assert.equal(events().at(-1).kind, 'state');
assert.equal(events().at(-1).videoId, 'second');
assert.equal(events().at(-1).playlist, 'new-queue');
poll(); // A normal heartbeat still works.
assert.equal(events().at(-1).kind, 'tick');
windowHandlers.get('message')({source:window, origin:'https://music.youtube.com', data:{__tcSensorProbe:{version:4,id:'repair'}}});
assert.equal(messages.at(-1).__tcSensorProbeId, 'repair');
const timer = [...timers.values()][0];
const firstController = window.__tcNowPoller;
inject();
assert.equal(firstController, window.__tcNowPoller);
assert.equal(timers.size, 1);
assert.equal(video.handlers.size, 9);
// Replacing a compatible older implementation releases its listeners too.
const replacedCallbacks = [...video.handlers.values()];
window.__tcNowPoller.revision--;
inject();
assert(firstController.stopped);
assert.equal(timers.size, 1);
assert.equal(video.handlers.size, 9);
const afterReplacement = events().length;
replacedCallbacks.forEach(fn => fn()); timer();
assert.equal(events().length, afterReplacement, 'queued callbacks from a stopped sensor are inert');
const stoppedCallbacks = [...video.handlers.values()], stoppedTimer = [...timers.values()][0];
window.__tcNowPoller.stop();
window.__tcNowPoller.stop();
assert.equal(video.handlers.size, 0);
assert.equal(timers.size, 0);
assert.equal(windowHandlers.size, 0);
stoppedCallbacks.forEach(fn => fn()); stoppedTimer();
assert.equal(events().length, afterReplacement);
inject();
assert.equal(timers.size, 1);
assert.equal(video.handlers.size, 9);
window.__tcNowPoller.stop();
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr


def test_playback_ended_emits_from_dom_ended_and_background_player_state_zero_once():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required to exercise the extension main-world sensor')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const source = fs.readFileSync('extension/nowplaying_main.js', 'utf8');
const messages = [], timers = new Map();
let nextTimer = 1, playerState = 1, currentVideo = '7PQRWVqrST8', currentPlaylist = 'PLCnjxPSV_j8A';
const handlers = new Map();
const video = {
  paused: false, ended: false, muted: false, volume: 1, currentTime: 40, duration: 200,
  readyState: 4, seeking: false, error: null,
  addEventListener(name, fn) { handlers.set(name, fn); },
  removeEventListener(name) { handlers.delete(name); },
};
const player = {
  getVideoData: () => ({video_id: currentVideo, title: 'Song', author: 'Artist'}),
  getPlaylistId: () => currentPlaylist,
  getPlayerState: () => playerState,
  getCurrentTime: () => video.currentTime,
  getDuration: () => video.duration,
  getPlayerResponse: () => ({videoDetails: {videoId: currentVideo, lengthSeconds: '200'}}),
};
const doc = {
  hidden: false,
  title: 'Song - YouTube Music',
  querySelector: sel => sel === '#movie_player' ? player : sel.includes('video') ? video : null,
  addEventListener() {}, removeEventListener() {},
};
const window = {
  location: {origin: 'https://music.youtube.com'},
  ytcfg: {get: key => key === 'LOGGED_IN' ? true : ''},
  postMessage: msg => messages.push(msg),
  addEventListener() {}, removeEventListener() {},
};
const context = vm.createContext({
  window, document: doc, location: window.location, navigator: {},
  setInterval(fn) { const id = nextTimer++; timers.set(id, fn); return id; },
  clearInterval(id) { timers.delete(id); },
  Date, Math, Number, String, Array, Object,
});
vm.runInContext(source, context);
const poll = () => { for (const fn of timers.values()) fn(); };
const endedFrames = () => messages.map(m => m.__tcPlayer).filter(e => e?.kind === 'playback_ended');

// 1) Active playback -> DOM ended emits playback_ended once; subsequent polls do not duplicate.
poll();
video.ended = true;
video.paused = true;
handlers.get('ended')({isTrusted: true, target: video});
assert.equal(endedFrames().length, 1);
assert.deepEqual(
  {videoId: endedFrames()[0].videoId, playlist: endedFrames()[0].playlist, outputEnded: endedFrames()[0].outputEnded},
  {videoId: '7PQRWVqrST8', playlist: 'PLCnjxPSV_j8A', outputEnded: true}
);
poll();
assert.equal(endedFrames().length, 1, 'polling an already-ended song must not duplicate playback_ended');

// 2) Next song ends in a HIDDEN background tab via playerState === 0 without DOM ended firing.
currentVideo = 'NextSong123';
video.ended = false;
video.paused = false;
playerState = 1;
poll();
doc.hidden = true;
video.paused = true;
playerState = 0;
poll();
assert.equal(endedFrames().length, 2, 'hidden background tab must still emit playback_ended on playerState === 0');
assert.equal(endedFrames()[1].videoId, 'NextSong123');
assert.equal(endedFrames()[1].playlist, 'PLCnjxPSV_j8A');
poll();
assert.equal(endedFrames().length, 2, 'state === 0 polling must emit playback_ended only once per song');
window.__tcNowPoller.stop();
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
