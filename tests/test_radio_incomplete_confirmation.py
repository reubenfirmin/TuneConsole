"""Incomplete provider reads cannot settle ordinary generated-playlist writes."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from ytmusicapi.navigation import PLAY_BUTTON

from tests.core.test_playlist_page_accounting import first, item, token
from tests.test_saved_album_snapshot import _production_client
from tests.test_playlist_mirroring import MirrorClient, _video, settle_mirror
from yt_playlist.integrations.youtube_music_errors import LibrarySnapshotError, YouTubeMusicResponseError
from yt_playlist.controllers.youtube.playlist_snapshot import playlist_if_present


METADATA_ONLY = {'responseContext': {}, 'trackingParams': 'PRIVATE_TRACKING'}


def _playlist_page(videos, *, continuation=False):
    rows = []
    for video in videos:
        row = item(video)
        button = row['musicResponsiveListItemRenderer']
        for field in PLAY_BUTTON:
            button = button.setdefault(field, {})
        button['playNavigationEndpoint'] = {'watchEndpoint': {'videoId': video}}
        rows.append(row)
    if continuation:
        rows.append(token('PRIVATE_CONTINUATION'))
    return first(rows, count=len(videos))


@pytest.mark.parametrize('videos', [[], ['a', 'b']])
def test_metadata_only_continuation_cannot_confirm_even_matching_initial_rows(videos):
    client, bridge = _production_client([
        _playlist_page(videos, continuation=True), METADATA_ONLY])
    with pytest.raises(LibrarySnapshotError) as caught:
        playlist_if_present(client, 'PL')
    assert caught.value.page == 2 and 'metadata_only' in str(caught.value)
    assert 'PRIVATE_' not in str(caught.value)
    assert len(bridge.calls) == 2  # No nested retry loop or partial return.


@pytest.mark.parametrize('replacement', [False, True], ids=['append', 'tail'])
def test_incomplete_read_retains_generated_queue_and_write_until_complete_snapshot(
        store, monkeypatch, replacement):
    from yt_playlist.controllers.youtube import playlists as playlist_module

    # On Air saves an ordinary generated playlist first. Its shared mirror
    # owns reconciliation; the separate native Radio write journal is gone.
    account = store.accounts.upsert_account('main', None, True)
    before = ['a', 'c'] if replacement else ['a']
    playlist = store.playlists.create_device_playlist('Radio Session',
        [_video(store, video) for video in before], account_id=account, generated=True)
    remote = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: remote}) == 'confirmed'
    baseline = store.youtube.mirror_state(playlist)['mirror_baseline']
    saved = store.playlists.device_playlist(playlist)
    if replacement:
        store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'remove',
                                             occurrence=saved['entries'][-1]['id'])
        saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append',
                                         added=[_video(store, 'b')])
    saved = deepcopy(store.playlists.device_playlist(playlist))
    read = remote.get_playlist
    incomplete = [True]
    reads = []

    def read_provider(identity, **options):
        detail = read(identity, **options)
        videos = [row['videoId'] for row in detail['tracks']]
        if incomplete[0] and 'b' in videos:
            client, bridge = _production_client([
                _playlist_page(videos, continuation=True), METADATA_ONLY])
            try:
                return client.get_playlist(identity, limit=None)
            finally:
                reads.append(len(bridge.calls))
        return detail

    monkeypatch.setattr(remote, 'get_playlist', read_provider)
    # Retry timing has separate coverage. Each turn retains the actual SDK
    # parser and exposes its page-two failure without retry backoff delays.
    monkeypatch.setattr(playlist_module, 'with_retry', lambda operation: operation())
    assert store.youtube.reconcile_mirror(playlist, {account: remote}) == 'pending_update'
    writes = remote.writes
    attempt = store.youtube.mirror_state(playlist)['mirror_attempt']
    assert attempt is not None
    for _ in range(2):
        with pytest.raises(LibrarySnapshotError, match='metadata_only'):
            store.youtube.reconcile_mirror(playlist, {account: remote})
        current = store.youtube.mirror_state(playlist)
        assert current['mirror_attempt'] == attempt and current['mirror_baseline'] == baseline
        assert store.playlists.device_playlist(playlist) == saved
        assert remote.writes == writes and reads[-1] == 2
    incomplete[0] = False
    assert settle_mirror(store.youtube, playlist, {account: remote}) == 'confirmed'
    assert store.playlists.device_playlist(playlist) == saved
    assert store.youtube.mirror_state(playlist)['mirror_attempt'] is None
    assert [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']] == ['a', 'b']
    assert sum(row['videoId'] == 'b' for row in remote.playlists['PL_MIRROR_1']['tracks']) == 1
    assert remote.creations == 1


def test_unexpected_provider_programming_errors_are_not_hidden_as_pending():
    client = SimpleNamespace(get_playlist=Mock(side_effect=ValueError('unexpected bug')))
    with pytest.raises(YouTubeMusicResponseError):
        playlist_if_present(client, 'PL')
