"""Independent HTTP checks for the two rating paths in #2162."""
import json
from contextlib import ExitStack
from pathlib import Path
import shutil
import subprocess
from threading import Event

from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient
from tests.test_rating_capture import eventually
from tests.web.test_bridge_route import _receive_json
from yt_playlist.web.app import create_app
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN


def _native_clicks(frame, playlist, index):
    """Run the actual isolated receiver and MAIN sensor with controlled player DOM."""
    node = shutil.which('node')
    assert node, 'The independent extension check requires Node.js'
    script = r"""
const fs = require('node:fs'), vm = require('node:vm');
const frame = JSON.parse(process.argv[1]), playlist = process.argv[2], index = Number(process.argv[3]);
const handlers = [], messages = [], clicks = [], timers = new Map();
let runtime, serial = 0, videoId = 'review-song', status = 'INDIFFERENT';
const video = {paused:false, muted:false, volume:1, addEventListener(){}, removeEventListener(){}};
const window = {dispatchEvent(){return true;},
 ytcfg:{get:key => key === 'LOGGED_IN' ? true : 'review-brand'},
 addEventListener(type, fn){if(type === 'message') handlers.push(fn);},
 removeEventListener(type, fn){if(type === 'message') handlers.splice(handlers.indexOf(fn), 1);},
 postMessage(message){messages.push(message);}};
const document = {addEventListener(){}, removeEventListener(){}, querySelector(selector){
 if(selector === 'video') return video;
 if(selector === '#movie_player') return {
  getVideoData:() => ({video_id:videoId, title:'Review song', author:'Review artist'}),
  getPlaylistId:() => playlist};
 if(selector === 'ytmusic-player-queue') return {queue:{store:{store:{getState:() => ({queue:{
  selectedItemIndex:0, items:[{playlistPanelVideoRenderer:{videoId,
   navigationEndpoint:{watchEndpoint:{playlistId:playlist, index}}}}]}})}}}};
 if(selector === 'ytmusic-player-bar') return {data:{videoId}, getAttribute:() => ''};
 if(selector === '.title.ytmusic-player-bar') return {textContent:'Review song'};
 if(selector === '.byline.ytmusic-player-bar') return {textContent:'Review artist'};
 if(selector === 'img.image.ytmusic-player-bar') return {src:`https://i.ytimg.com/vi/${videoId}/hqdefault.jpg`};
 if(selector === 'ytmusic-player-bar .next-button') return {disabled:false,
  getAttribute:() => '', querySelector:() => null,
  click(){clicks.push('next'); videoId = 'later-song';}};
 if(selector === 'ytmusic-player-bar ytmusic-like-button-renderer') return {
  data:{target:{videoId}}, getAttribute:() => status,
  querySelector:button => ({getAttribute:() => '', click(){
   clicks.push(button);
   const desired = button === '#button-shape-like button' ? 'LIKE' : 'DISLIKE';
   status = status === desired ? 'INDIFFERENT' : desired;
  }})};
 return null;
}};
const context = vm.createContext({window, document, navigator:{mediaSession:{metadata:null}}, URL,
 Date, Intl, CustomEvent:class {}, location:{href:'https://music.youtube.com/'},
 console:{log(){}, warn(){}, debug(){}},
 chrome:{runtime:{onMessage:{addListener(fn){runtime = fn;}, removeListener(){}}, sendMessage(){}}},
 setInterval(){}, clearInterval(){},
 setTimeout(fn){const id = ++serial; timers.set(id, fn); return id;},
 clearTimeout(id){timers.delete(id);}});
const flush = () => {while(messages.length){const data = messages.shift();
 for(const handler of handlers) handler({source:window, data});}};
vm.runInContext(fs.readFileSync('extension/content.js', 'utf8'), context);
vm.runInContext(fs.readFileSync('extension/nowplaying_main.js', 'utf8'), context);
flush();
let reply;
runtime(frame, {}, result => {reply = result;});
flush();
fs.writeSync(1, JSON.stringify({clicks, reply, playlist, index}));
"""
    result = subprocess.run([node, '-e', script, json.dumps(frame), playlist, str(index)],
                            cwd=Path(__file__).resolve().parents[2],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize('entry', ['now-playing', 'recording'])
@pytest.mark.parametrize('connection', ['unchanged', 'reconnected'])
def test_rating_and_later_save_finish_without_a_native_reply(
        file_backed_store, entry, connection, record_property):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', 'review-brand', True)
    store.tracks.upsert_track('review-song', 'Review song', 'Review artist', duration_s=180)
    recording = store.tracks.recording_for_source('review-song')
    provider = FakeClient()
    app = create_app(store, lambda: {account: provider}, background_work=False)
    ctx = app.state.ctx

    with TestClient(app, base_url='http://localhost') as http:
        with ExitStack() as sockets:
            socket = sockets.enter_context(http.websocket_connect(
                '/bridge/ws', headers={'origin': EXTENSION_ORIGIN}))
            ctx.bridge.now_playing = {
                'video_id': 'review-song', 'playlist_ytm_id': 'PL_REVIEW',
                'brand_id': 'review-brand', 'brand_known': True,
                'queue_item': {'index': 3},
            }
            if entry == 'now-playing':
                response = http.post('/now-playing/rate', json={
                    'action': 'dislike', 'videoId': 'review-song', 'likeStatus': 'DISLIKE',
                })
            else:
                response = http.post(f'/track/recording/{recording}/rating',
                                     data={'status': 'DISLIKE'})
            assert response.status_code == 200, response.text
            assert response.json() == {
                'ok': True, 'recording_id': recording, 'status': 'DISLIKE',
            }
            assert store.tracks.recording_rating_status(recording) == 'DISLIKE'

            native = _receive_json(socket)
            assert native['type'] == 'rate' and native['videoId'] == 'review-song'
            assert native['brandId'] == 'review-brand' and native['likeStatus'] == 'DISLIKE'
            assert native['skip'] is True
            assert 'id' not in native
            # Chrome never answers. Both delivery and another ordinary
            # frontend write must finish independently of its execution.
            saved = http.post('/settings/discogs-token', data={'key': 'review-placeholder'})
            assert saved.status_code == 204, saved.text
            assert store.settings.get_setting('discogs_token') == 'review-placeholder'
            eventually(lambda: not list(store.choice_capture.file.rows(kind='recording_rating')))
            if connection == 'reconnected':
                sockets.close()
                socket = sockets.enter_context(http.websocket_connect(
                    '/bridge/ws', headers={'origin': EXTENSION_ORIGIN}))
                socket.send_json({'type': 'now-heartbeat', 'videoId': 'review-song',
                                  'title': 'Review song', 'artist': 'Review artist',
                                  'brandId': 'review-brand', 'brandKnown': True,
                                  'playlist': 'PL_REVIEW', 'queueItem': {
                                      'videoId': 'review-song', 'playlist': 'PL_REVIEW', 'index': 3}})
                eventually(lambda: (ctx.bridge.now_playing or {}).get('video_id') == 'review-song')
                # A reply from a retired acknowledgement protocol cannot
                # create another advance after the local choice completed.
                socket.send_json({'id': 991001, 'status': 200, 'body': '{"ok":true}'})
                assert store.tracks.recording_rating_status(recording) == 'DISLIKE'
            # An explicit subsequent Next must be the next control received:
            # there must be no app-generated fallback Next after the rating.
            assert http.post('/now-playing/next', json={'videoId': 'review-song'}).json() == {'ok': True}
            advance = _receive_json(socket)
            assert advance == {
                'type': 'next', 'videoId': 'review-song', 'brandId': 'review-brand',
                'playlist': 'PL_REVIEW', 'queueIndex': 3,
            }
            saved = http.post('/settings/discogs-token', data={'key': 'review-after-next'})
            assert saved.status_code == 204
            assert store.settings.get_setting('discogs_token') == 'review-after-next'
            assert provider.rated == [('review-song', 'DISLIKE')]
            record_property('observed', json.dumps({
                'entry': entry, 'local_rating_without_native_reply': True,
                'connection': connection,
                'later_save_without_native_reply': True, 'next_has_no_reply_id': 'id' not in advance,
                'rating_delivery_finished_without_native_reply': True,
                'later_save_after_next': True,
            }))


@pytest.mark.parametrize('entry', ['now-playing', 'recording'])
def test_delayed_dislike_cannot_advance_another_occurrence_of_the_same_song(
        file_backed_store, entry, record_property):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', 'review-brand', True)
    store.tracks.upsert_track('review-song', 'Review song', 'Review artist', duration_s=180)
    recording = store.tracks.recording_for_source('review-song')
    provider = FakeClient()
    entered, release = Event(), Event()
    original_rate = provider.rate_song

    def held_rate(video, status):
        entered.set()
        assert release.wait(15)
        return original_rate(video, status)

    provider.rate_song = held_rate
    app = create_app(store, lambda: {account: provider}, background_work=False)
    ctx = app.state.ctx
    with TestClient(app, base_url='http://localhost') as http:
        with http.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as socket:
            ctx.bridge.now_playing = {
                'video_id': 'review-song', 'playlist_ytm_id': 'PL_ORIGINAL',
                'brand_id': 'review-brand', 'brand_known': True,
                'queue_item': {'index': 3},
            }
            try:
                if entry == 'now-playing':
                    response = http.post('/now-playing/rate', json={
                        'action': 'dislike', 'videoId': 'review-song', 'likeStatus': 'DISLIKE',
                    })
                else:
                    response = http.post(f'/track/recording/{recording}/rating',
                                         data={'status': 'DISLIKE'})
                assert response.status_code == 200 and response.json()['ok'], response.text
                assert entered.wait(5)
                # Independent playback moves to a different occurrence of A
                # while the original rating's provider delivery is pending.
                socket.send_json({'type': 'now-heartbeat', 'videoId': 'review-song',
                                  'title': 'Review song', 'artist': 'Review artist',
                                  'brandId': 'review-brand', 'brandKnown': True,
                                  'playlist': 'PL_LATER', 'queueItem': {
                                      'videoId': 'review-song', 'playlist': 'PL_LATER', 'index': 7}})
                eventually(lambda: (ctx.bridge.now_playing or {}).get('playlist_ytm_id') == 'PL_LATER')
                release.set()
                native = _receive_json(socket)
                original_execution = _native_clicks(native, 'PL_ORIGINAL', 3)
                later_execution = _native_clicks(native, 'PL_LATER', 7)
                record_property('observed', json.dumps({
                    'entry': entry, 'clicked_playlist': 'PL_ORIGINAL', 'clicked_index': 3,
                    'later_playlist': 'PL_LATER', 'later_index': 7, 'native': native,
                    'saved_status': store.tracks.recording_rating_status(recording),
                    'original_execution': original_execution, 'later_execution': later_execution,
                }))
                assert native['type'] == 'rate' and native['videoId'] == 'review-song'
                assert store.tracks.recording_rating_status(recording) == 'DISLIKE'
                if native.get('skip'):
                    assert 'next' in original_execution['clicks'], original_execution
                assert 'next' not in later_execution['clicks'], later_execution
            finally:
                release.set()
