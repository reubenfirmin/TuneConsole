"""Exercise playback ownership and playlist replacement with the real service worker."""
import shutil
import json
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("scenario", [
    "audible", "heartbeat", "pending", "concurrent", "no_music", "leaving", "tab_muted", "media_muted",
    "sole_tab_muted", "sole_media_muted", "sole_zero_volume", "selected_muted", "native_video",
    "rating_handoff",
    "next_account", "next_account_legacy", "next_account_upgrade",
    "paused_resume", "paused_closed", "paused_legacy",
    "tv_pause", "tv_pause_failed", "tv_pause_legacy", "tv_pause_no_music",
    "tv_delayed_play", "tv_delayed_heartbeat", "tv_delayed_state",
    "confirmed_pause", "confirmed_lost_reply", "confirmed_missing_receiver", "confirmed_legacy",
    "generated_mixed_track",
    "playlist_context_standalone", "playlist_context_account", "playlist_context_video",
    "playlist_context_document", "playlist_context_end", "playlist_context_mirror",
    "playlist_context_mirror_prefixed", "playlist_context_mirror_queue",
    "radio_loaded_tab", "radio_loading_tab",
    "radio_native_playing", "radio_native_during_dispatch", "radio_native_stale",
    "radio_native_wrong_queue", "radio_native_muted",
    "radio_native_behind_relay", "radio_native_verifying", "radio_native_verifying_muted",
    "early_playback_start", "early_playback_stale",
])
def test_playlist_launch_reuses_and_controls_the_playing_tab(scenario):
    run_playlist_scenario(scenario)


def run_playlist_scenario(scenario, navigation=None):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the extension service worker")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const scenario = process.argv[1];
const event = () => ({listeners: [], addListener(fn) { this.listeners.push(fn); },
  removeListener(fn) { this.listeners = this.listeners.filter(listener => listener !== fn); }});
const app = {id: 1, url: 'http://127.0.0.1:8765/', active: true};
const old = {id: 2, url: 'https://music.youtube.com/watch?v=autoplay&list=RDAMVMautoplay',
             active: false, audible: ['audible', 'tab_muted', 'media_muted'].includes(scenario), lastAccessed: 1};
const browsing = {id: 3, url: 'https://music.youtube.com/', active: true, lastAccessed: 100};
if (scenario==='radio_loaded_tab' || scenario.startsWith('radio_native_')) browsing.status='complete';
if (scenario==='radio_loading_tab') browsing.status='loading';
if (scenario === 'tab_muted') Object.assign(browsing, {audible: true, mutedInfo: {muted: true}});
if (scenario === 'media_muted') browsing.audible = true;
let tabs = [app, old, browsing];
if (scenario.startsWith('sole_') || scenario==='native_video') tabs=[app,old];
if (['sole_tab_muted','selected_muted'].includes(scenario)) old.mutedInfo={muted:true};
if (scenario==='selected_muted') {old.active=true;browsing.active=false;}
if (scenario === 'pending') {
  tabs = [app, {id: 2, url: 'about:blank', pendingUrl: old.url, status: 'loading'}];
}
if (['concurrent', 'no_music', 'tv_pause_no_music'].includes(scenario)) {
  tabs = [app, {id: 8, url: 'https://music.youtube.com.evil.example/'}];
}
if (scenario === 'leaving') tabs = [app, {...old, pendingUrl: 'https://example.org/'}];
const messages = [], frames = [], created = [], updated = [], pageNavigations = [];
const rescueTimers = new Set();
let receiverUpgraded = false;
const runtime = {onMessage: event(), onStartup: event(), onInstalled: event(),
  getManifest: () => ({version: '0.1.24'})};
const sockets = [];
class Socket {
  static OPEN = 1;
  static CLOSED = 3;
  constructor() { this.readyState = 0; sockets.push(this); }
  send(frame) { frames.push(JSON.parse(frame)); }
}
const chrome = {
  runtime,
  tabs: {
    query: async ({url} = {}) => tabs.filter(t => !url || t.url.startsWith('https://music.youtube.com/')),
    get(id, callback) {
      const tab = tabs.find(t => t.id === id);
      if (callback) callback(tab);
      return Promise.resolve(tab);
    },
    update: async (id, changes) => {
      const tab = tabs.find(t => t.id === id);
      assert(tab);
      updated.push({id, ...changes});
      Object.assign(tab, changes);
      if (changes.url) delete tab.pendingUrl;
      return tab;
    },
    create: async properties => {
      created.push(properties);
      // Chrome has not committed the first document yet when another launch arrives.
      const tab = {id: 10, url: 'about:blank', pendingUrl: properties.url};
      tabs.push(tab);
      return tab;
    },
    sendMessage: async (id, msg) => {
      messages.push({id, ...msg});
      if (scenario.startsWith('early_playback_') && msg.type === 'ensure-playing')
        return {playing:true,videoId:'song',playlist:'PL_new',
          playbackId:(scenario==='early_playback_stale'?'b':'a').repeat(32)};
      if (scenario.startsWith('next_account') && msg.type === 'sensor-ping')
        return {ok:true,receiverRevision:scenario==='next_account' || receiverUpgraded?32:14,
          documentToken:'document'};
      if (scenario.startsWith('confirmed_')) {
        if (msg.type==='sensor-ping') return {ok:true,receiverRevision:scenario==='confirmed_legacy'?31:32};
        if (msg.type==='player-control') {
          const attempts = messages.filter(message=>message.type==='player-control').length;
          if (scenario==='confirmed_lost_reply') throw Error('The message port closed before a response was received.');
          if (scenario==='confirmed_missing_receiver' && attempts===1)
            throw Error('Could not establish connection. Receiving end does not exist.');
          return {ok:true,paused:true,videoId:'song'};
        }
      }
      if(msg.type==='sensor-ping')return {ok:true,receiverRevision:scenario==='paused_legacy'?8:
        scenario.startsWith('tv_')?scenario==='tv_pause_legacy'?9:11:32,
        documentToken:'document',mainVersion:4,mainRevision:28,mainAgeMs:0};
      if(msg.type==='pause-for-tv')return {ok:true,paused:scenario!=='tv_pause_failed'};
      if(scenario==='rating_handoff' && msg.type==='rate')
        return {ok:msg.videoId===(id===2?'A':'B'),error:'The playing song changed'};
      return {ok: true};
    },
    onUpdated: event(), onRemoved: event(),
  },
  scripting: {executeScript: async ({args}) => {
    if (scenario==='next_account_upgrade') receiverUpgraded = true;
    if (args) {
      pageNavigations.push(args[0]);
      if (scenario==='radio_native_during_dispatch') await reportNativeStart();
      return [{result:true}];
    }
    return [{documentId: 'departing'}];
  }},
  storage: {session: {get: async () => ({})}},
  windows: {onRemoved: event()},
  alarms: {create() {}, onAlarm: event()},
};
const context = vm.createContext({chrome, WebSocket: Socket, URL,
  console: {log() {}, warn() {}}, setTimeout(fn, delay) {
    if (delay === 2500) rescueTimers.add(fn);
    return fn;
  }, clearTimeout(fn) { rescueTimers.delete(fn); },
});
const {playback, tabs: musicTabs} = require('./tests/extension_worker.cjs').loadWorker(context);
sockets[0].readyState = Socket.OPEN;
const report = async (id, msg) => {
  const tab = tabs.find(t => t.id === id);
  const senderUrl = tab.url === 'about:blank' ? tab.pendingUrl : tab.url;
  for (const listener of runtime.onMessage.listeners) listener(msg, {tab, url: senderUrl});
  await playback.drained;
};
const nativeStart = () => ({
  type:'pevent', kind:'native-playing', videoId:'song',
  playlist:scenario==='radio_native_wrong_queue'?'PL_other':'RDAMPLPL_new',
  playingAt:Date.now() - (scenario==='radio_native_stale'?5000:0), playingSource:'media-event',
  paused:false, muted:scenario==='radio_native_muted', volume:1, brandKnown:true,
});
const reportNativeStart = () => report(browsing.id, nativeStart());
const next = 'https://music.youtube.com/watch?list=PL_new';
(async () => {
  if (scenario.startsWith('early_playback_')) {
    tabs = [app, old];
    const target = 'https://music.youtube.com/watch?v=song&list=PL_new';
    await sockets[0].onmessage({data:JSON.stringify({type:'navigate',url:target,playbackId:'a'.repeat(32)})});
    await new Promise(setImmediate);
    const resume = messages.filter(message => message.type==='ensure-playing');
    assert.equal(resume.length, 1, 'resume must begin without waiting for the foreground fallback');
    assert.equal(resume[0].playbackId, 'a'.repeat(32));
    assert(!updated.some(change => change.active), 'quiet resume must not steal focus');
    assert.equal(rescueTimers.size, scenario==='early_playback_stale'?1:0,
      'only output from the requested document can cancel recovery');
    return;
  }
  if (scenario === 'playlist_context_capture') {
    tabs = [app, old];
    const navigation = JSON.parse(process.argv[2]);
    await sockets[0].onmessage({data: JSON.stringify(navigation)});
    await new Promise(setImmediate);
    const sample = {type:'pevent', kind:'state', state:'playing',
      videoId:new URL(navigation.url).searchParams.get('v'), playbackId:navigation.playbackId,
      position:12, duration:300, paused:false, volume:1, brandKnown:true, brandId:''};
    for (const message of [sample, {...sample, type:'play', title:'Song 0', artist:'Artist',
        videoVerified:true, outputReady:true}]) {
      playback.receive(message, {tab:old, url:old.url, documentId:'current'});
      await playback.drained;
    }
    process.stdout.write(JSON.stringify(frames.filter(frame => frame.type==='pevent' || frame.type==='play')));
    return;
  }
  if (scenario.startsWith('playlist_context_')) {
    tabs = [app, old];
    const mirror = scenario.includes('_mirror') ? 'PL_saved_radio' : '';
    const sampledPlaylist = scenario.endsWith('_prefixed') ? 'RDAMPL' + mirror : mirror;
    const target = 'https://music.youtube.com/watch?v=song' + (mirror ? '&list=' + mirror + '&index=22' : '');
    const token = 'a'.repeat(32), scope = '@playlist:canonical';
    const launch = async (playlistContext, playbackId = token) => {
      await sockets[0].onmessage({data: JSON.stringify({type:'navigate', url:target,
        playbackId, playlistContext})});
      await new Promise(setImmediate);
    };
    const sample = {type:'pevent', kind:'state', state:'playing', videoId:'song',
      position:12, duration:300, paused:false, volume:1, brandKnown:true, brandId:'main', playbackId:token,
      playlist:sampledPlaylist};
    const receive = async (sample, documentId = 'current') => {
      playback.receive(sample, {tab:old, url:old.url, documentId});
      await playback.drained;
      return frames.at(-1);
    };
    await launch(scope);
    const dispatched = new URL(updated.at(-1).url);
    assert.equal(dispatched.searchParams.get('tcPlayback'), token);
    assert.equal(dispatched.searchParams.get('list') || '', mirror);
    if (mirror) assert.equal(dispatched.searchParams.get('index'), '22');
    assert.equal((await receive(sample, 'departing')).playlistContext, undefined);
    // Native playing events arrive before the richer now-playing frame.
    assert.equal((await receive(sample)).playlistContext, scope);
    const live = {...sample, type:'play', title:'Song', artist:'Artist',
      videoVerified:true, outputReady:true};
    const observed = await receive(live);
    assert.equal(observed.playlistContext, scope);
    assert.equal(observed.playlist, sampledPlaylist, 'the native queue must remain unchanged');
    assert.equal(observed.generatedSelection, false);
    if (scenario.endsWith('_standalone')) {
      const next = 'b'.repeat(32);
      await launch(undefined, next);
      assert.equal((await receive({...live, playbackId:next}, 'next')).playlistContext, undefined);
      assert.equal((await receive(live)).playlistContext, undefined, 'old output cannot revive playlist attribution');
    } else if (scenario.endsWith('_account')) {
      assert.equal((await receive({...live, brandId:'other'})).playlistContext, undefined);
      assert.equal((await receive(live)).playlistContext, undefined);
    } else if (scenario.endsWith('_video')) {
      assert.equal((await receive({...live, videoId:'different'})).playlistContext, scope);
      assert.equal((await receive({...live, type:'now-heartbeat', videoId:'different'})).playlistContext, scope,
        'native progression carries a candidate; backend validates song membership');
      assert.equal((await receive(live)).playlistContext, scope);
    } else if (scenario.endsWith('_document')) {
      assert.equal((await receive(live, 'other-document')).playlistContext, undefined);
      assert.equal((await receive(live)).playlistContext, undefined);
    } else if (scenario.endsWith('_queue')) {
      assert.equal((await receive({...live, playlist:'PL_unrelated'})).playlistContext, scope);
      assert.equal((await receive(live)).playlistContext, scope);
    } else {
      await receive({...sample, kind:'mixed-ended'});
      assert.equal((await receive(live)).playlistContext, scope,
        'a native song end does not end the document playlist candidate');
    }
    // A fresh request may select the same video from a different playlist.
    const next = 'c'.repeat(32);
    await launch('@playlist:next', next);
    assert.equal((await receive(live)).playlistContext, undefined);
    assert.equal((await receive({...live, playbackId:next}, 'next')).playlistContext, '@playlist:next');
    return;
  }
  if (scenario === 'generated_mixed_track') {
    tabs = [app, old];
    const target = 'https://music.youtube.com/watch?v=song';
    await sockets[0].onmessage({data: JSON.stringify({type:'navigate', url:target, generatedSelection:true})});
    await new Promise(setImmediate);
    assert.deepEqual(updated, [{id:2, url:target}]);
    const sample = {type:'play', videoId:'song', title:'Song', artist:'Artist',
      videoVerified:true, outputReady:true, brandKnown:true, brandId:'main'};
    const receive = async (sample, documentId) => {
      playback.receive(sample, {tab:old, url:target, documentId});
      await playback.drained;
      return frames.at(-1);
    };
    assert.equal((await receive(sample, 'departing')).generatedSelection, false);
    assert.equal((await receive(sample, 'current')).generatedSelection, true);
    await receive({type:'now-heartbeat'}, 'current');
    await receive({type:'pevent', kind:'rate', videoId:'other', brandId:'main', brandKnown:true}, 'current');
    assert.equal((await receive(sample, 'current')).generatedSelection, true,
      'unrelated curation and sparse legacy presence must not clear the selected track');
    const different = await receive({...sample, brandId:'other'}, 'current');
    assert.equal(different.brandId, 'other');
    assert.equal(different.generatedSelection, false);
    assert.equal((await receive(sample, 'current')).generatedSelection, false);
    return;
  }
  if (scenario.startsWith('radio_')) {
    const target='https://music.youtube.com/watch?v=song&list=PL_new';
    await playback.navigate(target,'radio-start');
    const loaded=scenario!=='radio_loading_tab';
    assert.deepEqual(pageNavigations, loaded?[target]:[]);
    assert.deepEqual(updated, loaded?[]:[{id:3,url:target}]);
    assert.equal(created.length,0);
    const report=frames.find(frame=>frame.type==='radio-launch-timing');
    assert.equal(report.launchId,'radio-start');
    assert.equal(report.method,loaded?'loaded-tab':'tab-update');
    assert(report.dispatchedAt>=report.selectedAt && report.selectedAt>=report.admittedAt &&
      report.admittedAt>=report.receivedAt);
    if (['radio_native_behind_relay', 'radio_native_verifying', 'radio_native_verifying_muted'].includes(scenario)) {
      const timer = [...rescueTimers][0];
      const get = chrome.tabs.get;
      let release;
      if (scenario === 'radio_native_behind_relay') {
        const list = musicTabs.list;
        musicTabs.list = () => new Promise(resolve => { release = resolve; });
        playback.receive({type: 'pevent', kind: 'state', state: 'playing'}, {tab: old, url: old.url});
        await new Promise(setImmediate);
        musicTabs.list = list;
      } else {
        chrome.tabs.get = () => new Promise(resolve => { release = resolve; });
      }
      const confirmation = reportNativeStart();
      chrome.tabs.get = get;
      await new Promise(setImmediate);
      const recovering = timer();
      await new Promise(setImmediate);
      assert.deepEqual(updated, [], 'recovery must wait for a matching native start already received');
      if (scenario === 'radio_native_behind_relay') release(tabs);
      else release({...browsing, mutedInfo: {muted: scenario.endsWith('muted')}});
      await confirmation;
      await recovering;
      const recovery = frames.filter(frame => frame.type === 'radio-launch-recovery');
      assert(recovery.every(frame => frame.launchId === 'radio-start' && frame.extensionVersion === '0.1.24'));
      if (scenario.endsWith('muted')) {
        assert.deepEqual(recovery.map(frame => frame.action), ['navigate', 'activate']);
        assert.deepEqual(updated, [{id: 3, url: target}, {id: 3, active: true}]);
      } else {
        assert.deepEqual(recovery.map(frame => frame.action), ['confirmed-native']);
        assert.deepEqual(updated, []);
      }
      return;
    }
    if (scenario.startsWith('radio_native_')) {
      if (scenario!=='radio_native_during_dispatch') await reportNativeStart();
      assert.equal(browsing.url, 'https://music.youtube.com/');
      const confirmed = ['radio_native_playing', 'radio_native_during_dispatch'].includes(scenario);
      assert.equal(rescueTimers.size, confirmed?0:1);
      assert.equal(frames.some(frame=>frame.kind==='native-playing'), scenario!=='radio_native_muted');
    }
    return;
  }
  if (scenario.startsWith('tv_delayed_')) {
    tabs = [app, old];
    let release, queries = 0;
    const list = musicTabs.list;
    musicTabs.list = () => ++queries === 1 ? new Promise(resolve => {release = resolve;}) : list();
    const msg = {type: scenario.endsWith('play') ? 'play' :
      scenario.endsWith('heartbeat') ? 'now-heartbeat' : 'pevent', kind:'state',state:'playing',
      videoId:'song',title:'Music song',paused:false,brandKnown:true,brandId:'main'};
    playback.receive(msg,{tab:old,url:old.url});
    await new Promise(setImmediate);
    assert.equal(typeof release,'function');
    assert.equal((await playback.pauseForTv()).ok,true);
    // The native pause can itself be queued behind the held old observation.
    playback.receive({type:'pevent',kind:'state',state:'paused',videoId:'song'},{tab:old,url:old.url});
    release([old]);
    await playback.drained;
    assert.equal(frames.some(frame => frame.type==='play' || frame.type==='now-heartbeat' ||
      frame.kind==='state' && frame.state==='playing'),false,'pre-pause samples cannot become fresh playback');
    assert.equal(frames.at(-1).state,'paused');
    await report(2,{...msg,type:'play',paused:false});
    assert.equal(frames.at(-1).type,'play','a genuine later native Play still takes ownership');
    assert.equal(frames.at(-1).paused,false);
    return;
  }
  if (scenario.startsWith('next_account')) {
    const before = frames.length;
    await sockets[0].onmessage({data:JSON.stringify({type:'next',videoId:'song',brandId:'main',
      playlist:'PL',queueIndex:3})});
    assert.equal(frames.length,before,'Skip sends no acknowledgement to the app');
    const skips = messages.filter(message=>message.type==='next');
    assert.equal(skips.length,scenario==='next_account_legacy'?0:1);
    if (skips.length) {
      assert.equal(typeof skips[0].intentId,'string');
      const {intentId, ...skip} = skips[0];
      assert.deepEqual(skip,{id:3,type:'next',videoId:'song',brandId:'main',playlist:'PL',queueIndex:3});
    }
    assert.equal(created.length,0); assert.equal(updated.length,0);
    return;
  }
  if (scenario.startsWith('confirmed_')) {
    const before=frames.length;
    await sockets[0].onmessage({data:JSON.stringify({type:'playpause',action:'pause',videoId:'song'})});
    assert.equal(frames.length,before,'private extension confirmation never becomes an app handshake');
    const controls = messages.filter(message=>message.type==='player-control');
    assert.equal(controls.length,scenario==='confirmed_legacy'?0:scenario==='confirmed_missing_receiver'?2:1);
    for (const control of controls) assert.deepEqual(control,
      {id:3,type:'player-control',action:'pause',confirm:true,videoId:'song'});
    assert.equal(created.length,0); assert.equal(updated.length,0);
    return;
  }
  if (scenario.startsWith('tv_pause')) {
    const result = await playback.pauseForTv();
    assert.equal(result.ok, ['tv_pause','tv_pause_no_music'].includes(scenario));
    const pauses = messages.filter(message => message.type === 'pause-for-tv');
    if (scenario==='tv_pause') assert.deepEqual(pauses.map(message => message.id), [2,3]);
    if (scenario==='tv_pause_no_music' || scenario==='tv_pause_legacy') assert.equal(pauses.length,0);
    assert.equal(created.length,0); assert.equal(updated.length,0);
    return;
  }
  if (scenario.startsWith('paused_')) {
    browsing.active=false; old.active=true;
    await report(2,{type:'now-heartbeat',videoId:'paused-song',title:'Paused song',paused:true});
    old.active=false; browsing.active=true;
    const command={type:'playpause',action:'play',resumeOnly:true,videoId:'paused-song'};
    if (scenario==='paused_closed') {
      tabs=tabs.filter(t=>t.id!==2);
      for (const listener of chrome.tabs.onRemoved.listeners) listener(2);
      await playback.drained;
      assert.equal(frames.at(-1).type,'player-closed');
    }
    await sockets[0].onmessage({data:JSON.stringify(command)});
    await new Promise(resolve=>setImmediate(resolve));
    const controls=messages.filter(m=>['playpause','player-control'].includes(m.type));
    if (scenario==='paused_resume') {
      assert.deepEqual(controls,[{id:2,type:'player-control',action:'play',confirm:true,resumeOnly:true,videoId:'paused-song'}]);
    } else assert.equal(controls.length,0,'closed or legacy players cannot resume another song');
    assert.equal(created.length,0); assert.equal(updated.length,0);
    return;
  }
  if (scenario==='native_video') {
    const queueItem = {videoId:'planned',playlist:'PL',index:6};
    await report(2,{type:'play',title:'Video title',videoId:'native-known',
      metadataVerified:false,videoVerified:true,brandKnown:true,brandId:'brand-A',paused:false,queueItem});
    assert.deepEqual(frames.at(-1).queueItem,queueItem);
    assert.equal(frames.at(-1).type,'play');
    assert.equal(frames.at(-1).metadataVerified,false);
    assert.equal(frames.at(-1).videoVerified,true);
    assert.equal(frames.at(-1).brandKnown,true);
    await report(2,{type:'now-heartbeat',title:'Video title',videoId:'native-known',
      metadataVerified:false,videoVerified:true,brandKnown:true,brandId:'brand-A',paused:false,queueItem});
    assert.deepEqual(frames.at(-1).queueItem,queueItem);
    assert.equal(frames.at(-1).type,'now-heartbeat');
    assert.equal(frames.at(-1).brandKnown,true,'native occurrence checks need the sampled account');
    assert.equal(frames.at(-1).brandId,'brand-A');
    await report(2,{type:'now-heartbeat',title:'Video title',videoId:'native-known',
      videoVerified:true,brandKnown:false,paused:false,queueItem});
    assert.equal(frames.at(-1).brandKnown,false,'an unknown account must invalidate previous identity');
    assert.equal(frames.at(-1).brandId,'');
    await report(2,{type:'now-heartbeat',title:'Video title',videoId:'native-known',
      videoVerified:true,paused:true,outputReady:false,ended:true});
    assert.equal(frames.at(-1).ended,true,'completion survives heartbeat forwarding');
    await report(2,{type:'now-heartbeat',title:'Video title',videoId:'native-known',
      videoVerified:true,paused:true,outputReady:false,playbackFailure:'media_unsupported'});
    assert.equal(frames.at(-1).playbackFailure,'media_unsupported', 'explicit failure survives heartbeat forwarding');
    await report(2,{type:'now-heartbeat',title:'Video title',videoId:'native-known',
      videoVerified:true,paused:true,outputReady:true,ended:false});
    assert.equal(frames.at(-1).ended,false,'an ordinary pause is not completion');
    old.mutedInfo={muted:true};
    await report(2,{type:'play',title:'Next native title',videoId:'native-next',
      metadataVerified:false,videoVerified:true,brandKnown:true,brandId:'brand-A',paused:false});
    assert.equal(frames.at(-1).type,'now-heartbeat');
    old.mutedInfo={muted:false};
    await report(2,{type:'now-heartbeat',title:'Next native title',videoId:'native-next',
      metadataVerified:false,videoVerified:true,brandKnown:true,brandId:'brand-A',paused:false});
    assert.equal(frames.at(-1).type,'play');
    assert.equal(frames.at(-1).videoVerified,true);
    assert.equal(frames.at(-1).metadataVerified,false);
    return;
  }
  if (scenario.startsWith('sole_') || scenario==='selected_muted') {
    const msg={type:'play',title:'Silent song',videoId:'silent',brandKnown:true,brandId:'brand',
      metadataVerified:true,paused:false,muted:scenario==='sole_media_muted'};
    if(scenario==='sole_zero_volume') msg.volume=0;
    await report(2,msg);
    assert.equal(frames.at(-1).type,'now-heartbeat');
    assert.equal(frames.filter(f=>f.type==='play').length,0);
    assert(frames.at(-1).muted || frames.at(-1).tabMuted);
    // A silent heartbeat must not consume the pending play.
    await report(2,{...msg,type:'now-heartbeat'});
    assert.equal(frames.filter(f=>f.type==='play').length,0);
    old.mutedInfo={muted:false};
    const audible={...msg,type:'now-heartbeat',muted:false,volume:1};
    await report(2,audible);
    assert.equal(frames.at(-1).type,'play');
    assert.equal(frames.at(-1).muted,false);
    assert.equal(frames.at(-1).tabMuted,false);
    await report(2,audible);
    assert.equal(frames.filter(f=>f.type==='play').length,1);
    return;
  }
  if (tabs.some(tab => tab.id === 2)) {
    await report(2, {type: 'play', title: 'Song', paused: false, position:12, duration:200,
      timeZone: 'Pacific/Kiritimati'});
    if (scenario === 'leaving') {
      assert.equal(frames.length, 0, 'ignore playback from a tab navigating away from YouTube Music');
    } else {
      assert.equal(frames.at(-1).timeZone, 'Pacific/Kiritimati', 'preserve the content sensor timezone');
      assert.equal(frames.at(-1).position,12);
      assert.equal(frames.at(-1).duration,200);
    }
  }
  if (scenario === 'heartbeat') {
    await report(2, {type: 'now-heartbeat', title: 'Autoplay', paused: false, position:35, duration:200});
    assert.equal(frames.at(-1).position,35, 'the wire heartbeat retains its progress anchor');
    assert.equal(frames.at(-1).duration,200);
    const count = frames.length;
    await report(3, {type: 'now-heartbeat', title: 'Old playlist', paused: true});
    await report(3, {type: 'pevent', kind: 'bye'});
    assert.equal(frames.length, count, 'a paused/browsed tab cannot replace or clear Now Playing');
    await report(2, {type: 'now-heartbeat', title: 'Autoplay', paused: true});
  }
  if(scenario==='rating_handoff') {
    old.mutedInfo={muted:true};browsing.audible=true;
    await sockets[0].onmessage({data:JSON.stringify({id:77,type:'rate',action:'like',videoId:'A'})});
    assert.equal(messages.at(-1).id,3);
    assert.equal(messages.at(-1).videoId,'A','handoff must not retarget the displayed song');
    assert.equal(frames.at(-1).id,77);
    assert.equal(JSON.parse(frames.at(-1).body).ok,false);
    return;
  }
  if (['tab_muted', 'media_muted'].includes(scenario)) {
    const count = frames.length;
    for (const type of ['play', 'now-heartbeat']) {
      await report(3, {type, title: 'Muted song', videoId: 'muted-video', brandKnown: true,
        brandId: 'brand-A', paused: false, muted: scenario === 'media_muted', timeZone: 'America/Costa_Rica'});
    }
    await report(3, {type: 'pevent', kind: 'state', state: 'playing'});
    assert.equal(frames.length, count, 'muted playback must not replace the audible card');
    await playback.playPause({action:'pause'});
    await playback.rate('like', 'v');
    await playback.next('v');
    assert.deepEqual(messages.filter(m=>m.type!=='sensor-ping').map(m => [m.id, m.type]),
      [[2, 'player-control'], [2, 'rate'], [2, 'next']]);
    assert.equal(messages.at(-1).videoId,'v');
    // A real ownership change follows current mute state, then preserves that owner while paused.
    old.mutedInfo = {muted: true};
    browsing.mutedInfo = {muted: false};
    const beforeVerified = frames.filter(frame => frame.type === 'play').length;
    await report(3, {type: 'now-heartbeat', title: 'Unverified player title', artist: 'Video artist',
      videoId: 'muted-video', metadataVerified: false,
      brandKnown: true, brandId: 'brand-A', paused: false, muted: false});
    assert.equal(frames.at(-1).type, 'now-heartbeat', 'unverified credits must not promote a pending play');
    assert.equal(frames.filter(frame => frame.type === 'play').length, beforeVerified);
    await report(3, {type: 'now-heartbeat', title: 'Audible now', videoId: 'muted-video',
      brandKnown: true, brandId: 'brand-A', paused: false, muted: false});
    assert.equal(frames.at(-1).title, 'Audible now');
    assert.equal(frames.at(-1).type, 'play', 'record the previously rejected play once it owns playback');
    assert.equal(frames.at(-1).brandId, 'brand-A');
    assert.equal(frames.at(-1).timeZone, 'America/Costa_Rica');
    const playCount = frames.filter(frame => frame.type === 'play').length;
    await report(3, {type: 'now-heartbeat', title: 'Audible now', videoId: 'muted-video',
      brandKnown: true, brandId: 'brand-A', paused: false, muted: false});
    assert.equal(frames.at(-1).type, 'now-heartbeat');
    assert.equal(frames.filter(frame => frame.type === 'play').length, playCount);
    await playback.playPause({action:'pause'});
    assert.equal(messages.at(-1).id, 3);
    browsing.audible = false;
    await report(3, {type: 'now-heartbeat', title: 'Paused owner', paused: true});
    const pausedCount = frames.length;
    await report(2, {type: 'now-heartbeat', title: 'Muted old owner', paused: true});
    assert.equal(frames.length, pausedCount);
    assert.equal((await playback.pickTab()).id, 3);
    return;
  }
  if (['audible', 'heartbeat'].includes(scenario)) {
    await playback.playPause({action:'pause'});
    await playback.rate('like', 'v');
    const before = frames.length;
    await sockets[0].onmessage({data:JSON.stringify({type:'next',videoId:'v'})});
    assert.deepEqual(messages.filter(m=>m.type!=='sensor-ping').map(m => [m.id, m.type]),
      [[2, 'player-control'], [2, 'rate'], [2, 'next']]);
    assert.equal(frames.length,before,'Skip dispatch has no reply handshake');
  }
  if (scenario === 'pending') {
    const ready = musicTabs.ensure();
    await new Promise(resolve => setImmediate(resolve));
    const tab = tabs.find(t => t.id === 2);
    Object.assign(tab, {url: tab.pendingUrl, status: 'complete'});
    delete tab.pendingUrl;
    for (const listener of [...chrome.tabs.onUpdated.listeners]) listener(2, {status: 'complete'}, tab);
    assert.equal((await ready).id, 2);
  }
  if (scenario === 'concurrent') {
    await Promise.all([playback.navigate(next), playback.navigate(next + '_second')]);
    assert.equal(created.length, 1, 'overlapping launches create a single music tab');
    const selected = tabs.find(t => t.id === 10);
    assert.equal(selected.pendingUrl || selected.url, next + '_second');
    return;
  }
  await playback.navigate(next);
  if (['no_music', 'leaving'].includes(scenario)) {
    assert.equal(created.length, 1);
    assert.equal(created[0].url, next);
    return;
  }
  assert.equal(created.length, 0, 'replace autoplay in its existing tab');
  assert.equal(tabs.find(t => t.id === 2).url, next);
  assert(updated.every(change => !change.active), 'keep the owner on TuneConsole');
  if (scenario !== 'pending') {
    assert(messages.some(m => m.id === 3 && m.type === 'pause'), 'silence the other music tab');
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([node, "-e", script, scenario, json.dumps(navigation)], cwd=Path(__file__).resolve().parents[1],
                            text=True, capture_output=True, check=False, timeout=10)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout) if result.stdout else None


@pytest.mark.parametrize("scenario", [
    "ready", "missing_sensor", "missing_receiver", "old_receiver", "newer_rating", "song_changed",
    "account_changed", "tab_closed", "tab_selection_changed", "uncertain_delivery", "expired", "legacy_toggle",
    "persistent_binding", "deadline_inflight", "old_exit_event",
])
def test_native_rating_recovers_only_explicitly_undispatched_desired_states(scenario):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the extension service worker")
    script = r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const scenario=process.argv[1],timers=new Map(),messages=[],injected=[],frames=[];
let serial=0,clock=1000,selected=2,release;
const context=vm.createContext({URL,Date:class extends Date{static now(){return clock;}},
  setTimeout(fn){const id=++serial;timers.set(id,fn);return id;},clearTimeout(id){timers.delete(id);},
  isMissingReceiver:error=>error.message==='missing receiver',
  chrome:{tabs:{async sendMessage(id,message){
    if(message.type==='cancel-rating')return;
    messages.push({tabId:id,...message});
    if(messages.length===1){
      if(scenario==='missing_receiver')throw Error('missing receiver');
      return {ok:false,retryable:true,error:'No rating binding',diagnostics:{control:''}};
    }
    if(scenario==='uncertain_delivery')throw new Error('Reply channel closed');
    if(scenario==='deadline_inflight')return new Promise(resolve=>release=resolve);
    if(scenario==='song_changed')return {ok:false,error:'The playing song changed'};
    if(scenario==='persistent_binding')return {ok:false,retryable:true,error:'No rating binding',diagnostics:{control:''}};
    return {ok:true};
  }}},
});
vm.runInContext(fs.readFileSync('extension/worker/ratings.js','utf8'),context);
const playback=vm.runInContext('createNativeRatings',context)({
  pickTab:async()=>({id:selected}),
  sensors:{inject:async id=>injected.push(id),ping:async(id,requireMain,options)=>{
    assert.equal(requireMain,true);
    assert.equal(options.nativeRating,true,'native commands require more than connection health');
    if(scenario==='old_receiver')return {ok:false,outdatedReceiver:true,error:'Outdated receiver'};
    return {ok:!(['missing_sensor','missing_receiver'].includes(scenario)&&!injected.length&&
      (scenario==='missing_sensor'||messages.length>0))};
  }},send:frame=>frames.push(frame),
});
(async()=>{
  const result=await playback.rate('like','A',scenario==='legacy_toggle'?undefined:'LIKE',false,'brand');
  if(['legacy_toggle','old_receiver'].includes(scenario)){
    assert.equal(result.ok,false);
    assert.equal(timers.size,0,'a toggle or obsolete receiver has no safe retry state');
    if(scenario==='old_receiver')assert.equal(messages.length,0,'never dispatch to an obsolete receiver');
    return;
  }
  assert.equal(result.ok,true);
  assert.equal(result.pending,true,'deferred native updates do not block the saved rating or skip');
  assert.equal(timers.size,1);
  const [timer,attempt]=[...timers.entries()][0];
  timers.delete(timer);
  if(scenario==='newer_rating'){
    await playback.rate('like','A','INDIFFERENT',false,'brand');
    await attempt();
    assert.equal(messages.length,2,'cancel an older retry even if its timer was already dispatched');
    assert.equal(messages.at(-1).likeStatus,'INDIFFERENT');
  }else if(['account_changed','tab_closed'].includes(scenario)){
    if(scenario==='account_changed')playback.observe({type:'now-heartbeat',videoId:'A',brandKnown:true,brandId:'other'},2);
    else playback.removed(2);
    await attempt();
    assert.equal(messages.length,1,'cancel without another delivery');
    assert.equal(frames.length,0,'private cancellation cannot become an app receipt');
  }else if(scenario==='deadline_inflight'){
    const waiting=attempt();
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(typeof release,'function');
    clock+=31000;
    const [id,expire]=[...timers.entries()][0];timers.delete(id);expire();
    release({ok:true});await waiting;
    assert.equal(timers.size,0,'ignore a late success after the deadline');
  }else if(scenario==='persistent_binding'){
    await attempt();
    while(timers.size){
      const [id,fn]=[...timers.entries()][0];timers.delete(id);clock+=2000;await fn();
    }
    assert(messages.length>2,'missing bindings still retry privately until expiry');
    assert.equal(frames.length,0,'neither pending nor terminal execution is reported to the app');
  }else{
    if(scenario==='expired')clock+=31000;
    if(scenario==='tab_selection_changed')selected=3;
    if(scenario==='old_exit_event')playback.observe({type:'pevent',kind:'track_exit',videoId:'preceding'},2);
    await attempt();
    assert.equal(messages.length,scenario==='expired'?1:2);
    assert(messages.every(message=>message.videoId==='A'&&message.brandId==='brand'&&message.likeStatus==='LIKE'));
    assert(messages.every(message=>message.tabId===2),'recovery stays in its original tab');
  }
  assert.equal(timers.size,0,'settled, changed, expired, or uncertain commands cannot keep retrying');
  assert.deepEqual(injected,['missing_sensor','missing_receiver'].includes(scenario)?[2]:[]);
  assert.equal(frames.length,0,'rating execution has no app acknowledgement');
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
    result = subprocess.run([node, "-e", script, scenario], cwd=Path(__file__).resolve().parents[1],
                            text=True, capture_output=True, check=False, timeout=10)
    assert result.returncode == 0, result.stderr
