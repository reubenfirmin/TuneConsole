"""Playback measurements follow a recording across sources and repeat listens."""
from tests.test_local_source_storage import snapshot
from tests.web.test_bridge_route import _ws_barrier
from tests.web_support import make_client
from yt_playlist.core import fao, playback_curves
from yt_playlist.core.bridge import Bridge
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN, _curve_root


def test_two_sources_fill_gaps_in_one_recording_file(store, tmp_path):
    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    recording = store.tracks.recording_for_source('local-file-0')
    other = store.tracks.recording_for_source('local-file-1')
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (recording,)).fetchone()[0]
    with store.conn:
        store.tracks.repository.create_entry(recording, key, 'abcdefghijk', None, 'Song 0', 'Artist')
    bridge = Bridge()
    with make_client(store, dict, bridge=bridge, background_work=False) as client:
        assert client.post('/playback/curves', json=[recording, other]).json()['curves'] == {}
        with client.websocket_connect('ws://127.0.0.1/live/ws') as ui:
            assert ui.receive_json()['type'] == 'playback'
            ui.send_json({'type': 'playback-levels', 'localId': 'local-file-0', 'playId': 'local',
                          'levels': [[0, 0, 0], [99, .25, .5], [99, 0, 0]]})
            assert ui.receive_json() == {'type': 'playback-levels', 'state': [
                {'recording_id': recording, 'play_id': 'local', 'levels': [[0, 0, 0], [99, 216, 229]]}]}
            with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as socket:
                for levels in ([[22, 1, 1], [100, 1, 1]], [[50, .01, 1]]):
                    socket.send_json({'type': 'playback-levels', 'videoId': 'abcdefghijk',
                                      'playId': 'youtube', 'levels': levels})
                _ws_barrier(socket, bridge)
                update = ui.receive_json()
                while update['type'] == 'playback':
                    update = ui.receive_json()
                assert update == {'type': 'playback-levels', 'state': [
                    {'recording_id': recording, 'play_id': 'youtube', 'levels': [[50, 169, 254]]}]}
        response = client.post('/playback/curves', json=[recording, recording, other])
        assert list(response.json()['curves']) == [str(recording)]
        curve = response.json()['curves'][str(recording)]
        assert client.post('/playback/curves', json=[
            recording, 'video:abcdefghijk', 'video:unknown',
        ]).json() == {'curves': {str(recording): curve}, 'videos': {'abcdefghijk': recording}}
        assert len(curve) == 200
        assert curve[:2] == [0, 0]
        assert curve[2:100] == [255] * 98
        assert curve[100:102] == [169, 254]
        assert curve[102:198] == [255] * 96
        assert curve[198:] == [216, 229]
        root = _curve_root(store)
        saved, = [p for p in root.rglob('*') if p.is_file() and p.name != '.fao.lock']
        assert saved == playback_curves.curve_path(root, recording)
        assert fao.read(saved).bytes == bytes(curve)


def test_unusable_levels_never_replace_a_curve_and_corruption_is_recoverable(store, tmp_path):
    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    recording = store.tracks.recording_for_source('local-file-0')
    root = _curve_root(store)
    with make_client(store, dict, background_work=False) as client:
        assert client.post('/playback/curves', json=[recording] * 65).status_code == 422
        assert client.post('/playback/curves', json=['video:../bad']).status_code == 422
        saved = playback_curves.curve_path(root, recording)
        fao.write(saved, b'incomplete')
        assert client.post('/playback/curves', json=[recording]).json()['curves'] == {}
        saved.write_bytes(b'damaged')
        with client.websocket_connect('ws://127.0.0.1/live/ws') as ui:
            assert ui.receive_json()['type'] == 'playback'
            msg = {'type': 'playback-levels', 'localId': 'local-file-0', 'playId': 'test'}
            for bad in ([], [[True, .5, 1]], [[-1, .5, 1]], [[0, -1, 1]], [[0, .5, 2]],
                        [[0, .5, 1, 2]], [[0, .5, 1]] * 65):
                ui.send_json({**msg, 'levels': bad})
            ui.send_json({**msg, 'localId': 'unknown', 'levels': [[0, 1, 1]]})
            ui.send_json({**msg, 'levels': [[6, 1, 1]]})
            assert ui.receive_json()['state'][0]['levels'] == [[6, 254, 254]]
        assert fao.read(saved).bytes == bytes([255] * 12 + [254, 254] + [255] * 186)
