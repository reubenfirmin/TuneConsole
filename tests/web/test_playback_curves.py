"""Playback measurements follow a recording across sources and repeat listens."""
from tests.test_local_source_storage import snapshot
from tests.web.test_bridge_route import _ws_barrier
from tests.web_support import make_client
from yt_playlist.core import fao, playback_curves
from yt_playlist.core.bridge import Bridge
from yt_playlist.repos import catalog_keys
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
                          'bucketCount': 261, 'levels': [[0, 0, 0], [260, .25, .5], [260, 0, 0]]})
            assert ui.receive_json() == {'type': 'playback-levels', 'state': [
                {'recording_id': recording, 'play_id': 'local', 'bucket_count': 261,
                 'levels': [[0, 0, 0], [260, 216, 229]]}]}
            with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as socket:
                for levels in ([[22, 1, 1], [261, 1, 1]], [[50, .01, 1]]):
                    socket.send_json({'type': 'playback-levels', 'videoId': 'abcdefghijk',
                                      'playId': 'youtube', 'bucketCount': 261, 'levels': levels})
                _ws_barrier(socket, bridge)
                update = ui.receive_json()
                while update['type'] == 'playback':
                    update = ui.receive_json()
                assert update == {'type': 'playback-levels', 'state': [
                    {'recording_id': recording, 'play_id': 'youtube', 'bucket_count': 261,
                     'levels': [[50, 169, 254]]}]}
        response = client.post('/playback/curves', json=[recording, recording, other])
        assert list(response.json()['curves']) == [str(recording)]
        curve = response.json()['curves'][str(recording)]
        assert client.post('/playback/curves', json=[
            recording, 'video:abcdefghijk', 'video:unknown',
        ]).json() == {'curves': {str(recording): curve}, 'videos': {'abcdefghijk': recording}}
        assert len(curve) == 522
        assert curve[:2] == [0, 0]
        assert curve[2:100] == [255] * 98
        assert curve[100:102] == [169, 254]
        assert curve[102:520] == [255] * 418
        assert curve[520:] == [216, 229]
        root = _curve_root(store)
        saved, = [p for p in root.rglob('*') if p.is_file() and p.name != '.fao.lock']
        assert saved == playback_curves.curve_path(root, recording)
        assert fao.read(saved).bytes == bytes(curve)


def test_redirected_curves_fill_only_missing_intervals(store):
    videos = ['old-track', 'other-source', 'current', 'unrelated']
    for video in videos:
        store.tracks.upsert_track(video, video, 'Artist')
    old, other, current, unrelated = map(store.tracks.recording_for_source, videos)
    root = _curve_root(store)
    playback_curves.add_levels(root, old, [(0, 1, 1), (1, .25, .5)], bucket_count=4)
    playback_curves.add_levels(root, other, [(1, 0, 0)], bucket_count=2)
    original = playback_curves.read_curve(root, old)
    with store.conn:
        catalog_keys.redirect(store.conn, old, current, 'test', '{}')
    with make_client(store, dict, bridge=Bridge(), background_work=False) as client:
        result = client.post('/playback/curves', json=['video:old-track', current, unrelated]).json()
        assert result == {'videos': {'old-track': current}, 'curves': {str(current): list(original)}}
        assert not playback_curves.curve_path(root, current).exists()
        with store.conn:
            catalog_keys.redirect(store.conn, other, current, 'test', '{}')
        playback_curves.add_levels(root, current, [(0, 0, 0), (3, 1, 1)], bucket_count=4)
        result = client.post('/playback/curves', json=[current, unrelated]).json()
        assert result['curves'] == {str(current): [0, 0, 229, 229, 0, 0, 254, 254]}
        assert playback_curves.read_curve(root, old) == original
        assert playback_curves.read_curve(root, current)[2:6] == bytes([255] * 4)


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
            msg = {'type': 'playback-levels', 'localId': 'local-file-0', 'playId': 'test', 'bucketCount': 100}
            for size in (True, 0, -1, 24 * 60 * 60 * 2 + 1, None, 1.5):
                ui.send_json({**msg, 'bucketCount': size, 'levels': [[0, 1, 1]]})
            for bad in ([], [[True, .5, 1]], [[-1, .5, 1]], [[0, -1, 1]], [[0, .5, 2]],
                        [[0, .5, 1, 2]], [[0, .5, 1]] * 65, [[0, 1, 0]]):
                ui.send_json({**msg, 'levels': bad})
            ui.send_json({**msg, 'localId': 'unknown', 'levels': [[0, 1, 1]]})
            ui.send_json({**msg, 'levels': [[6, 1, 1]]})
            assert ui.receive_json()['state'][0]['levels'] == [[6, 254, 254]]
        assert fao.read(saved).bytes == bytes([255] * 12 + [254, 254] + [255] * 186)


def test_resized_curve_preserves_prior_passages_separately_from_live_samples(tmp_path):
    playback_curves.add_levels(tmp_path, 1, [(10, .01, 1), (80, 0, 0)], bucket_count=100)
    # Replay an existing two-second curve with independent half-second samples.
    heard, base = playback_curves.add_levels(tmp_path, 1, [(41, 1, 1)], bucket_count=400)
    assert heard == [(41, 254, 254)]
    assert base[80:88] == [169, 254] * 4
    assert base[88:640] == [255] * 552
    assert base[640:648] == [0, 0] * 4
    assert list(playback_curves.read_curve(tmp_path, 1)) == base[:82] + [254, 254] + base[84:]
    _, shorter = playback_curves.add_levels(tmp_path, 1, [(0, 0, 0)], bucket_count=50)
    assert shorter[10:12] == [254, 254]
    assert shorter[80:82] == [0, 0]
