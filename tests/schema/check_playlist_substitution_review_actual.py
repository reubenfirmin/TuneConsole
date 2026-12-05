"""Challenge #2103 with the named pending playlist and its captured provider read."""
from contextlib import closing
from copy import deepcopy
import hashlib
import importlib.metadata
import json
import platform

import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.test_saved_album_snapshot import _production_client
from yt_playlist.core.store import Store
from yt_playlist.integrations.youtube_music_errors import LibrarySnapshotError


def _rows(response):
    sections = response['contents']['twoColumnBrowseResultsRenderer']['secondaryContents'][
        'sectionListRenderer']['contents']
    return next(part['musicPlaylistShelfRenderer']['contents'] for part in sections
                if 'musicPlaylistShelfRenderer' in part)


def test_named_pending_append_rejects_wrong_evidence_then_recovers_without_writes():
    evidence = {'python': platform.python_version(),
                'ytmusicapi': importlib.metadata.version('ytmusicapi'), 'negative_reads': []}
    path = managed_database(report=evidence)
    capture = report_file('provider-capture.json')
    if path is None or not capture.is_file():
        pytest.skip('Requires managed actual library and the captured provider response')
    evidence['capture_sha256'] = hashlib.sha256(capture.read_bytes()).hexdigest()
    original = json.loads(capture.read_text())['requests'][8]['response']
    bridges = []

    class ReadOnlyProvider:
        def select(self, response):
            self.sdk, bridge = _production_client([response] * 100)
            bridges.append(bridge)

        def get_playlist(self, playlist_id, limit=None):
            assert playlist_id == 'PLApOZByYUwNo' and limit is None
            return self.sdk.get_playlist(playlist_id, limit=None)

        def __getattr__(self, name):
            raise AssertionError(f'Unexpected provider operation during readback: {name}')

    provider = ReadOnlyProvider()
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        playlist = next(row for row in store.playlists.get_playlists()
                        if row.provider_playlist_id == 'PLApOZByYUwNo')
        playlist_id, account = playlist.id, playlist.account_id
        saved = store.playlists.device_playlist(playlist_id)
        pending = store.playlists.mirror_state(playlist_id)
        assert len(saved['entries']) == 24
        assert saved['entries'][-1]['primary_video_id'] == '6skzbCSIu0E'
        assert json.loads(pending['mirror_attempt'])['appended']['6skzbCSIu0E'] == 1

        # Each failed read describes the same named pending write. None may
        # certify it, rewrite its selected sources, or replay its accepted add.
        for case in ('no_original_evidence', 'missing_occurrence', 'different_order'):
            response = deepcopy(original)
            rows = _rows(response)
            if case == 'no_original_evidence':
                rows[-1]['musicResponsiveListItemRenderer']['menu']['menuRenderer'][
                    'topLevelButtons'] = []
            elif case == 'missing_occurrence':
                rows.pop()
            else:
                assert rows[0] != rows[1]
                rows[0], rows[1] = rows[1], rows[0]
            provider.select(response)
            try:
                outcome = store.playlists.reconcile_mirror(
                    playlist_id, {account: provider}, observe_only=True)
            except (LibrarySnapshotError, ValueError) as exc:
                outcome = type(exc).__name__
            assert outcome != 'confirmed', case
            assert store.playlists.device_playlist(playlist_id) == saved
            assert store.playlists.mirror_state(playlist_id) == pending
            evidence['negative_reads'].append({'case': case, 'outcome': outcome})

        provider.select(original)
        assert store.playlists.reconcile_mirror(
            playlist_id, {account: provider}, observe_only=True) == 'confirmed'
        assert store.playlists.device_playlist(playlist_id) == saved
        assert store.playlists.mirror_state(playlist_id)['mirror_attempt'] is None
        assert store.playlists.playback_plan(playlist_id)['kind'] == 'provider'
        baseline = json.loads(store.playlists.mirror_state(playlist_id)['mirror_baseline'])
        assert [row['video_id'] for row in baseline['items']] == [
            row['primary_video_id'] for row in saved['entries']]
        assert baseline['items'][-1]['handle'] == '9750BB53E158A2E4'
        evidence.update(playlist_id=playlist_id, occurrences=24, confirmed=True,
                        original_source=saved['entries'][-1]['primary_video_id'])

    restarted = Store(path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert restarted.playlists.reconcile_mirror(
            playlist_id, {account: provider}, observe_only=True) == 'confirmed'
        assert restarted.playlists.device_playlist(playlist_id) == saved
        assert restarted.playlists.mirror_state(playlist_id)['mirror_attempt'] is None
    assert all('/browse' in url for bridge in bridges for url, _ in bridge.calls)
    evidence.update(restart='confirmed', provider_writes=0,
                    provider_reads=sum(len(bridge.calls) for bridge in bridges))
    report_file('playlist-substitution-review.json').write_text(json.dumps(evidence, indent=2) + '\n')
