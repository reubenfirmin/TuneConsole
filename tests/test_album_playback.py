"""Album buttons reuse global commands and only pause their own playback context."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_album_controls_match_queue_resume_and_video_handoff_without_polling():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required to exercise album playback controls')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const calls = [];
let snapshot = null;
const window = {playbackController:{nativeStatus:() => snapshot,
    command:(action,video) => {calls.push([action,video]); return true;},
    switchSource:async start => start()},
  tcPlay:async url => {calls.push(url); return true;}};
const context = vm.createContext({window,URL,location:new URL('http://localhost/'),
  htmx:{ajax:async (method,url) => calls.push(url)}});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/album-player.js','utf8'),context);
(async () => {
const button = context.albumPlayback('album', 'album-queue');
const apply = (control, status) => {snapshot = status; control.apply();};
button.init(); assert.equal(button.playing,false);
const song = {video_id:'one',paused:false,playlist_ytm_id:'album-queue'};
apply(button, {connected:true,now_playing:song});
assert.equal(button.playing,true); await button.play({dataset:{}}); assert.deepEqual(calls,[['toggle','one']]);
apply(button, {connected:true,resumable_player:{...song,paused:true}});
assert.equal(button.active,true); assert.equal(button.playing,false);
await button.play({dataset:{}}); assert.deepEqual(calls,[['toggle','one'],['toggle','one']]);
// Matching album metadata cannot override the actual queue.
apply(button, {connected:true,now_playing:{...song,playlist_ytm_id:'party',
  source:{kind:'album',url:'/album?browse=album'}}});
assert.equal(button.active,false); await button.play({dataset:{}}); assert.equal(calls.at(-1),'/album/play');
apply(button, {connected:false,now_playing:song}); assert.equal(button.active,false);
const held = context.albumPlayback('album');
apply(held, {connected:true,now_playing:{...song,source:{kind:'album',url:'/album?browse=album'}}});
assert.equal(held.playing,true); await held.play({dataset:{}}); assert.deepEqual(calls.at(-1),['toggle','one']);
apply(held, {connected:true,now_playing:{...song,source:{kind:'playlist',url:'/playlist/1'}}});
assert.equal(held.active,false);
const ownedAlbum = context.albumPlayback('private', '', 'https://music.youtube.com/browse/private');
ownedAlbum.init(); await ownedAlbum.play({dataset:{}}); assert.equal(calls.at(-1),'https://music.youtube.com/browse/private');
})().catch(error => {console.error(error);process.exitCode=1;});
"""
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
