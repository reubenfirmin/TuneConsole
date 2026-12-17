"""Retained commands survive worker suspension without replaying replaced work."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.parametrize('scenario', [
    'controls_restart', 'navigation_restart', 'navigation_lost_reply', 'queue_restart', 'queue_one_way',
    'queue_enforce_retires_on_confirmation_across_restart', 'next_restart',
    'next_document_changed', 'next_pause_restart', 'superseded', 'expired', 'local_handoff', 'context_restart', 'album_context_restart',
])
def test_retained_extension_work(scenario):
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required for extension intent checks')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const scenario = process.argv[1], saved = {}, sent = [], applied = [], timers = new Map();
let serial = 0, clock = 1000, ready = false, present = true, documentToken = 'first-document';
const tab = {id: 7, url: 'https://music.youtube.com/watch?v=first', audible: true};
const copy = value => JSON.parse(JSON.stringify(value));
const chrome = {storage: {local: {
  get: async key => ({[key]: copy(saved[key] ?? null)}),
  set: async value => Object.assign(saved, copy(value)),
}}, tabs: {
  get: async () => tab,
  update: async (_id, value) => {
    if (!ready && scenario!=='navigation_lost_reply') throw Error('Tab unavailable');
    applied.push(value);Object.assign(tab,value);
    if(!ready)throw Error('Reply lost after navigation');
    return tab;
  },
  sendMessage: async (_id, frame) => {
    sent.push(copy(frame));
    if (frame.type === 'pause-for-tv') return {ok:true,paused:true};
    if (frame.type === 'next' && !ready) throw Error('The message port closed before a response was received.');
    return {ok: true};
  },
}, scripting: {executeScript: async frame => {
  if (!ready) throw Error('Document is loading');
  if (frame.args) {
    applied.push(copy(frame.args[0]));
    if (scenario === 'queue_enforce_retires_on_confirmation_across_restart') {
      const attempt = applied.filter(item => item.playlist).length;
      return [{result:{ok:true,playback_synced:attempt >= 4,
        enforce: attempt === 1
          ? {status:'navigated',needed:true}
          : attempt === 2
            ? {status:'confirmed',needed:false}
            : {status:'not requested',needed:false},
        player:{video_id:attempt >= 2 ? 'next' : 'first',playlist_ytm_id:'PL'}}}];
    }
  }
  return [{result:{ok:true,playback_synced:true,refresh:'requested',savedIndex:0,
    expected:{unbounded:'not-forwarded'},events:['not-forwarded'],
    native:{available:true,videoIds:Array(4001).fill('first'),playlistIds:['PL'],selectedIndex:0,
      selectedItem:{videoId:'first',playlist:'PL',index:0,counterparts:['alternate']}},
    player:{video_id:'first',playlist_ytm_id:'PL',brand_known:true,brand_id:'main',
      paused:false,position:12,duration:180,loadedVideoIds:['not-forwarded']}}}];
}}};
const make = () => {
  const context = vm.createContext({chrome, URL, console,
    Date: class extends Date {static now(){return clock;}},
    setTimeout(fn, delay) {const id=++serial;timers.set(id,{fn,delay});return id;},
    clearTimeout(id) {timers.delete(id);},
  });
  for (const name of ['config','intents','ratings','playback','radio'])
    vm.runInContext(fs.readFileSync(`extension/worker/${name}.js`,'utf8'),context);
  const musicTabs={list:async()=>present?[tab]:[],coordinate:fn=>Promise.resolve().then(fn),
    suppressBeforeUnload:async()=>null,navigateLoaded:async()=>false};
  const sensors={ping:async()=>({ok:ready||scenario.startsWith('next'),reply:{receiverRevision:
    ready||scenario.startsWith('next')?37:0,documentToken,mainRevision:34}}),inject:async()=>{}};
  const output=[];
  const playback=vm.runInContext('createPlayback',context)({origin:'https://music.youtube.com',
    appOrigin:'http://127.0.0.1:8765',musicTabs,sensors,send:frame=>{output.push(frame);return true;},warn:()=>{}});
  const radio=vm.runInContext('createRadioSession',context)({pickTab:playback.pickTab,
    send:frame=>{output.push(frame);return true;}});
  return {playback,radio,output};
};
const observe = async (worker, extra={}) => {
  worker.playback.receive({type:'now-heartbeat',videoId:'first',title:'First',artist:'Artist',
    videoVerified:true,outputReady:true,paused:false,brandKnown:true,brandId:'main',...extra},
    {tab,url:tab.url,documentId:'document'});
  await worker.playback.drained;
};
(async()=>{
  let worker=make();
  const guards={videoId:'first',brandId:'main',playlist:'PL',queueIndex:2};
  if(scenario==='controls_restart') {
    await observe(worker);
    await worker.playback.playPause({action:'pause',...guards});
    await worker.playback.playPause({action:'seek',position:45,...guards});
    assert(saved['playback-intent']);assert(saved['seek-intent']);
    assert.equal(sent.length,0);
    worker=make();ready=true;await worker.playback.tick();
    const controls=sent.filter(frame=>frame.type==='player-control');
    assert.equal(controls.length,2);
    for(const frame of controls) {
      for(const [key,value] of Object.entries(guards))assert.equal(frame[key],value);
      assert.equal(frame.confirm,true);assert.equal(frame.id,undefined);
    }
    assert.equal(controls.find(frame=>frame.action==='seek').position,45);
    assert.equal(saved['playback-intent'],null);assert.equal(saved['seek-intent'],null);
  } else if(scenario.startsWith('navigation')) {
    const url='https://music.youtube.com/watch?v=first';
    await worker.playback.navigate(url,null,false,false,'a'.repeat(32),'@playlist:one');
    assert(saved['navigation-intent']);
    worker=make();ready=true;await worker.playback.tick();
    assert.equal(applied.length,1,'an uncertain navigation must not reload its own started document');
    assert.equal(new URL(applied[0].url).searchParams.get('tcPlayback'),'a'.repeat(32));
    assert.equal(saved['navigation-intent'],null);
  } else if(scenario==='queue_restart') {
    present=false;
    await worker.radio.update({playlist:'PL',videoIds:['first','next'],refresh:true,
      advanceFrom:{indices:[2],localAfter:[3],brandId:'main'}});
    assert(saved['radio-intent']);
    worker=make();present=true;ready=true;await worker.radio.tick();
    assert.equal(applied.length,1);assert.deepEqual(applied[0].advanceFrom.localAfter,[3]);
    assert.equal(saved['radio-intent'],null);
    assert.equal(worker.output.length,0,'queue completion stays inside the extension');
  } else if(scenario==='queue_one_way') {
    ready=true;
    await worker.radio.update({playlist:'PL',videoIds:['first','next'],refresh:true});
    assert.equal(applied.length,1,'the one-way command must actually execute');
    assert.deepEqual(applied[0].videoIds,['first','next']);
    assert.equal(saved['radio-intent'],null,'private native completion retires the retained intent');
    assert.equal(worker.output.length,0,'no completion receipt or native snapshot may reach the app');
  } else if(scenario==='queue_enforce_retires_on_confirmation_across_restart') {
    ready=true;
    const enforceNext={videoId:'next',index:1,endedVideoId:'first'};
    await worker.radio.update({playlist:'PL',videoIds:['first','next'],refresh:true,enforceNext});
    assert.equal(applied.length,1);
    assert.deepEqual(applied[0].enforceNext,enforceNext);
    assert(saved['radio-intent'],'enforcing intent stays active until player moves to target');
    // Survives past 2 minutes (previous 120s expiry) on long songs; never reloads the tab via tabs.update.
    clock+=180000;
    await worker.radio.tick();
    assert.equal(tab.url,'https://music.youtube.com/watch?v=first','must never force full-tab reload');
    assert.equal(saved['radio-intent'].state.enforceRetired,true,'confirmed enforceNext is retired in retained state');
    // Even after a service-worker restart while playback_synced is still false, retries strip enforceNext.
    worker=make();
    await worker.radio.tick();
    assert.equal(applied[2].enforceNext,null,'retired enforceNext must not be re-sent on queue retries');
    assert(saved['radio-intent']);
    await worker.radio.tick();
    assert.equal(applied[3].enforceNext,null);
    assert.equal(saved['radio-intent'],null,'intent retires once queue sync confirms');
  } else if(scenario.startsWith('next')) {
    await worker.playback.next('first','main',false,'PL',2);
    const first=sent.find(frame=>frame.type==='next');assert(first.intentId);
    assert(saved['next-intent']);
    if(scenario==='next_pause_restart') {
      await worker.playback.playPause({action:'pause',...guards});
      assert.equal(saved['next-intent'],null);
      assert.equal(sent.at(-1).action,'pause');
    }
    worker=make();ready=true;
    if(scenario==='next_document_changed')documentToken='new-document';
    await worker.playback.tick();
    const attempts=sent.filter(frame=>frame.type==='next');
    assert.equal(attempts.length,scenario==='next_restart'?2:1);
    if(attempts.length===2)assert.equal(attempts[1].intentId,first.intentId);
    assert.equal(saved['next-intent'],null);
  } else if(scenario==='superseded') {
    await worker.playback.playPause({action:'pause',...guards});
    await worker.playback.playPause({action:'play',...guards});
    await observe(worker);ready=true;await worker.playback.tick();
    assert.deepEqual(sent.filter(frame=>frame.type==='player-control').map(frame=>frame.action),['play']);
  } else if(scenario==='expired') {
    await worker.playback.playPause({action:'pause',...guards});
    clock+=120001;ready=true;await worker.playback.tick();
    assert.equal(sent.length,0);assert.equal(saved['playback-intent'],null);
  } else if(scenario==='local_handoff') {
    await observe(worker);await worker.playback.playPause({action:'play',...guards});
    ready=true;assert.equal((await worker.playback.pauseForTv()).paused,true);
    await worker.playback.tick();
    assert.deepEqual(sent.map(frame=>frame.type),['pause-for-tv']);
    assert.equal(saved['playback-intent'],null);
  } else if(scenario==='context_restart'||scenario==='album_context_restart') {
    ready=true;
    const playbackId='a'.repeat(32);
    await worker.playback.navigate('https://music.youtube.com/watch?v=first',null,false,false,
      playbackId,scenario==='context_restart'?'@playlist:one':null,
      scenario==='album_context_restart'?42:null);
    await observe(worker,{type:'play',playbackId});
    worker=make();await observe(worker,{videoId:'other-recording',playlist:'different-native-queue',playbackId});
    if(scenario==='context_restart')assert.equal(worker.output.at(-1).playlistContext,'@playlist:one');
    else assert.equal(worker.output.at(-1).albumContext,42);
    assert.equal(worker.output.at(-1).videoId,'other-recording');
  }
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
    result = subprocess.run([node, '-e', script, scenario], cwd=Path(__file__).resolve().parents[1],
                            text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
