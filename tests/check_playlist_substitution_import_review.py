"""Import confirmation must complete through the public facade with substitutions."""
import json

import pytest

from tests.test_playlist_mirroring import FullySubstitutingMirror
from yt_playlist.library.spotify_library import import_selected


@pytest.mark.parametrize('lost_append_reply', [False, True])
def test_import_selected_preserves_repeated_sources_without_replaying_adds(
        store, monkeypatch, lost_append_reply, record_property):
    from yt_playlist.providers import spotify

    monkeypatch.setattr(spotify, 'track_metadata', lambda uri: None)

    class Provider(FullySubstitutingMirror):
        def search(self, query, filter='songs', **options):
            assert filter in ('songs', 'videos')
            return [{'videoId': '6skzbCSIu0E', 'title': 'Ties',
                     'artists': [{'name': 'Zoo Brazil'}], 'duration_seconds': 300}]

        def get_song(self, video_id):
            assert video_id == '6skzbCSIu0E'
            return {'videoDetails': {'videoId': video_id, 'title': 'Ties',
                    'author': 'Zoo Brazil', 'lengthSeconds': '300'},
                    'playabilityStatus': {'status': 'OK'}}

    provider = Provider()
    provider.fail_after_add = lost_append_reply
    account = store.accounts.upsert_account('Review listener', None, True)
    selected = {'playlists': [{'name': 'Stay Calm review', 'tracks': [
        {'title': 'Ties', 'artist': 'Zoo Brazil', 'album': '',
         'uri': f'spotify:track:review-{index}'} for index in range(2)]}], 'albums': []}
    result = import_selected(store, selected, provider, account, 100)
    assert result['playlists_imported'] == 1 and result['playlists_failed'] == 0
    assert result['tracks_imported'] == 2 and result['tracks_unmatched'] == 0
    playlist, = store.playlists.get_playlists()
    saved = store.playlists.device_playlist(playlist.id)
    assert [row['primary_video_id'] for row in saved['entries']] == ['6skzbCSIu0E'] * 2
    assert len({row['id'] for row in saved['entries']}) == 2
    state = store.playlists.mirror_state(playlist.id)
    assert state['mirror_attempt'] is None
    baseline = json.loads(state['mirror_baseline'])
    assert [row['video_id'] for row in baseline['items']] == ['6skzbCSIu0E'] * 2
    assert len({row['handle'] for row in baseline['items']}) == 2
    assert store.playlists.playback_plan(playlist.id)['kind'] == 'provider'
    again = import_selected(store, selected, provider, account, 101)
    assert again['playlists_failed'] == 0 and again['tracks_imported'] == 0
    assert provider.creations == provider.writes == 1
    assert store.playlists.device_playlist(playlist.id) == saved
    record_property('import_substitution', json.dumps({
        'lost_append_reply': lost_append_reply, 'selected_sources': ['6skzbCSIu0E'] * 2,
        'saved_occurrences': [row['id'] for row in saved['entries']],
        'provider_handles': [row['handle'] for row in baseline['items']],
        'creations': provider.creations, 'writes': provider.writes,
        'first_result': result, 'retry_result': again}))
