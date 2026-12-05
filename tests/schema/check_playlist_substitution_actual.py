"""Replay the captured #2103 provider read against the copied Stay Calm playlist.

Supply the original diagnostic as provider-capture.json in the manager's report
directory. Only the exhausted browse response is used; writes are forbidden.
The installed account, database and player are never contacted by this check.
"""
from contextlib import closing
import json
import platform

import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.test_saved_album_snapshot import _production_client
from yt_playlist.core.store import Store


def test_captured_stay_calm_read_confirms_the_saved_append_across_restart():
    evidence = {'python': platform.python_version(),
                'provider': 'captured 2026-12-04 Stay Calm browse; no live requests'}
    path = managed_database(report=evidence)
    capture = report_file('provider-capture.json')
    if path is None or not capture.is_file():
        pytest.skip('Requires managed library and provider-capture.json in the report directory')
    diagnostic = json.loads(capture.read_text())
    response = diagnostic['requests'][8]['response']
    sdk, bridge = _production_client([response] * 12)

    class CapturedProvider:
        def get_playlist(self, playlist_id, limit=None):
            assert playlist_id == 'PLApOZByYUwNo' and limit is None
            return sdk.get_playlist(playlist_id, limit=None)

        def __getattr__(self, name):
            raise AssertionError(f'Readback recovery attempted a provider operation: {name}')

    provider = CapturedProvider()
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        playlist = next(p for p in store.playlists.get_playlists()
                        if p.provider_playlist_id == 'PLApOZByYUwNo')
        local_id, account = playlist.id, playlist.account_id
        before = store.playlists.device_playlist(local_id)
        state = store.playlists.mirror_state(local_id)
        evidence['before_attempt'] = json.loads(state['mirror_attempt'])
        assert evidence['before_attempt']['appended']['6skzbCSIu0E'] == 1
        assert len(before['entries']) == 24
        assert before['entries'][-1]['primary_video_id'] == '6skzbCSIu0E'
        detail = provider.get_playlist(playlist.provider_playlist_id)
        ties = detail['tracks'][-1]
        assert ties['title'] == 'Ties'
        assert ties['videoId'] == ties['playlistEditVideoId'] == 'wXf74ROtwJk'
        assert ties['playlistVideoId'] == '6skzbCSIu0E'
        assert ties['setVideoId'] == '9750BB53E158A2E4'
        assert store.playlists.reconcile_mirror(local_id, {account: provider},
                                                observe_only=True) == 'confirmed'
        assert store.playlists.device_playlist(local_id) == before
        assert store.playlists.mirror_state(local_id)['mirror_attempt'] is None
        assert store.playlists.playback_plan(local_id)['kind'] == 'provider'
        evidence.update(local_playlist_id=local_id, occurrences=24,
            ties={key: ties[key] for key in ('videoId', 'playlistVideoId', 'playlistEditVideoId', 'setVideoId')})

    restarted = Store(path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert restarted.playlists.reconcile_mirror(local_id, {account: provider},
                                                    observe_only=True) == 'confirmed'
        assert restarted.playlists.device_playlist(local_id) == before
        assert restarted.playlists.mirror_state(local_id)['mirror_attempt'] is None
    assert all('/browse?' in url for url, _ in bridge.calls)
    evidence.update(reads=len(bridge.calls), provider_writes=0, restart='confirmed',
                    saved_occurrences='unchanged')
    report_file('playlist-substitution-result.json').write_text(json.dumps(evidence, indent=2) + '\n')
