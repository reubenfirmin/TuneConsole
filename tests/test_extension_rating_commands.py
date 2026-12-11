"""Next controls and receiver lifecycle checks against fresh MAIN player identity."""
from pathlib import Path
import resource
import shutil
import subprocess
import time

import pytest


@pytest.mark.parametrize("scenario", [
    "next", "next_after_rating", "next_stale", "next_disabled", "next_wrong_account", "next_unknown_account",
    "next_other_playlist", "next_repeated_slot", "next_lagging_queue_item",
    "next_player_api", "next_saved_repair", "next_saved_repair_disabled_button",
    "next_duplicate", "next_reinject",
    "rating_target_only", "receiver_upgrade", "receiver_legacy",
])
def test_rate_command_matches_current_player(scenario):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the extension command harness")
    script = r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const scenario=process.argv[1],handlers=[],nextHandlers=[],queue=[],clicks=[],snapshots=[],timers=new Map(),events=[];
const checkpoint = phase => fs.writeSync(2, JSON.stringify({scenario, phase,
  uptime: process.uptime(), usage: process.resourceUsage()}) + '\n');
checkpoint('started');
const albumArt=scenario==='rating_target_only';
let runtime, runtimeCount=0, timerSerial=0, playerId='A', barId='A', clock=1000, apiNextCalls=0;
let queueState = scenario==='next_repeated_slot'
  ? {selectedItemIndex: 1, items: [
      {playlistPanelVideoRenderer: {videoId: 'X', navigationEndpoint: {watchEndpoint: {videoId: 'X', playlistId: 'PL1', index: 0}}}},
      {playlistPanelVideoRenderer: {videoId: 'A', navigationEndpoint: {watchEndpoint: {videoId: 'A', playlistId: 'PL1', index: 1}}}},
    ]}
  : null;
const video={paused:false,muted:false,volume:1,addEventListener(){},removeEventListener(){}};
const window={
  dispatchEvent(ev){
    if(ev.type==='tc-next' && (scenario==='next_saved_repair'||scenario==='next_saved_repair_disabled_button')){
      playerId=barId='B';
      return false;
    }
    if(ev.type==='tc-player-next'){
      let cancelled=false;
      const wrapped={type:ev.type,preventDefault(){cancelled=true;}};
      for(const fn of nextHandlers)fn(wrapped);
      return !cancelled;
    }
    return true;
  },
  ytcfg:scenario==='next_unknown_account'?null:{get:key=>key==='LOGGED_IN'?true:'brand'},
  addEventListener(t,fn){
    if(t==='message')handlers.push(fn);
    if(t==='tc-player-next')nextHandlers.push(fn);
  },
  removeEventListener(t,fn){
    if(t==='message')handlers.splice(handlers.indexOf(fn),1);
    if(t==='tc-player-next')nextHandlers.splice(nextHandlers.indexOf(fn),1);
  },
  postMessage(msg){queue.push(msg);if(msg.__tcNow)snapshots.push(msg.__tcNow);}
};
const document={addEventListener(){},removeEventListener(){},querySelector(s){
 if(s==='video')return video;
 if(s==='#movie_player'){
   const api={getVideoData:()=>({video_id:playerId,title:'Song',
     author:scenario==='rating_target_only'?'Video channel':'Artist'}),
     getPlaylistId:()=>scenario==='next_repeated_slot'?'PL1':''};
   if(scenario==='next_player_api'){
     api.nextVideo=()=>{apiNextCalls++;playerId=barId='B';};
   }
   return api;
 }
 if(s==='ytmusic-player-queue' && queueState){
   return {queue:{store:{store:{getState:()=>({queue:queueState})}}}};
 }
 if(s==='ytmusic-player-bar')return {
   data:scenario==='rating_target_only'?undefined:{videoId:barId}, getAttribute:()=>''};
 if(s==='.title.ytmusic-player-bar')return {textContent:'Song'};
 if(s==='.byline.ytmusic-player-bar')return {textContent:'Artist'};
 if(s==='img.image.ytmusic-player-bar')return {src:albumArt?
   'https://lh3.googleusercontent.com/album':`https://i.ytimg.com/vi/${barId}/hqdefault.jpg`};
 if(s==='ytmusic-player-bar .next-button')return {
   disabled:scenario==='next_disabled'||scenario==='next_saved_repair_disabled_button'||scenario==='next_player_api',
   getAttribute:()=>'',querySelector:()=>null,
   click(){clicks.push('next');playerId=barId='B';}};
 if(s==='ytmusic-player-bar ytmusic-like-button-renderer')return {
   data:{target:{videoId:barId}}, getAttribute:()=>'INDIFFERENT',
   querySelector:()=>({getAttribute:()=>'',click(){}})};
 return null;
}};
class CustomEventShim { constructor(type, opts){ this.type=type; this.cancelable=!!opts?.cancelable; } }
const context=vm.createContext({window,document,navigator:{mediaSession:{metadata:null}},URL,
 Date:class extends Date{static now(){return clock;}},Intl,CustomEvent:CustomEventShim,
 location:{href:'https://music.youtube.com/'},console:{log(){},warn(){},debug(){}},
 chrome:{runtime:{onMessage:{addListener(fn){runtime=fn;runtimeCount++;},
  removeListener(fn){assert.equal(runtime,fn);runtime=null;runtimeCount--;}},sendMessage(msg){events.push(msg);}}},
 setInterval(){},clearInterval(){},setTimeout(fn){const id=++timerSerial;timers.set(id,fn);return id;},
 clearTimeout(id){timers.delete(id);}});
const flush=()=>{while(queue.length){const data=queue.shift();for(const fn of handlers)fn({source:window,origin:'https://music.youtube.com',data});}};
if(scenario==='receiver_legacy')window.__tcBridgeLoaded=true;
vm.runInContext(fs.readFileSync('extension/content.js','utf8'),context);
checkpoint('receiver-loaded');
if(scenario==='receiver_legacy'){
  assert.equal(runtimeCount,0,'cannot safely replace an anonymous legacy receiver');process.exit(0);
}
vm.runInContext(fs.readFileSync('extension/nowplaying_main.js','utf8'),context);flush();
checkpoint('sensor-flushed');
if(scenario==='rating_target_only'){
  const snapshot=snapshots.at(-1);
  assert.equal(snapshot.playerBar.ratingVideoId,'A');
  assert.equal(snapshot.playerBar.videoId,'');
  assert.equal(snapshot.metadataVerified,false,'rating identity cannot certify missing recording credits');
  process.exit(0);
}
if(scenario==='receiver_upgrade'){
  const previous=window.__tcBridgeLoaded;
  previous.revision=0;
  vm.runInContext(fs.readFileSync('extension/content.js','utf8'),context);
  assert.equal(previous.stopped,true);
  assert.equal(runtimeCount,1,'replace the old command handler before installing another');
  assert.equal(handlers.length,2,'one MAIN and one isolated listener remain');
  vm.runInContext(fs.readFileSync('extension/content.js','utf8'),context);
  assert.equal(runtimeCount,1,'same-revision injection is idempotent');
  process.exit(0);
}
if(scenario==='next_stale')playerId=barId='B';
let reply;
assert.equal(runtime({type:'next',videoId:'A',
 ...(scenario==='next_duplicate'||scenario==='next_reinject'?{intentId:'retained-next'}:{}),
 ...(scenario==='next_other_playlist'?{playlist:'OTHER'}:{}),
 ...(scenario==='next_repeated_slot'||scenario==='next_lagging_queue_item'?{queueIndex:3}:{}),
 ratingAdvance:scenario==='next_after_rating',
 brandId:scenario==='next_wrong_account'?'other':
   ['next_unknown_account','next','next_after_rating'].includes(scenario)?'brand':undefined},{},r=>reply=r),true);
assert.equal(clicks.length,0);flush();
checkpoint('command-flushed');
if(['next_duplicate','next_reinject'].includes(scenario)) {
  assert.equal(clicks.length,1);
  if(scenario==='next_reinject') {
    window.__tcBridgeLoaded.revision=0;
    vm.runInContext(fs.readFileSync('extension/content.js','utf8'),context);
  }
  let duplicate;
  runtime({type:'next',videoId:'A',intentId:'retained-next'},{},result=>duplicate=result);
  flush();
  assert.equal(clicks.length,1,'a lost response or retry never repeats native Next');
  assert.equal(reply.ok,true);
  assert.equal(duplicate.ok,true);
  process.exit(0);
}
const rejected=['next_stale','next_disabled','next_wrong_account','next_unknown_account',
 'next_other_playlist','next_repeated_slot'].includes(scenario);
assert.equal(reply.ok,!rejected);
if(scenario==='next_player_api'){
  assert.equal(apiNextCalls,1,'player.nextVideo() must run directly even when .next-button is disabled');
  assert.equal(clicks.length,0);
} else if(scenario==='next_saved_repair'||scenario==='next_saved_repair_disabled_button'){
  assert.equal(clicks.length,0);
} else if(['next','next_after_rating','next_lagging_queue_item'].includes(scenario)){
  assert.deepEqual(clicks,['next']);
  assert.equal(timers.size,0,'next must settle immediately without a confirmNext polling loop');
} else {
  assert.equal(clicks.length,0);
}
const requests=events.filter(m=>m.type==='pevent'&&m.kind==='next');
assert.equal(requests.length,['next_stale','next_wrong_account','next_unknown_account','next_other_playlist','next_repeated_slot'].includes(scenario)?0:1);
if(requests.length){
  assert.equal(requests[0].videoId,'A');assert.equal(requests[0].brandKnown,true);
  assert.equal(requests[0].ratingAdvance,scenario==='next_after_rating');
}
"""
    started = time.monotonic()
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    try:
        result = subprocess.run([node, "-e", script, scenario], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired as error:
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpu = after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime
        diagnostics = error.stderr or "Node did not reach its first checkpoint."
        if isinstance(diagnostics, bytes):
            diagnostics = diagnostics.decode("utf-8", errors="replace")
        pytest.fail(f"Node rating scenario {scenario!r} timed out: "
                    f"wall={time.monotonic() - started:.3f}s, child CPU={cpu:.3f}s.\n"
                    f"{diagnostics}", pytrace=False)
    assert result.returncode == 0, result.stderr
