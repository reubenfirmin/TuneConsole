"""Exercise the real MAIN-world radio observer against independent playback and page state."""
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("scenario", [
    "native_then_page", "strict_future", "retries_and_drift", "endpoint_guard",
    "other_playlist", "missing_sidebar", "refresh_errors", "reinjection",
    "counterpart_refresh", "counterpart_confirmed", "counterpart_trimmed", "counterpart_repeat",
    "unrelated_selected", "counterpart_other_playlist", "counterpart_wrong_index", "counterpart_stale_endpoint",
    "missing_row", "missing_row_repeat", "missing_row_wrong_playlist",
    "missing_row_absent_endpoint", "missing_row_no_playlist_endpoint",
    "malformed_automix", "malformed_counterpart", "playability_identity",
    "advance_local_handoff", "ended_not_swallowed_for_youtube_next",
    "ended_suppresses_stale_native_next_and_notifies_sensor",
    "enforce_retires_after_confirmation_and_never_yanks_or_loops",
    "enforce_skips_if_already_past_target",
    "enforce_ended_only_matches_ended_video_id",
    "enforce_already_on_target_does_not_interrupt",
    "enforce_wrong_next_on_playlist", "enforce_conflicting_playlist_does_not_hijack",
    "enforce_ad_does_not_interrupt", "enforce_still_playing_does_not_interrupt",
    "seed_attach", "seed_playlist_omitted", "seed_playlist_null", "seed_playlist_empty",
    "seed_bare_wrong_token", "seed_bare_other_song", "seed_bare_no_request", "seed_bare_endpoint_other_song",
    "seed_bare_player_playlist_stays_empty", "seed_bare_empty_player_guards",
    "seed_spa_rewrite", "seed_other_document", "seed_later", "seed_repeat", "seed_wrong_token", "seed_other_song", "seed_paused", "seed_no_request",
    "manual_saved", "manual_synced", "manual_other_account", "manual_repeat",
    "manual_missing_row", "manual_missing_row_repeat", "manual_missing_row_wrong_playlist",
    "manual_other_playlist", "manual_seed_attach", "manual_navigation_unavailable", "manual_navigation_rejoin",
    "manual_pending_stop", "manual_pending_replacement", "manual_pending_changed_song", "manual_pending_pause",
    "rejoin_same", "rejoin_stop", "rejoin_playlist", "rejoin_account", "rejoin_seed",
    "rejoin_target", "rejoin_pause", "rejoin_played", "rejoin_expired",
    "retry_end_gap", "retry_end_gap_backend", "retry_end_gap_long", "retry_ignored", "retry_stop", "retry_replacement",
    "retry_new_session", "retry_alias", "retry_moved", "retry_pause", "retry_expired", "retry_repeat",
    "omitted_end", "omitted_sample", "omitted_alias", "omitted_expiry", "omitted_stop",
    "omitted_replaced", "omitted_next", "omitted_healthy", "omitted_pause", "omitted_manual",
    "omitted_no_controller", "omitted_local",
    "same_song_different_playlist",
    "trimmed_row_index", "trimmed_row_index_repeat", "trimmed_row_index_other_playlist",
    "native_unavailable_then_ready", "player_ahead_of_selected_row",
    "stream_next_stale_selection", "stream_next_omitted", "stale_selection_ended",
    "stale_selection_ended_partial", "stale_selection_ended_alias", "stale_selection_ended_no_queue",
    "same_size_wrong_order", "stale_history",
    "prefix_desync_not_synced",
    "non_selected_counterpart_synced", "player_substituted_slot_matches_and_learns_alias",
    "next_counterpart_uses_saved_video", "force_refresh_bypasses_8s_cooldown",
    "video_id_groups_alias_sync",
    "backend_target_unowned", "backend_target_substituted", "loaded_queue_preserves_handles",
    "stale_index_omitted", "playlist_prefix_normalized", "unowned_builtin_next",
])
def test_radio_native_refresh_and_playlist_view(scenario):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the radio observer")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const scenario = process.argv[1];
const code = fs.readFileSync('extension/radio_session.js', 'utf8');
let now = 10000, current = 'v2', playlist = 'PLSESSION', nativePlaylist = playlist;
let nativeIds = ['v1', 'v2', 'old-next'], available = true;
let pageIds = ['v1', 'v2', 'old-next'], sidebarAvailable = true;
let nativeFails = false, viewFails = false, clicks = 0, toggleClicks = 0;
let expected = ['v1', 'v2', 'v3', 'v4'];
let selected = null, counterpart = null, savedIndex;
let rowCounterparts = {};
let rowPlaylists = {};
let rowSetIds = {};
let rowParams = {};
let builtinNextCalls = 0;
let videoIdGroups = null;
if (scenario === 'non_selected_counterpart_synced' || scenario === 'next_counterpart_uses_saved_video') {
  expected = ['BpzJgFM78us', 'Izvb_hYd1io', 'lnHEm3zSGrE'];
  nativeIds = ['BpzJgFM78us', 'Izvb_hYd1io', 'Xn37eZ3rTfs'];
  rowCounterparts = {2: ['lnHEm3zSGrE']};
  current = scenario === 'next_counterpart_uses_saved_video' ? 'Izvb_hYd1io' : 'BpzJgFM78us';
  selected = savedIndex = scenario === 'next_counterpart_uses_saved_video' ? 1 : 0;
}
if (scenario === 'player_substituted_slot_matches_and_learns_alias') {
  expected = ['BpzJgFM78us', 'Izvb_hYd1io', 'lnHEm3zSGrE', 'next4'];
  nativeIds = ['BpzJgFM78us', 'Izvb_hYd1io', 'Xn37eZ3rTfs', 'next4'];
  current = 'lnHEm3zSGrE';
  selected = savedIndex = 2;
}
if (scenario === 'video_id_groups_alias_sync') {
  expected = ['BpzJgFM78us', 'Izvb_hYd1io', 'lnHEm3zSGrE'];
  videoIdGroups = [['BpzJgFM78us'], ['Izvb_hYd1io'], ['lnHEm3zSGrE', 'Xn37eZ3rTfs']];
  nativeIds = ['BpzJgFM78us', 'Izvb_hYd1io', 'Xn37eZ3rTfs'];
  current = 'BpzJgFM78us';
  selected = savedIndex = 0;
}
if (scenario.startsWith('counterpart_') || scenario === 'unrelated_selected') {
  current = 'native-v2';
  counterpart = scenario === 'unrelated_selected' ? 'unrelated' : current;
  selected = 1;
  savedIndex = scenario === 'counterpart_wrong_index' ? 0 : 1;
  if (scenario === 'counterpart_confirmed') nativeIds = expected;
  if (scenario === 'counterpart_trimmed') { nativeIds = ['v2', 'v3', 'v4']; selected = 0; }
  if (scenario === 'counterpart_repeat') {
    expected = ['v1', 'v2', 'v3', 'v2', 'v4'];
    nativeIds = expected;
    selected = savedIndex = 3;
  }
  if (scenario === 'counterpart_other_playlist') nativePlaylist = 'OTHER';
}
if (scenario.startsWith('missing_row')) {
  nativeIds = scenario === 'missing_row_wrong_playlist' ? ['old-next'] : [];
  if (scenario === 'missing_row_wrong_playlist') nativePlaylist = 'OTHER';
  if (scenario === 'missing_row_repeat') expected = ['v1', 'v2', 'v3', 'v2', 'v4'];
}
if (scenario === 'malformed_counterpart') selected = 1;
if (scenario === 'advance_repeat') {
  expected = ['v1', 'v2', 'v2', 'v4'];
  selected = savedIndex = 1;
}
if (scenario.startsWith('trimmed_row_index')) {
  expected = Array.from({length: 59}, (_, index) => 'v' + index);
  current = 'v56';
  nativeIds = expected.slice(50, 57);
  selected = savedIndex = 6;
  if (scenario === 'trimmed_row_index_repeat') expected[40] = current;
  if (scenario === 'trimmed_row_index_other_playlist') nativePlaylist = 'OTHER';
}
if (scenario === 'seed_bare_player_playlist_stays_empty' || scenario === 'seed_bare_empty_player_guards') {
  current = 'v1';
  playlist = nativePlaylist = '';
  expected = ['v1', 'v2', 'v3'];
  nativeIds = ['v1'];
  selected = savedIndex = 0;
} else if (scenario.startsWith('seed_')) {
  playlist = nativePlaylist = 'RDAMVMv2';
  expected = ['v2', 'v3', 'v4'];
  nativeIds = ['v2', 'unwanted-automix'];
  if (scenario === 'seed_later') expected = ['v1', ...expected];
  if (scenario === 'seed_repeat') expected = [...expected, 'v2'];
}
if (scenario === 'prefix_desync_not_synced') {
  expected = ['v0', 'v1', 'v2', 'v3', 'v4', 'v5'];
  nativeIds = ['v0', 'v1', 'v2', 'old1', 'old2', 'v3', 'v4', 'v5'];
  current = 'v3';
  selected = 5;
  savedIndex = 5;
}
if (scenario === 'advance_over_unremoved_prefix') {
  expected = ['v0', 'v1', 'v2', 'new3', 'new4'];
  nativeIds = ['v0', 'v1', 'v2', 'old1', 'old2', 'new3', 'new4'];
  current = 'v2';
  selected = 2;
  savedIndex = 2;
}
const initialVideo = current;
const commands = [], listeners = [], navigations = [];
const video = {paused: false, currentTime: 30, duration: 300};
let endpoint = {clickTrackingParams: 'tracking', watchEndpoint: {
  videoId: current, playlistId: playlist, index: 7, startTimeSeconds: 123,
  playlistSetVideoId: 'set-v2', playerParams: 'music-config',
  watchEndpointMusicSupportedConfigs: {watchEndpointMusicConfig: {musicVideoType: 'ATV'}},
}};
if (scenario === 'missing_row_absent_endpoint') endpoint = null;
if (scenario === 'missing_row_no_playlist_endpoint') endpoint.watchEndpoint.playlistId = '';
if (scenario === 'counterpart_stale_endpoint') endpoint.watchEndpoint.videoId = 'v2';
if (scenario.startsWith('seed_playlist_') || scenario.startsWith('seed_bare_')) {
  playlist = nativePlaylist = '';
  delete endpoint.watchEndpoint.playlistId;
  if (scenario === 'seed_playlist_null') endpoint.watchEndpoint.playlistId = null;
  if (scenario === 'seed_playlist_empty') endpoint.watchEndpoint.playlistId = '';
  if (scenario === 'seed_bare_endpoint_other_song') endpoint.watchEndpoint.videoId = 'v1';
}
const forbidden = () => { throw Error('unexpected playback mutation'); };
const api = {
  getVideoData: () => ({video_id: current}), getPlaylistId: () => playlist,
  // Deliberately disagree with the native application queue.
  getPlaylist: () => expected,
  ...(scenario === 'unowned_builtin_next' ? {nextVideo() { builtinNextCalls++; }} : {}),
  playVideo: forbidden, pauseVideo: forbidden, seekTo: forbidden,
  loadPlaylist: forbidden, loadVideoById: forbidden,
};
const app = {polymerController: {
  getState: () => ({playerPage: {playerPageWatchNextResponse: {currentVideoEndpoint: endpoint}}}),
  dispatch: forbidden,
  handleQueueUpdateCommand(command) {
    commands.push(JSON.parse(JSON.stringify(command)));
    if (nativeFails) throw Error('temporary native failure');
  },
}, dispatchEvent(event) { navigations.push(JSON.parse(JSON.stringify(event.detail.endpoint))); }};
const queue = {queue: {store: {store: {getState: () => ({queue: available ? {
  items: nativeIds.map((id, i) => {
    const item = {playlistPanelVideoRenderer: {videoId: id,
      navigationEndpoint: {watchEndpoint: {playlistId: i in rowPlaylists ? rowPlaylists[i] : nativePlaylist,
        ...(rowSetIds[i] ? {videoId: id, playlistSetVideoId: rowSetIds[i]} : {}),
        ...(rowParams[i] ? {params: rowParams[i]} : {}),
        ...(i === selected ? {index: savedIndex} : (rowSetIds[i] || rowParams[i]) ? {videoId: id, index: i} : {})}}}};
    if (i === selected) return {playlistPanelVideoWrapperRenderer: {
      primaryRenderer: item, counterpart: scenario === 'malformed_counterpart' ? {contents: []} : [
        ...(counterpart ? [{counterpartRenderer: {playlistPanelVideoRenderer: {videoId: counterpart}}}] : []),
        ...(rowCounterparts[i] || []).map(cid => ({counterpartRenderer: {playlistPanelVideoRenderer: {videoId: cid}}})),
      ],
    }};
    if (rowCounterparts[i]?.length) return {playlistPanelVideoWrapperRenderer: {
      primaryRenderer: item,
      counterpart: rowCounterparts[i].map(cid => ({counterpartRenderer: {playlistPanelVideoRenderer: {videoId: cid}}})),
    }};
    return i % 2 ? {playlistPanelVideoWrapperRenderer: {primaryRenderer: item}} : item;
  }), autoplay: false, selectedItemIndex: selected ?? nativeIds.indexOf(current),
  automixItems: scenario === 'malformed_automix' ? {contents: []} : undefined,
} : null})}}}};
const toggle = {
  id: 'automix', localName: 'tp-yt-paper-toggle-button', checked: true,
  textContent: '', getAttribute: () => null,
  click() { toggleClicks++; this.checked = false; },
};
const link = {
  href: 'https://music.youtube.com/playlist?list=PLSESSION',
  click() { clicks++; if (viewFails) throw Error('temporary view failure'); },
};
const rows = () => pageIds.map(id => ({data: {
  playlistItemData: {videoId: id},
  navigationEndpoint: {watchEndpoint: {videoId: id, playlistId: 'unrelated-row-link'}},
  overlay: {musicItemThumbnailOverlayRenderer: {content: {musicPlayButtonRenderer: {
    playNavigationEndpoint: {watchEndpoint: {videoId: id, playlistId: 'PLSESSION'}},
  }}}},
}}));
const nextResults = [];
const window = {dispatchEvent(event) {
  assert.equal(event.type, 'tc-next-result');
  nextResults.push(event.detail.status);
}, addEventListener(type, callback, options) {
  listeners.push({type, callback, signal: options.signal});
}};
const context = vm.createContext({window, URL, URLSearchParams, AbortController, HTMLElement: class {},
  CustomEvent: class { constructor(type, options) { this.type = type; this.detail = options.detail; } },
  location: {href: 'https://music.youtube.com/playlist?list=PLSESSION',
    origin: 'https://music.youtube.com', reload: forbidden},
  Date: {now: () => now},
  document: {
    querySelector(selector) {
      if (selector === '.ad-showing, .ad-interrupting')
        return ['advance_ad', 'advance_ad_interrupting'].includes(scenario) ? {} : null;
      return {'ytmusic-app': app, 'ytmusic-player-queue': queue, '#movie_player': api, video,
      }[selector] || null;
    },
    querySelectorAll(selector) {
      if (selector.startsWith('ytmusic-playlist-shelf-renderer ')) return rows();
      if (selector.includes('a[href]')) return sidebarAvailable ? [link] : [];
      if (selector.includes('toggle-button')) return [toggle];
      return [];
    },
    addEventListener(type, callback, options) { listeners.push({type, callback, signal: options.signal}); },
  },
});
vm.runInContext(code, context);
const observer = window.__tcRadioSession;
const update = (refresh = true, ids = expected, forceRefresh = false) => observer.update({
  playlist: 'PLSESSION', videoIds: ids, videoIdGroups, refresh, forceRefresh,
});
const assertPlayback = () => {
  assert.equal(current, initialVideo);
  assert.equal(video.currentTime, 30);
  assert.equal(video.paused, scenario === 'seed_paused');
};

if (scenario.startsWith('trimmed_row_index')) {
  const result = update();
  const unique = scenario === 'trimmed_row_index';
  assert.equal(result.playback_synced, false, 'the loaded queue has no successor');
  assert.equal(commands.length, unique ? 1 : 0);
  if (unique) {
    assert.equal(result.savedIndex, 56, 'anchor to the saved occurrence, not the trimmed row index');
    assert.equal(result.refresh, 'requested');
    nativeIds = expected.slice(50);
    assert.equal(update().playback_synced, true, 'the fetched successors must be adopted');
  }
  assertPlayback();
  process.exit(0);
}

if (scenario === 'same_song_different_playlist') {
  window.ytcfg = {get: key => key === 'LOGGED_IN' ? true : ''};
  // A listener started the same video in a different Music playlist.
  // Only its playing row has a playlist ID.
  playlist = '';
  delete endpoint.watchEndpoint.playlistId;
  nativePlaylist = 'OTHER';
  const frame = {playlist: 'PLSESSION', videoIds: expected, refresh: true,
    advanceFrom: {indices: [1], brandId: ''}};
  observer.update(frame);
  assert.deepEqual(commands[0].queueUpdateCommand.fetchContentsCommand.watchEndpoint,
    {videoId: current, playlistId: 'PLSESSION'});
  video.ended = true;
  listeners.find(l => l.type === 'ended').callback({target: video, stopImmediatePropagation() {}});
  assert.deepEqual(navigations[0].watchEndpoint, {videoId: 'v3', playlistId: 'PLSESSION', index: 2});
  observer.cancel();
  for (const type of ['tc-next', 'ended']) {
    video.ended = type === 'ended';
    listeners.find(l => l.type === type).callback({target: video,
      preventDefault: forbidden, stopImmediatePropagation: forbidden});
  }
  assert.equal(navigations.length, 1, 'Stop leaves both manual and automatic transitions to Music');
  process.exit(0);
}

if (scenario.startsWith('rejoin_')) {
  window.ytcfg = {get: key => key === 'LOGGED_IN' ? true : ''};
  const frame = {playlist, videoIds: expected, advanceFrom: {indices: [1], brandId: ''}};
  observer.update(frame);
  observer.nativeNext();
  observer.cancel({disconnected: true});
  assert.equal(observer.inspect().expected, null);
  now += scenario === 'rejoin_expired' ? 130000 : 26000;
  if (scenario === 'rejoin_stop') observer.cancel();
  if (scenario === 'rejoin_pause') {
    video.paused = true;
    listeners.find(l => l.type === 'pause').callback({target: video});
    video.paused = false;
  }
  if (scenario === 'rejoin_played') current = 'v3';
  observer.checkAdvance();
  assert.equal(navigations.length, 0);
  const restored = {...frame};
  if (scenario === 'rejoin_playlist') restored.playlist = 'OTHER';
  if (scenario === 'rejoin_account') restored.advanceFrom = {indices: [1], brandId: 'OTHER'};
  if (scenario === 'rejoin_seed') restored.seedPlayback = {playbackId: 'replacement'};
  if (scenario === 'rejoin_target') restored.videoIds = ['v1','v2','new'];
  observer.update(restored);
  observer.checkAdvance();
  if (scenario === 'rejoin_same') {
    assert.equal(navigations[0].watchEndpoint.videoId, 'v3');
    current = 'v3';
    observer.checkAdvance();
  }
  current = initialVideo;
  observer.update(frame);
  now += 3000;
  observer.checkAdvance();
  assert.equal(navigations.length, scenario === 'rejoin_same' ? 1 : 0);
  process.exit(0);
}

if (scenario.startsWith('omitted_')) {
  window.ytcfg = {get: key => key === 'LOGGED_IN' ? true : ''};
  expected = [...Array.from({length:45}, (_, i) => 'track' + i),
    'ZzaqnOmV2fw', '9IqCAFk22Kc', 'Nim2CLdJ-0M'];
  nativeIds = [...expected.slice(0, 46), expected[47]];
  current = endpoint.watchEndpoint.videoId = expected[45];
  selected = savedIndex = 45;
  const frame = {playlist, videoIds: expected, refresh: true, advanceFrom: {indices: [45, 46], brandId: ''},
    videoIdGroups: expected.map((v, i) => i === 46 ? [v, 'alternate'] : [v])};
  const enforceNext = {videoId: expected[46], index: 46, endedVideoId: current};
  const sample = () => observer.checkAdvance({videoId: current, outputReady: true,
    paused: false, brandKnown: true, brandId: ''});
  assert.equal(observer.update(frame).mismatch, 'native[46]=Nim2CLdJ-0M saved[46]=9IqCAFk22Kc');
  sample();
  if (scenario === 'omitted_sample') {
    current = endpoint.watchEndpoint.videoId = expected[47];
    selected = savedIndex = 46;
    assert.equal(sample(), false);
    assert.equal(navigations.length, 0, 'unprompted song changes must never snap playback back');
    process.exit(0);
  }
  video.ended = true;
  listeners.find(l => l.type === 'ended').callback({target: video, stopImmediatePropagation() {}});
  assert.equal(navigations.length, 1);
  video.ended = false;
  current = endpoint.watchEndpoint.videoId = scenario === 'omitted_healthy' ? expected[46] : expected[47];
  selected = savedIndex = 46;
  if (scenario === 'omitted_stop') observer.cancel();
  if (scenario === 'omitted_replaced') observer.update({...frame, seedPlayback: {playbackId: 'new'}});
  if (scenario === 'omitted_next') observer.nativeNext();
  if (scenario === 'omitted_pause') {
    video.readyState = 4;
    video.paused = true;
    listeners.find(l => l.type === 'pause').callback({target: video});
  }
  if (scenario === 'omitted_local') {
    observer.update({...frame, advanceFrom: {brandId: '', indices: [], localAfter: [45]}});
  }
  if (scenario === 'omitted_manual') {
    observer.update({...frame, videoIds: [...expected, 'requested-next'],
      advanceFrom: {brandId: '', indices: [45, 46, 47]}});
    listeners.find(l => l.type === 'tc-next').callback({detail: {intentId: 'skip', videoId: current}});
    assert.equal(navigations.at(-1).watchEndpoint.videoId, 'requested-next');
    current = 'requested-next';
    assert.equal(sample(), false);
    process.exit(0);
  }
  now += 2100;
  if (['omitted_stop', 'omitted_replaced', 'omitted_next', 'omitted_healthy',
       'omitted_pause', 'omitted_local'].includes(scenario)) {
    assert.equal(sample(), false);
    assert.equal(navigations.length, 1);
    process.exit(0);
  }
  if (scenario === 'omitted_no_controller') {
    app.polymerController = null;
    assert.equal(sample(), true);
    now += 16000;
    assert.equal(sample(), false);
    assert.equal(navigations.length, 1);
    process.exit(0);
  }
  assert.equal(sample(), true);
  assert.equal(navigations.length, 2);
  assert(navigations.every(n => n.watchEndpoint.videoId === expected[46]));
  assert.equal(navigations.at(-1).watchEndpoint.index, undefined, 'avoid the stale native index');
  assert.equal(navigations.at(-1).watchEndpoint.playlistId, playlist);
  const attempts = navigations.length;
  assert.notEqual(observer.update({...frame, enforceNext}).enforce.status, 'confirmed');
  assert.equal(navigations.length, attempts);
  if (scenario === 'omitted_expiry') now += 16000;
  else current = scenario === 'omitted_alias' ? 'alternate' : expected[46];
  assert.equal(sample(), false);
  now += 3000;
  current = expected[47];
  assert.equal(sample(), false);
  observer.update({...frame, enforceNext});
  assert.equal(navigations.length, attempts, 'late recovery must not restart a completed or expired transition');
  process.exit(0);
}

if (scenario === 'backend_target_unowned') {
  listeners.find(l => l.type === 'tc-next').callback({detail: {
    intentId: 'b1', videoId: current,
    targetVideoId: 'v3', targetPlaylist: 'PLSESSION', targetIndex: 2, videoIds: expected,
  }});
  assert.deepEqual(nextResults, ['accepted']);
  assert.deepEqual(navigations[0].watchEndpoint, {videoId: 'v3', playlistId: 'PLSESSION', index: 2});
  process.exit(0);
}
if (scenario === 'backend_target_substituted') {
  window.ytcfg = {get: key => key === 'LOGGED_IN' ? true : ''};
  observer.update({playlist: 'PLSESSION', videoIds: expected, advanceFrom: {indices: [0, 1, 2], brandId: ''}});
  current = 'unmapped-underworld-alt';
  listeners.find(l => l.type === 'tc-next').callback({detail: {
    intentId: 'b2', videoId: current,
    targetVideoId: 'v3', targetPlaylist: 'PLSESSION', targetIndex: 2, videoIds: expected,
  }});
  assert.deepEqual(nextResults, ['accepted']);
  assert.equal(navigations[0].watchEndpoint.videoId, 'v3');
  process.exit(0);
}
if (scenario === 'loaded_queue_preserves_handles') {
  nativeIds = expected;
  selected = 1;
  savedIndex = 1;
  rowSetIds[2] = 'set-v3';
  rowParams[2] = 'params-v3';
  listeners.find(l => l.type === 'tc-next').callback({detail: {
    intentId: 'h1', videoId: current,
    targetVideoId: 'v3', targetPlaylist: 'PLSESSION', targetIndex: 2, videoIds: expected,
  }});
  assert.deepEqual(nextResults, ['accepted']);
  assert.deepEqual(navigations[0].watchEndpoint, {
    videoId: 'v3', playlistId: 'PLSESSION', index: 2,
    playlistSetVideoId: 'set-v3', params: 'params-v3',
  });
  process.exit(0);
}
if (scenario === 'stale_index_omitted') {
  // Loaded queue has 'v2' sitting at target.index 2; omit index rather than restarting 'v2'.
  nativeIds = ['v1', 'v3', 'v2', 'v4'];
  selected = 2;
  savedIndex = 2;
  listeners.find(l => l.type === 'tc-next').callback({detail: {
    intentId: 's1', videoId: current,
    targetVideoId: 'v3', targetPlaylist: 'PLSESSION', targetIndex: 2, videoIds: expected,
  }});
  assert.deepEqual(nextResults, ['accepted']);
  assert.deepEqual(navigations[0].watchEndpoint, {videoId: 'v3', playlistId: 'PLSESSION'});
  process.exit(0);
}
if (scenario === 'playlist_prefix_normalized') {
  playlist = 'RDAMPLPLSESSION';
  nativePlaylist = 'VLPLSESSION';
  nativeIds = expected;
  selected = savedIndex = 1;
  const result = update();
  assert.equal(result.playback_synced, true);
  assert.equal(result.refresh, 'confirmed');
  process.exit(0);
}
if (scenario === 'unowned_builtin_next') {
  available = false;
  playlist = '';
  listeners.find(l => l.type === 'tc-next').callback({detail: {intentId: 'u1', videoId: current}});
  assert.equal(builtinNextCalls, 1);
  assert.deepEqual(nextResults, ['accepted']);
  assert.equal(navigations.length, 0);
  process.exit(0);
}

if (scenario.startsWith('retry_')) {
  window.ytcfg = {get: key => key === 'LOGGED_IN' ? true : ''};
  if (scenario === 'retry_repeat') {
    expected = ['v1', 'v2', 'v2', 'v4'];
    selected = savedIndex = 1;
  }
  const frame = {playlist, videoIds: expected, advanceFrom: {indices: [1, 2], brandId: ''},
    videoIdGroups: expected.map((v, i) => i === 2 ? [v, 'alternate'] : [v])};
  observer.update(frame);
  if (scenario.startsWith('retry_end_gap')) {
    const controller = app.polymerController;
    app.polymerController = null;
    video.ended = true;
    let intercepted = false;
    listeners.find(l => l.type === 'ended').callback({target: video, stopImmediatePropagation() { intercepted = true; }});
    assert.equal(intercepted, true);
    observer.update(frame);
    observer.checkAdvance();
    assert.equal(navigations.length, 0);
    app.polymerController = controller;
    now += scenario === 'retry_end_gap_long' ? 30000 : 1400;
    const enforceNext = {videoId: 'v3', index: 2, endedVideoId: 'v2'};
    if (scenario === 'retry_end_gap_backend') observer.update({...frame, enforceNext});
    observer.checkAdvance();
    assert.equal(navigations.length, 1);
    observer.update({...frame, enforceNext});
    assert.equal(navigations.length, 1);
    assert.equal(navigations[0].watchEndpoint.videoId, 'v3');
    process.exit(0);
  }
  listeners.find(l => l.type === 'tc-next').callback({detail: {intentId: 'one', videoId: current}});
  assert.deepEqual(nextResults, ['accepted']);
  observer.update(frame);
  now += 1000;
  observer.checkAdvance();
  assert.equal(navigations.length, 1, 'allow Music to finish the first command');
  if (scenario === 'retry_stop') observer.cancel();
  if (scenario === 'retry_replacement') observer.update({...frame, videoIds: ['v1', 'v2', 'new']});
  if (scenario === 'retry_new_session') observer.update({...frame, seedPlayback: {playbackId: 'new'}});
  if (scenario === 'retry_alias') current = 'alternate';
  if (scenario === 'retry_moved') current = 'v4';
  if (scenario === 'retry_pause') video.paused = true;
  if (scenario === 'retry_expired') now += 30000;
  now += 1500;
  observer.checkAdvance();
  assert.equal(navigations.length, scenario === 'retry_ignored' ? 2 : 1);
  if (scenario === 'retry_ignored') {
    assert.deepEqual(navigations[1], navigations[0]);
    current = 'v3';
    observer.checkAdvance();
  }
  // Returning to the original song cannot revive a retired request.
  current = 'v2';
  video.paused = false;
  observer.update(frame);
  now += 3000;
  observer.checkAdvance();
  assert.equal(navigations.length, scenario === 'retry_ignored' ? 2 : 1);
  process.exit(0);
}

if (scenario.startsWith('manual_')) {
  window.ytcfg = {get: key => key === 'LOGGED_IN' ? true : ''};
  if (scenario === 'manual_synced') nativeIds = expected;
  if (scenario === 'manual_repeat') {
    expected = ['v1', 'v2', 'v2', 'v4']; nativeIds = ['v1', 'v2', 'wrong']; selected = savedIndex = 1;
  }
  if (scenario.startsWith('manual_missing_row')) {
    nativeIds = scenario === 'manual_missing_row_wrong_playlist' ? ['old-next'] : [];
    if (scenario === 'manual_missing_row_wrong_playlist') nativePlaylist = 'OTHER';
    if (scenario === 'manual_missing_row_repeat') expected = ['v1', 'v2', 'v3', 'v2', 'v4'];
  }
  if (scenario === 'manual_other_playlist') playlist = 'OTHER';
  const controller = app.polymerController;
  if (scenario.startsWith('manual_navigation_') || scenario.startsWith('manual_pending_'))
    app.polymerController = null;
  const token = 'a'.repeat(32);
  if (scenario === 'manual_seed_attach') {
    playlist = nativePlaylist = 'RDAMVMv2';
    nativeIds = ['v2', 'unwanted-automix'];
    context.location.href = 'https://music.youtube.com/watch?v=v2&tcPlayback=' + token;
  }
  const frame = {playlist: 'PLSESSION', videoIds: expected, advanceFrom: {
    indices: [1], brandId: scenario === 'manual_other_account' ? 'OTHER' : '',
  }, ...(scenario === 'manual_seed_attach' ? {seedPlayback: {videoId: 'v2', playbackId: token}} : {})};
  observer.update(frame);
  const skip = listeners.find(listener => listener.type === 'tc-next').callback;
  const request = () => ({detail: {intentId: 'one', videoId: initialVideo}});
  skip(request());
  if (!app.polymerController) {
    assert.deepEqual(nextResults, []);
    assert.equal(navigations.length, 0);
    if (scenario === 'manual_pending_stop') {
      observer.cancel();
      observer.update(frame);
    }
    if (scenario === 'manual_pending_replacement') observer.update({...frame, videoIds:['v1','v2','new']});
    if (scenario === 'manual_pending_changed_song') current = 'v3';
    if (scenario === 'manual_pending_pause') {
      video.paused = true;
      listeners.find(l => l.type === 'pause').callback({target: video});
      video.paused = false; // Play must not resurrect the earlier skip.
    }
    app.polymerController = controller;
    if (scenario === 'manual_navigation_rejoin') {
      observer.cancel({disconnected: true});
      skip(request());
      assert.deepEqual(nextResults, []);
      assert.equal(navigations.length, 0);
      observer.update(frame);
    }
    const retry = request();
    skip(retry);
    if (scenario.startsWith('manual_pending_')) assert.deepEqual(nextResults, ['stale']);
    current = initialVideo;
  }
  const shouldAdvance = ['manual_saved', 'manual_synced', 'manual_navigation_unavailable', 'manual_navigation_rejoin',
    'manual_repeat', 'manual_missing_row',
    'manual_missing_row_wrong_playlist', 'manual_other_playlist', 'manual_seed_attach'].includes(scenario);
  assert.equal(nextResults.includes('accepted'), shouldAdvance);
  assert.equal(navigations.length, shouldAdvance ? 1 : 0);
  if (navigations.length) {
    assert.deepEqual(navigations[0].watchEndpoint,
      {videoId: expected[2], playlistId: 'PLSESSION', index: 2});
    skip({preventDefault() {}, stopImmediatePropagation() {}});
    assert.equal(navigations.length, 1, 'one accepted boundary must not execute twice');
  }
  assertPlayback();
  process.exit(0);
}

if (scenario === 'seed_bare_player_playlist_stays_empty') {
  window.ytcfg = {get: key => key === 'LOGGED_IN' ? true : ''};
  const token = 'a'.repeat(32);
  context.location.href = 'https://music.youtube.com/watch?v=v1&tcPlayback=' + token;
  const seedPlayback = {videoId: 'v1', playbackId: token};
  // Song 1 starts bare with empty playerPlaylist and bare endpoint: attach PLSESSION.
  let result = observer.update({playlist: 'PLSESSION', videoIds: expected, refresh: true, seedPlayback});
  assert.equal(result.refresh, 'requested');
  assert.equal(result.playback_synced, false);
  assert.equal(result.autoplay, 'waiting for session playlist');
  assert.equal(commands.length, 1);
  assert.deepEqual(commands[0], {queueUpdateCommand: {fetchContentsCommand: {
    watchEndpoint: {videoId: 'v1', playlistId: 'PLSESSION'},
  }}});
  // Music loads PLSESSION into ytmusic-player-queue while #movie_player.getPlaylistId()
  // and currentVideoEndpoint.watchEndpoint.playlistId remain empty.
  nativePlaylist = 'PLSESSION';
  nativeIds = ['v1', 'v2', 'v3'];
  result = observer.update({playlist: 'PLSESSION', videoIds: expected, refresh: true, seedPlayback});
  assert.equal(result.refresh, 'confirmed');
  assert.equal(result.playback_synced, true);
  assert.equal(result.savedIndex, 0);
  assert.equal(result.autoplay, 'off');
  assert.equal(toggleClicks, 1);
  assert.equal(commands.length, 1, 'confirmed attached bare session must not spam refreshes');
  // Advance to song 2 while #movie_player.getPlaylistId() and endpoint.playlistId stay empty;
  // backend appends song 4.
  current = 'v2';
  selected = savedIndex = 1;
  endpoint.watchEndpoint.videoId = 'v2';
  expected = ['v1', 'v2', 'v3', 'v4'];
  result = observer.update({playlist: 'PLSESSION', videoIds: expected, refresh: true, seedPlayback});
  assert.equal(result.refresh, 'requested');
  assert.equal(result.playback_synced, false);
  assert.equal(result.savedIndex, 1);
  assert.equal(result.autoplay, 'off');
  assert.equal(commands.length, 2);
  assert.deepEqual(commands[1], {queueUpdateCommand: {fetchContentsCommand: {
    watchEndpoint: {videoId: 'v2', playlistId: 'PLSESSION'},
  }}});
  nativeIds = ['v1', 'v2', 'v3', 'v4'];
  result = observer.update({playlist: 'PLSESSION', videoIds: expected, refresh: true, seedPlayback});
  assert.equal(result.refresh, 'confirmed');
  assert.equal(result.playback_synced, true);
  assert.equal(result.savedIndex, 1);
  // Advance to song 3 with endpoint.playlistId now populated while #movie_player.getPlaylistId()
  // still remains empty; backend appends song 5.
  current = 'v3';
  selected = savedIndex = 2;
  endpoint.watchEndpoint.videoId = 'v3';
  endpoint.watchEndpoint.playlistId = 'PLSESSION';
  expected = ['v1', 'v2', 'v3', 'v4', 'v5'];
  result = observer.update({playlist: 'PLSESSION', videoIds: expected, refresh: true, seedPlayback,
    advanceFrom: {indices: [2], brandId: ''}});
  assert.equal(result.refresh, 'requested');
  assert.equal(result.playback_synced, false);
  assert.equal(commands.length, 3);
  const {index: _idx, startTimeSeconds: _start, ...expectedWatch} = endpoint.watchEndpoint;
  assert.deepEqual(commands[2], {queueUpdateCommand: {fetchContentsCommand: {
    clickTrackingParams: 'tracking', watchEndpoint: expectedWatch,
  }}});
  // The saved successor is known even when Music has no next row. A later
  // backend request for the same end must not start it twice.
  nativeIds = ['v1', 'v2', 'v3'];
  video.ended = true;
  let stopped = 0;
  const ended = listeners.find(listener => listener.type === 'ended');
  ended.callback({target: video, preventDefault() {}, stopImmediatePropagation() { stopped++; }});
  assert.equal(stopped, 1);
  assert.equal(navigations.length, 1);
  result = observer.update({playlist: 'PLSESSION', videoIds: expected, refresh: true, seedPlayback,
    enforceNext: {videoId: 'v4', index: 3, endedVideoId: 'v3'}});
  assert.equal(result.enforce.status, 'navigated');
  assert.equal(result.enforce.needed, true);
  assert.equal(navigations.length, 1);
  assert.deepEqual(navigations[0].watchEndpoint, {videoId: 'v4', playlistId: 'PLSESSION', index: 3});
  video.ended = false;
  current = initialVideo;
} else if (scenario === 'seed_bare_empty_player_guards') {
  nativePlaylist = 'PLSESSION';
  nativeIds = ['v1', 'v2', 'v3'];
  expected = ['v1', 'v2', 'v3', 'v4'];
  // 1. Unrelated bare song with stale session queue must not refresh, sync, or toggle autoplay.
  current = 'unrelated';
  endpoint.watchEndpoint.videoId = 'unrelated';
  let result = update();
  assert.equal(result.playback_synced, false);
  assert.equal(result.refresh, 'current song is not in saved playlist');
  assert.equal(result.autoplay, 'waiting for session playlist');
  assert.equal(commands.length, 0);
  assert.equal(toggleClicks, 0);
  // 2. Conflicting non-empty endpoint playlist must still be rejected.
  current = 'v1';
  endpoint.watchEndpoint.videoId = 'v1';
  endpoint.watchEndpoint.playlistId = 'OTHER';
  result = update();
  assert.equal(result.refresh, 'waiting for current playback endpoint');
  assert.equal(commands.length, 0);
  // 3. Conflicting non-empty player playlist must still be rejected even when nativePlaylist matches.
  playlist = 'OTHER';
  endpoint.watchEndpoint.playlistId = 'PLSESSION';
  toggle.checked = true;
  const clicksBefore = toggleClicks;
  result = update();
  assert.equal(result.refresh, 'different playlist playing');
  assert.equal(result.playback_synced, false);
  assert.equal(result.autoplay, 'waiting for session playlist');
  assert.equal(commands.length, 0);
  assert.equal(toggleClicks, clicksBefore);
} else if (scenario.startsWith('seed_')) {
  const token = 'a'.repeat(32);
  context.location.href = 'https://music.youtube.com/watch?v=v2&tcPlayback=' + token;
  if (['seed_spa_rewrite', 'seed_other_document'].includes(scenario)) {
    const original = context.location.href.replace(token,
      scenario === 'seed_other_document' ? 'b'.repeat(32) : token);
    window.performance = {getEntriesByType: () => [{name: original}]};
    if (scenario === 'seed_spa_rewrite')
      context.location.href = 'https://music.youtube.com/watch?v=v2';
  }
  if (scenario === 'seed_paused') video.paused = true;
  const result = observer.update({playlist: 'PLSESSION', videoIds: expected, refresh: true,
    ...(['seed_no_request','seed_bare_no_request'].includes(scenario) ? {} : {seedPlayback: {
      videoId: ['seed_other_song','seed_bare_other_song'].includes(scenario) ? 'v1' : 'v2',
      playbackId: ['seed_wrong_token','seed_bare_wrong_token'].includes(scenario) ? 'b'.repeat(32) : token,
    }})});
  const attaches = ['seed_attach', 'seed_spa_rewrite', 'seed_later',
    'seed_playlist_omitted','seed_playlist_null','seed_playlist_empty'].includes(scenario);
  assert.equal(commands.length, attaches ? 1 : 0);
  assert.equal(navigations.length, 0, 'queue attachment must never restart the sounding seed');
  assert.equal(clicks, 0);
  assert.equal(video.currentTime, 30);
  assert.equal(current, initialVideo);
  if (attaches) {
    assert.equal(result.refresh, 'requested');
    assert.deepEqual(commands[0], {queueUpdateCommand: {fetchContentsCommand: {
      watchEndpoint: {videoId: 'v2', playlistId: 'PLSESSION'},
    }}});
    assertPlayback();
    playlist = nativePlaylist = 'PLSESSION'; nativeIds = expected;
    endpoint.watchEndpoint.playlistId = playlist;
    assert.equal(update().playback_synced, true);
    assert.equal(commands.length, 1, 'confirmed attachment must not be fetched again');
  }
} else if (scenario === 'prefix_desync_not_synced') {
  const result = update();
  assert.equal(result.savedIndex, 3);
  assert.equal(result.playback_synced, false, 'stale prefix rows before current song must not pass as synced');
  assert.equal(result.refresh, 'requested');
  assert.equal(commands.length, 1);
  nativeIds = expected;
  selected = 3;
  savedIndex = 3;
  assert.equal(update(false).playback_synced, true);
} else if (scenario === 'non_selected_counterpart_synced' || scenario === 'video_id_groups_alias_sync') {
  const result = update();
  assert.equal(result.playback_synced, true, 'counterpart/alias row in tail must sync cleanly');
  assert.equal(result.refresh, 'confirmed');
  assert.equal(commands.length, 0);
} else if (scenario === 'player_substituted_slot_matches_and_learns_alias') {
  const result = update();
  assert.equal(result.savedIndex, 2, 'player-substituted track must match aligned slot instead of waiting for slot match');
  assert.equal(result.playback_synced, true);
  assert.equal(result.refresh, 'confirmed');
  // Advancing to track 3 must retain the learned Xn37eZ3rTfs <-> lnHEm3zSGrE alias for prefix verification.
  current = 'next4';
  endpoint.watchEndpoint.videoId = 'next4';
  selected = savedIndex = 3;
  const afterAdvance = update();
  assert.equal(afterAdvance.savedIndex, 3);
  assert.equal(afterAdvance.playback_synced, true);
  current = initialVideo;
} else if (scenario === 'next_counterpart_uses_saved_video') {
  window.ytcfg = {get: key => key === 'LOGGED_IN' ? true : ''};
  observer.update({playlist: 'PLSESSION', videoIds: expected, refresh: true,
    advanceFrom: {indices: [1], brandId: ''}});
  const skip = listeners.find(listener => listener.type === 'tc-next').callback;
  skip({});
  assert.deepEqual(nextResults, ['accepted']);
  assert.deepEqual(navigations[0].watchEndpoint, {videoId: expected[2], playlistId: 'PLSESSION', index: 2});
} else if (scenario === 'force_refresh_bypasses_8s_cooldown') {
  const first = update(true, expected, false);
  assert.equal(first.refresh, 'requested');
  assert.equal(commands.length, 1);
  now += 1500;
  const throttled = update(true, expected, false);
  assert.equal(throttled.refresh, 'waiting for native playlist refresh');
  assert.equal(commands.length, 1);
  const forced = update(true, expected, true);
  assert.equal(forced.refresh, 'requested', 'onReconciled forceRefresh must bypass 8s cooldown');
  assert.equal(commands.length, 2);
  // One fast follow-up retry after 2000ms handles brief YouTube /next eventual consistency.
  now += 1999;
  assert.equal(update().refresh, 'waiting for native playlist refresh');
  assert.equal(commands.length, 2);
  now += 1;
  assert.equal(update().refresh, 'requested');
  assert.equal(commands.length, 3);
  // Subsequent non-forced retries return to the 8000ms throttle.
  now += 7999;
  assert.equal(update().refresh, 'waiting for native playlist refresh');
  assert.equal(commands.length, 3);
  now += 1;
  assert.equal(update().refresh, 'requested');
  assert.equal(commands.length, 4);
} else if (scenario === 'advance_local_handoff' ||
           scenario === 'ended_not_swallowed_for_youtube_next' ||
           scenario === 'ended_suppresses_stale_native_next_and_notifies_sensor') {
  let brand = 'main';
  window.ytcfg = {get: key => key === 'LOGGED_IN' ? true : key === 'DELEGATED_SESSION_ID' ? brand : undefined};
  let sensorEndedCalls = 0;
  window.__tcNowPoller = {onEnded: () => { sensorEndedCalls++; }};
  if (scenario === 'ended_not_swallowed_for_youtube_next') {
    nativeIds = ['v1', 'v2', 'v3', 'v4'];
  }
  const frame = {playlist, videoIds: expected, refresh: true,
    advanceFrom: scenario === 'advance_local_handoff'
      ? {indices: [], localAfter: [1], brandId: brand}
      : {indices: [1], brandId: brand}};
  observer.update(frame);
  video.ended = true;
  let stopped = 0;
  const event = {target: video, preventDefault() {}, stopImmediatePropagation() { stopped++; }};
  const ended = listeners.find(listener => listener.type === 'ended');
  ended.callback(event);
  if (scenario === 'advance_local_handoff') {
    assert.equal(stopped, 1, 'localAfter must still suppress Music autoplay');
    assert.equal(sensorEndedCalls, 1, 'localAfter must notify our sensor before stopping propagation');
  } else if (scenario === 'ended_suppresses_stale_native_next_and_notifies_sensor') {
    assert.equal(stopped, 1, 'stale native next row must be prevented from playing discarded track');
    assert.equal(sensorEndedCalls, 1, 'stale native next guard must notify our sensor immediately');
  } else {
    assert.equal(stopped, 0, 'synced YouTube-to-YouTube ended must not be stopped');
  }
  assert.equal(navigations.length, scenario === 'ended_suppresses_stale_native_next_and_notifies_sensor' ? 1 : 0);
} else if (scenario.startsWith('enforce_')) {
  nativeIds = [];
  if (scenario === 'enforce_retires_after_confirmation_and_never_yanks_or_loops') {
    video.ended = true;
    const first = observer.update({playlist, videoIds: expected, refresh: true,
      enforceNext: {videoId: 'v3', index: 2, endedVideoId: 'v2'}});
    assert.equal(first.enforce.status, 'navigated');
    assert.equal(first.enforce.needed, true);
    assert.equal(first.enforce.fallbackReady, undefined, 'no full-tab reload fallback');
    assert.equal(navigations.length, 1);
    assert.deepEqual(navigations[0].watchEndpoint, {videoId: 'v3', playlistId: 'PLSESSION', index: 2});
    // Retry while SPA navigation is still in flight must NOT dispatch a second navigate or tab reload.
    const inflight = observer.update({playlist, videoIds: expected, refresh: true,
      enforceNext: {videoId: 'v3', index: 2, endedVideoId: 'v2'}});
    assert.equal(inflight.enforce.status, 'navigated');
    assert.equal(inflight.enforce.needed, true);
    assert.equal(inflight.enforce.fallbackReady, undefined);
    assert.equal(navigations.length, 1);
    // Once player moves to v3, enforce confirms and retires.
    current = 'v3';
    video.ended = false;
    endpoint.watchEndpoint.videoId = 'v3';
    const done = observer.update({playlist, videoIds: expected, refresh: true,
      enforceNext: {videoId: 'v3', index: 2, endedVideoId: 'v2'}});
    assert.equal(done.enforce.status, 'confirmed');
    assert.equal(done.enforce.needed, false);
    assert.equal(navigations.length, 1);
    // Later, if playback advances to v4 while playback_synced is still false and stale enforceNext arrives,
    // it MUST stay retired and never yank backwards to v3.
    current = 'v4';
    endpoint.watchEndpoint.videoId = 'v4';
    const afterAdvance = observer.update({playlist, videoIds: expected, refresh: true,
      enforceNext: {videoId: 'v3', index: 2, endedVideoId: 'v2'}});
    assert.equal(afterAdvance.enforce.status, 'confirmed');
    assert.equal(afterAdvance.enforce.needed, false);
    assert.equal(navigations.length, 1);
    // And if v3 ends before a fresh backend frame arrives, it MUST NOT restart v3.
    current = 'v3';
    video.ended = true;
    endpoint.watchEndpoint.videoId = 'v3';
    const afterTargetEnds = observer.update({playlist, videoIds: expected, refresh: true,
      enforceNext: {videoId: 'v3', index: 2, endedVideoId: 'v2'}});
    assert.equal(afterTargetEnds.enforce.status, 'confirmed');
    assert.equal(afterTargetEnds.enforce.needed, false);
    assert.equal(navigations.length, 1);
    video.ended = false;
    current = initialVideo;
  } else if (scenario === 'enforce_skips_if_already_past_target') {
    current = 'v4';
    endpoint.watchEndpoint.videoId = 'v4';
    const res = observer.update({playlist, videoIds: expected, refresh: true,
      enforceNext: {videoId: 'v3', index: 2, endedVideoId: 'v2'}});
    assert.equal(res.enforce.status, 'confirmed');
    assert.equal(res.enforce.needed, false);
    assert.equal(navigations.length, 0, 'must never yank playback backwards when already past target.index');
    current = initialVideo;
  } else if (scenario === 'enforce_ended_only_matches_ended_video_id') {
    current = 'v3';
    video.ended = true;
    endpoint.watchEndpoint.videoId = 'v3';
    const res = observer.update({playlist, videoIds: expected, refresh: true,
      enforceNext: {videoId: 'v3', index: 2, endedVideoId: 'v2'}});
    assert.equal(res.enforce.status, 'waiting');
    assert.equal(res.enforce.needed, false);
    assert.equal(navigations.length, 0, 'ended v3 must not re-trigger enforceNext meant for ended v2');
    video.ended = false;
    current = initialVideo;
  } else if (scenario === 'enforce_already_on_target_does_not_interrupt') {
    current = 'v3';
    endpoint.watchEndpoint.videoId = 'v3';
    const res = observer.update({playlist, videoIds: expected, refresh: true,
      enforceNext: {videoId: 'v3', index: 2, endedVideoId: 'v2'}});
    assert.equal(res.enforce.status, 'confirmed');
    assert.equal(res.enforce.needed, false);
    assert.equal(navigations.length, 0);
    assert.equal(commands.length, 1, 'queue refresh still runs when target is already playing');
    current = initialVideo;
  } else if (scenario === 'enforce_wrong_next_on_playlist') {
    current = 'old-next';
    endpoint.watchEndpoint.videoId = 'old-next';
    const res = observer.update({playlist, videoIds: expected, refresh: true,
      enforceNext: {videoId: 'v3', index: 2, endedVideoId: 'v2'}});
    assert.equal(res.enforce.status, 'navigated');
    assert.equal(res.enforce.needed, true);
    assert.equal(navigations.length, 1);
    assert.deepEqual(navigations[0].watchEndpoint, {videoId: 'v3', playlistId: 'PLSESSION', index: 2});
    current = initialVideo;
  } else if (scenario === 'enforce_conflicting_playlist_does_not_hijack') {
    playlist = 'OTHER';
    video.ended = true;
    const res = observer.update({playlist: 'PLSESSION', videoIds: expected, refresh: true,
      enforceNext: {videoId: 'v3', index: 2, endedVideoId: 'v2'}});
    assert.equal(res.enforce.status, 'different playlist playing');
    assert.equal(res.enforce.needed, false);
    assert.equal(navigations.length, 0);
    playlist = 'PLSESSION';
  } else if (scenario === 'enforce_ad_does_not_interrupt') {
    video.ended = true;
    const origQS = context.document.querySelector;
    context.document.querySelector = s => s === '.ad-showing, .ad-interrupting' ? {} : origQS(s);
    const res = observer.update({playlist, videoIds: expected, refresh: true,
      enforceNext: {videoId: 'v3', index: 2, endedVideoId: 'v2'}});
    assert.equal(res.enforce.status, 'ad playing');
    assert.equal(res.enforce.needed, false);
    assert.equal(navigations.length, 0);
  } else if (scenario === 'enforce_still_playing_does_not_interrupt') {
    video.ended = false;
    video.paused = false;
    const res = observer.update({playlist, videoIds: expected, refresh: true,
      enforceNext: {videoId: 'v3', index: 2, endedVideoId: 'v2'}});
    assert.equal(res.enforce.status, 'waiting');
    assert.equal(res.enforce.needed, false);
    assert.equal(navigations.length, 0);
  }
} else if (scenario.startsWith('missing_row')) {
  const result = update();
  assert.equal(result.native.selectedItem, null);
  assert.equal(result.playback_synced, false);
  const shouldRequest = ['missing_row', 'missing_row_absent_endpoint', 'missing_row_no_playlist_endpoint'].includes(scenario);
  assert.equal(commands.length, shouldRequest ? 1 : 0);
  if (shouldRequest) {
    assert.equal(result.refresh, 'requested');
    if (scenario !== 'missing_row') {
      assert.deepEqual(commands[0], {queueUpdateCommand: {fetchContentsCommand: {
        watchEndpoint: {videoId: 'v2', playlistId: 'PLSESSION'},
      }}});
    }
    nativeIds = expected;
    assert.equal(update().savedIndex, 1);
    assert.equal(update().playback_synced, true);
  }
} else if (scenario === 'malformed_automix' || scenario === 'malformed_counterpart') {
  const result = update();
  assert.equal(result.native.selectedItem.videoId, current);
  assert.equal(result.savedIndex, 1);
  assert.equal(result.refresh, 'requested');
  assert.equal(commands.length, 1);
} else if (scenario === 'playability_identity') {
  const status = 'CONTENT_CHECK_REQUIRED';
  const response = {playabilityStatus: {status}, videoDetails: {videoId: current}};
  api.getPlayerResponse = () => response;
  const playabilityBlocked = () => {
    const state = observer.inspect().player;
    return state.playlist_ytm_id === 'PLSESSION' && state.video_id === initialVideo &&
      (state.ended || !!state.error);
  };
  const watchUrl = 'https://music.youtube.com/watch?v=v2&list=PLSESSION';
  context.location.href = watchUrl;
  assert.equal(playabilityBlocked(), false, 'an already playing track must keep playing');
  video.paused = true;
  assert.equal(playabilityBlocked(), true);
  response.videoDetails.videoId = 'v1';
  assert.equal(playabilityBlocked(), false, 'a response naming a different video is stale');
  response.videoDetails.videoId = current;
  context.location.href = watchUrl.replace('v2', 'v3');
  assert.equal(playabilityBlocked(), false, 'a newly selected track may still be loading');
  context.location.href = watchUrl.replace('PLSESSION', 'OTHER');
  assert.equal(playabilityBlocked(), false, 'the same video can play in another playlist');
  context.location.href = 'https://music.youtube.com/playlist?list=OTHER';
  assert.equal(playabilityBlocked(), true, 'browsing keeps the loaded player and its endpoint');
  context.location.href = watchUrl;
  for (const ordinaryStatus of ['OK', undefined, '', {code: status}]) {
    response.playabilityStatus.status = ordinaryStatus;
    assert.equal(playabilityBlocked(), false, 'an ordinary pause is not a playability block');
  }
  video.paused = false;
} else if (scenario === 'counterpart_refresh') {
  assert.equal(update().refresh, 'requested');
  assert.equal(commands.length, 1);
  const watch = commands[0].queueUpdateCommand.fetchContentsCommand.watchEndpoint;
  assert.equal(watch.videoId, current, 'refresh retains the actual native video');
  assert(!('index' in watch) && !('startTimeSeconds' in watch));
  nativeIds = expected;
  assert.equal(update().playback_synced, true);
  assert.equal(commands.length, 1);
} else if (['counterpart_confirmed', 'counterpart_trimmed', 'counterpart_repeat'].includes(scenario)) {
  assert.equal(update().playback_synced, true);
  assert.equal(commands.length, 0);
} else if (counterpart) {
  assert.equal(update().playback_synced, false);
  assert.equal(commands.length, 0, 'unproven, stale or mismatched slots cannot authorize a refresh');
} else if (scenario === 'native_then_page') {
  // A fresh browse page and the embedded API must not hide a stale native future.
  pageIds = expected;
  let result = update();
  assert.equal(result.page_synced, true);
  assert.equal(result.playback_synced, false);
  assert.equal(result.refresh, 'requested');
  assert.equal(clicks, 0);
  const {index, startTimeSeconds, ...watch} = endpoint.watchEndpoint;
  assert.deepEqual(commands, [{queueUpdateCommand: {fetchContentsCommand: {
    clickTrackingParams: 'tracking', watchEndpoint: watch,
  }}}]);
  assert.equal(endpoint.watchEndpoint.index, 7, 'the original native endpoint is immutable');
  nativeIds = expected;
  pageIds = ['v1', 'v2', 'old-next'];
  // Queue execution and visible playlist rows can settle separately inside the extension.
  result = update(false);
  assert.equal(result.playback_synced, true);
  assert.equal(result.page_synced, false);
  assert.equal(result.viewRefresh, 'clicked');
  update(false);
  assert.equal(clicks, 1, 'click once per adopted saved version');
  pageIds = expected;
  assert.equal(update(false).page_synced, true);
  const nextVersion = [...expected, 'v5'];
  nativeIds = nextVersion;
  update(false, nextVersion);
  assert.equal(clicks, 2);
  assert.equal(commands.length, 1);
  assert.equal(toggleClicks, 1);
} else if (scenario === 'strict_future') {
  for (const ids of [
    ['v1', 'v2', 'v3'], ['v1', 'v2', 'v4', 'v3'],
    ['v1', 'v2', 'v3', 'v4', 'extra'], ['v1', 'v3', 'v4'],
  ]) {
    nativeIds = ids;
    assert.equal(update(false).playback_synced, false, JSON.stringify(ids));
  }
  nativeIds = expected;
  nativePlaylist = 'OTHER';
  assert.equal(update(false).playback_synced, false);
  nativePlaylist = playlist;
  available = false;
  assert.equal(update(false).playback_synced, false);
  available = true;
  // Only the future after the current song must match; history can be trimmed.
  nativeIds = ['v2', 'v3', 'v4'];
  assert.equal(update(false).playback_synced, true);
  assert.equal(commands.length, 0);
} else if (scenario === 'retries_and_drift') {
  update(); update();
  assert.equal(commands.length, 1);
  now += 7999; update();
  assert.equal(commands.length, 1);
  now += 1; update();
  now += 8000; update();
  now += 8000;
  assert.equal(update().refresh, 'requested');
  assert.equal(commands.length, 4, 'late provider readability must remain retryable inside the worker lifetime');
  nativeIds = expected;
  assert.equal(update().refresh, 'confirmed');
  nativeIds = ['v1', 'v2', 'late-stale-next'];
  assert.equal(update().refresh, 'requested');
  assert.equal(commands.length, 5, 'confirmed adoption resets the private drift repair throttle');
} else if (scenario === 'endpoint_guard') {
  endpoint.watchEndpoint.videoId = 'v1';
  assert.match(update().refresh, /waiting for current playback endpoint/);
  endpoint.watchEndpoint.videoId = current;
  endpoint.watchEndpoint.playlistId = 'OTHER';
  update();
  assert.equal(commands.length, 0);
  endpoint.watchEndpoint.playlistId = playlist;
  assert.equal(update().refresh, 'requested');
} else if (scenario === 'other_playlist') {
  playlist = 'OTHER';
  const result = update();
  assert.equal(result.playback_synced, false);
  assert.equal(commands.length, 0);
  assert.equal(clicks, 0);
  assert.equal(toggleClicks, 0);
} else if (scenario === 'missing_sidebar') {
  nativeIds = expected;
  sidebarAvailable = false;
  assert.equal(update(false).viewRefresh, 'playlist link unavailable');
  sidebarAvailable = true;
  assert.equal(update(false).viewRefresh, 'clicked');
  update(false);
  assert.equal(clicks, 1);
} else if (scenario === 'refresh_errors') {
  nativeFails = true;
  assert.match(update().refreshRequest.error, /temporary native failure/);
  update();
  assert.equal(commands.length, 1);
  now += 8000;
  nativeFails = false;
  assert.equal(update().refresh, 'requested');
  nativeIds = expected;
  viewFails = true;
  assert.match(update(false).viewRefreshError, /temporary view failure/);
  update(false);
  assert.equal(clicks, 1, 'a failed view click cannot cause an infinite click loop');
} else if (scenario === 'native_unavailable_then_ready') {
  expected = ['v1', 'v2', 'v3', 'v2', 'v4'];
  available = false;
  const beforeMount = update();
  assert.equal(beforeMount.refresh, 'native queue unavailable');
  assert.equal(beforeMount.native.available, false);
  assert.equal(commands.length, 0);
  available = true;
  selected = 1;
  savedIndex = 1;
  const afterMount = update();
  assert.equal(afterMount.refresh, 'requested');
  assert.equal(commands.length, 1);
} else if (scenario.startsWith('stale_selection_ended')) {
  expected = Array.from({length: 13}, (_, i) => 'track-' + i);
  nativeIds = scenario === 'stale_selection_ended_partial'
    ? expected.filter((_, index) => index !== 10) : expected.slice(0, 11);
  selected = savedIndex = 0;
  current = endpoint.watchEndpoint.videoId = expected[10];
  playlist = '';
  delete endpoint.watchEndpoint.playlistId;
  window.ytcfg = {get: key => key === 'LOGGED_IN' ? true : ''};
  const frame = {playlist: 'PLSESSION', videoIds: expected, refresh: true,
    advanceFrom: {indices: [10], brandId: ''}};
  if (scenario === 'stale_selection_ended_alias') {
    current = 'alternate-recording-id';
    frame.videoIdGroups = expected.map((id, index) => index === 10 ? [id, current] : [id]);
    endpoint.watchEndpoint.videoId = expected[0];
    nativePlaylist = 'OLD';
  }
  if (scenario === 'stale_selection_ended_no_queue') {
    available = false;
    endpoint = null;
  }
  const playing = current;
  video.ended = true;
  let stopped = 0;
  const end = () => listeners.find(l => l.type === 'ended').callback({target: video,
    preventDefault() {}, stopImmediatePropagation() { stopped++; }});
  if (scenario === 'stale_selection_ended_partial') {
    rowPlaylists = {0: undefined};
    observer.update({...frame, videoIds: [...expected, current]});
    end();
    assert.equal(stopped, 0, 'a repeated playing song is ambiguous');
    assert.equal(navigations.length, 0);
  }
  assert.equal(observer.update(frame).playback_synced, false);
  assert.deepEqual(commands.at(-1).queueUpdateCommand.fetchContentsCommand.watchEndpoint,
    {videoId: playing, playlistId: 'PLSESSION'});
  end();
  assert.equal(stopped, 1);
  assert.equal(navigations.length, 1);
  assert.deepEqual(navigations[0].watchEndpoint, {videoId: expected[11], playlistId: 'PLSESSION', index: 11});
  observer.update({...frame, enforceNext: {videoId: expected[11], index: 11, endedVideoId: current}});
  assert.equal(navigations.length, 1);
  video.ended = false;
  current = expected[11];
  observer.update({...frame, enforceNext: {videoId: expected[11], index: 11, endedVideoId: playing}});
  current = playing;
  observer.update(frame);
  video.ended = true;
  listeners.find(l => l.type === 'ended').callback({target: video,
    preventDefault() {}, stopImmediatePropagation() { stopped++; }});
  assert.equal(navigations.length, 2, 'a deliberate replay has its own real end');
  current = initialVideo;
} else if (scenario === 'stream_next_stale_selection' || scenario === 'stream_next_omitted') {
  expected = ['closer', 'barbarella', 'nawa'];
  nativeIds = ['closer', 'old1', 'old2'];
  selected = savedIndex = 0;
  current = endpoint.watchEndpoint.videoId = 'barbarella';
  if (scenario === 'stream_next_omitted') {
    playlist = '';
    delete endpoint.watchEndpoint.playlistId;
  }
  // Neither an ambiguous repeat nor a conflicting playlist can authorize repair.
  update(true, [...expected, current]);
  nativePlaylist = 'OTHER';
  update();
  nativePlaylist = 'PLSESSION';
  endpoint.watchEndpoint.playlistId = 'OTHER';
  update();
  endpoint.watchEndpoint.playlistId = playlist;
  assert.equal(commands.length, 0);
  const pending = update();
  assert.equal(pending.refresh, 'requested');
  assert.equal(pending.playback_synced, false);
  assert.equal(pending.savedIndex, null);
  assert.deepEqual(commands, [{queueUpdateCommand: {fetchContentsCommand: {
    watchEndpoint: {videoId: current, playlistId: 'PLSESSION'},
  }}}]);
  nativeIds = ['closer', 'nawa'];
  savedIndex = 1;
  assert.equal(update().playback_synced, false, 'a stale row index cannot make Closer an alias of Barbarella');
  savedIndex = 0;
  nativeIds = expected;
  assert.equal(update().playback_synced, false, 'the old selection alone is still stale');
  selected = savedIndex = 1;
  assert.equal(update().playback_synced, true);
  assert.equal(commands.length, 1);
  assert.equal(navigations.length, 0);
  current = initialVideo;
} else if (scenario === 'same_size_wrong_order' || scenario === 'stale_history') {
  const history = scenario === 'stale_history';
  nativeIds = history ? ['old', 'v2', 'v3', 'v4'] : ['v1', 'v2', 'v4', 'v3'];
  const mismatch = history ? 'native[0]=old saved[0]=v1' : 'native[2]=v4 saved[2]=v3';
  for (let i = 0; i < 4; i++) {
    const result = update();
    assert.equal(result.mismatch, mismatch);
    assert.equal(result.refresh, 'requested');
    assert.equal(result.playback_synced, false);
    now += 8000;
  }
  assert.deepEqual(commands[1].queueUpdateCommand.fetchContentsCommand,
    {watchEndpoint: {videoId: current, playlistId: playlist}});
  assert.equal(update().refresh, 'waiting for native playlist refresh');
  nativeIds = ['v1', 'v2', 'new', 'v4'];
  assert.equal(update().refresh, 'requested', 'changed mismatch bypasses backoff');
  nativeIds = expected;
  assert.equal(update().refresh, 'confirmed');
  assert.equal(update().mismatch, '');
  assert.equal(commands.length, 5);
} else if (scenario === 'player_ahead_of_selected_row') {
  // Music's player can advance to v3 before its Polymer queue store and endpoint update.
  current = 'v3';
  selected = 1; // Store still points at v2.
  const transient = update();
  assert.equal(transient.refresh, 'waiting for native slot match');
  assert.equal(transient.native.selectedItem.videoId, 'v2');
  assert.equal(commands.length, 0);
  nativeIds = ['v1', 'v2', 'v3', 'old-next'];
  selected = 2; // Store catches up before endpoint.
  assert.equal(update().refresh, 'waiting for current playback endpoint');
  endpoint.watchEndpoint.videoId = 'v3'; // Endpoint catches up too.
  const settled = update();
  assert.equal(settled.refresh, 'requested');
  assert.equal(commands.length, 1);
  current = initialVideo;
} else if (scenario === 'reinjection') {
  vm.runInContext(code, context);
  assert.equal(window.__tcRadioSession, observer);
  assert.equal(listeners.length, 3);
  const firstListeners = [...listeners];
  let disposed = 0;
  window.__tcRadioSession = {version: -1, dispose() { observer.dispose(); disposed++; }};
  vm.runInContext(code, context);
  assert.equal(disposed, 1);
  assert.notEqual(window.__tcRadioSession, observer);
  assert(firstListeners.every(listener => listener.signal.aborted));
  assert(listeners.slice(firstListeners.length).every(listener => !listener.signal.aborted));
}
assertPlayback();
"""
    result = subprocess.run([node, "-e", script, scenario], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, check=False, timeout=15)
    assert result.returncode == 0, result.stderr
