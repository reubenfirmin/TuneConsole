"""Actual Music output owns the card and drives the queue without a browser ACK."""
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.home_fixture_support import returning_listener
from tests.test_playlist_mirroring import MirrorClient, _playlist
from yt_playlist.web.app import create_app
from yt_playlist.web.radio_playback import PlaybackObservation
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN


def test_now_playing_never_renders_the_youtube_queue_title():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required')
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const window = new EventTarget();
let snapshot = {connected:true, now_playing:{video_id:'actual', title:'Electric Guitar',
  artist:'Fluke', thumbnail:'actual-art', paused:false, recording_id:2, likeStatus:'LIKE'}};
window.playbackStatus = {snapshot, progress:()=>({videoId:'actual',position:90,duration:453})};
const context = vm.createContext({window, document:{querySelector:()=>null},
  location:new URL('http://localhost/'), URL, CustomEvent, console});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/player-card.js','utf8'),context);
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/rating-actions.js','utf8'),context);
const card = vm.runInContext('playerStatus()',context);
card.loadQueueRating = () => {};
const stale = {source:'youtube',videoId:'old',recordingId:1,title:'Glory Box',artist:'Portishead'};
card.applyQueue({entry:stale,paused:false,position:0});
assert.equal(card.nowPlaying.video_id,'actual');
assert.equal(card.nowPlaying.title,'Electric Guitar');
assert.equal(card.nowPlaying.artist,'Fluke');
assert.equal(card.nowPlaying.recording_id,2);
assert.equal(card.nowPlaying.thumbnail,'actual-art');
assert.equal(card.timing.position,90);
card.applyQueue({entry:stale,paused:false,position:120});
assert.equal(card.nowPlaying.title,'Electric Guitar','late queue event cannot overwrite actual playback');
snapshot = {connected:true,now_playing:{video_id:'third',title:'Third song',artist:'Third artist',paused:true}};
window.playbackStatus.snapshot = snapshot;
card.apply(snapshot);
assert.equal(card.nowPlaying.title,'Third song');
assert.equal(card.nowPlaying.paused,true);
// Local output still owns its own real player metadata and source controls.
card.applyQueue({entry:{source:'local',recordingId:3,title:'Local song',mediaUrl:'/local-audio/file'},paused:false});
card.apply(snapshot);
assert.equal(card.nowPlaying.title,'Local song');
"""
    subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1], check=True)


def _wait(predicate):
    deadline = time.monotonic() + 5
    while not predicate() and time.monotonic() < deadline:
        time.sleep(.01)
    assert predicate()


def test_on_air_highlight_uses_the_observed_occurrence_when_browser_queue_lags():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required')
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const window = new EventTarget();
const context = vm.createContext({window, URL, CustomEvent, console,
  location:new URL('http://localhost/#radio'), sessionStorage:{getItem:()=>null}});
for (const file of ['radio-artwork.js','radio.js'])
  vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/'+file,'utf8'),context);
const radio = vm.runInContext('radioHome()',context);
radio.state = {active:true,app_owned:true,episode_id:'episode',position:0,tracks:[{key:'old'}]};
const entry = (key, source='youtube') => ({source,recordingKey:key,title:key,
  radio:{episode_id:'episode'},thumbnail:key+'-art'});
radio.playback = {entry:entry('old')};
const rows = ['old','actual','local'].map(key=>({dataset:{recordingKey:key},active:false,
  classList:{toggle(name,on){rows.find(row=>row.dataset.recordingKey===key).active=on;}},
  setAttribute(){},removeAttribute(){}}));
radio.$refs = {playlist:{isConnected:true,querySelectorAll:()=>rows}};
window.playbackStatus = {snapshot:{connected:true,now_playing:{queue_entry:entry('actual')}}};
radio.syncRecordPlayback(window.playbackStatus.snapshot);
assert.deepEqual(rows.map(row=>row.active),[false,true,false]);
assert.equal(radio.recordTrack.title,'actual');
// A late browser-queue event cannot put the highlight or artwork back.
radio.playback = {entry:entry('old')};
radio.markPlayingRow(radio.state);
assert.deepEqual(rows.map(row=>row.active),[false,true,false]);
assert.equal(radio.recordTrack.thumbnail,'actual-art');
window.playbackStatus.snapshot.now_playing.queue_entry = undefined;
radio.markPlayingRow(radio.state);
assert.deepEqual(rows.map(row=>row.active),[false,false,false]);
radio.playback = {entry:entry('local','local')};
radio.markPlayingRow(radio.state);
assert.deepEqual(rows.map(row=>row.active),[false,false,true]);
"""
    subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1], check=True)


def test_dislike_uses_the_actual_recording_and_keeps_mixed_queue_advancement():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const window = new EventTarget(), writes = [], commands = [];
let queued = {source:'youtube',videoId:'actual',recordingId:2,title:'Saved title'};
window.playbackController = {state:()=>({entry:queued}),command:(...args)=>commands.push(args)};
window.playbackStatus = {progress:()=>null,refresh:()=>{}};
const context = vm.createContext({window, URL, URLSearchParams, CustomEvent, AbortSignal, console,
  crypto:require('node:crypto').webcrypto,
  location:new URL('http://localhost/'),document:{querySelector:()=>null},
  fetch:async(url,options)=>{writes.push({url,body:options.body});return{ok:true,json:async()=>({ok:true})};}});
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/rating-actions.js','utf8'),context);
vm.runInContext(fs.readFileSync('src/yt_playlist/web/static/player-card.js','utf8'),context);
const card = vm.runInContext('playerStatus()',context);
const actual = () => ({connected:true,now_playing:{video_id:'actual',recording_id:2,title:'Actual title'}});
(async()=>{
  card.apply(actual());
  await card.rate('dislike');
  assert.equal(writes[0].url,'/track/recording/2/rating');
  assert.equal(writes[0].body.get('advance'),'false');
  assert.deepEqual(commands,[['next','actual']]);
  // A stale entry with a substituted video must never rate its old recording.
  queued = {...queued,recordingId:1};
  card.apply(actual());
  await card.rate('like');
  assert.equal(writes[1].url,'/track/recording/2/rating');
  assert.equal(commands.length,1);
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
    subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1], check=True)


@pytest.mark.parametrize('repeated', [False, True])
def test_native_song_events_update_the_session_without_frontend_ack(store, monkeypatch, repeated):
    returning_listener(store, 'radio')
    account = store.accounts.upsert_account('main', None, True)
    videos = ['a1234567890', 'a1234567890' if repeated else 'b1234567890',
              'c1234567890', 'd1234567890']
    original = _playlist(store, account, *videos)
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio, bridge = app.state.ctx.radio, app.state.ctx.bridge
        monkeypatch.setattr(radio.policy, 'next_track', lambda _: None)
        monkeypatch.setattr(radio.playback, 'observe', lambda request:
                            PlaybackObservation({'playback_synced': True}, time.monotonic()))
        started = client.post('/radio/start', json={'playlist_id': original}).json()
        assert started['ok'], started
        saved = store.playlists.device_playlist(started['local_id'])
        assert store.playlists.reconcile_mirror(started['local_id'], {account: remote}) == 'confirmed'
        assert radio.recording_transition(started['episode_id'], saved['entries'][0]['id'])['ok']
        assert radio.work.wait(10)
        provider = store.playlists.mirror_state(started['local_id'])['provider_playlist_id']
        token = 'a' * 32

        def frame(index, *, kind='now-heartbeat', queue_index=None):
            return {'type': kind, 'videoId': videos[index], 'title': f'Actual song {index}',
                    'artist': 'Actual artist', 'playlist': provider, 'brandKnown': True, 'brandId': '',
                    'videoVerified': True, 'metadataVerified': True, 'outputReady': True,
                    'playbackId': token, 'paused': False, 'position': 20,
                    'queueItem': {'videoId': videos[index], 'playlist': provider,
                                  'index': index if queue_index is None else queue_index}}

        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
            # No /radio/playing request and no app page owns the transition.
            # A unique source works even while Music's selected slot lags.
            first = frame(1, queue_index=1 if repeated else 0)
            if not repeated:
                first.pop('title')
            ws.send_json(first)
            _wait(lambda: radio.session.position == 1)
            if not repeated:
                assert bridge.now_playing['title'] is None
            assert len(radio.session.heard) == 2
            assert radio.session.transition == 1
            # Repeated observations are ordinary events, not duplicate listens.
            for _ in range(3):
                ws.send_json(frame(1))
            # Miss an entire intermediate observation, then keep following output.
            ws.send_json(frame(3, kind='play'))
            _wait(lambda: radio.session.position == 3)
            assert len(radio.session.heard) == 3
            assert radio.session.transition == 2
            assert radio.session.heard[-1]['key'] == saved['entries'][3]['identity_key']
            assert saved['entries'][2]['identity_key'] not in [row['key'] for row in radio.session.heard]
            stale = {**bridge.now_playing, 'video_id': videos[1], 'queue_item': {'index': 1}}
            assert not radio.observe_playback(stale)['ok']
            assert radio.session.position == 3 and len(radio.session.heard) == 3
            # A late browser ACK cannot overwrite the observed current song.
            result = client.post('/radio/playing', json={'episode_id': started['episode_id'],
                'occurrence_id': saved['entries'][1]['id']}).json()
            assert result['ok'] and radio.session.position == 3
            current = client.get('/bridge/status').json()['now_playing']
            assert current['title'] == 'Actual song 3'
            assert current['queue_entry']['occurrenceId'] == saved['entries'][3]['id']
            assert bridge.now_playing['video_id'] == videos[3]
            assert store.playlists.device_playlist(started['local_id'])['entries'] == saved['entries']
        checkpoint = radio.persistence.load()
        assert checkpoint['position'] == 3

