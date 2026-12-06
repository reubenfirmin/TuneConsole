"""Independent acceptance of the retained-rating reconciliation entry point."""

import pytest

from yt_playlist.library import ratings


@pytest.mark.parametrize('status', ['LIKE', 'DISLIKE'])
def test_pending_rating_reconciliation_publishes_matching_liked_count(store, status):
    owner = store.accounts.upsert_account('Main', None, True)
    other = store.accounts.upsert_account('Other', 'other', False)
    liked = store.playlists.upsert_playlist(owner, 'LM', 'Liked Music', 0, 'h', 1)
    other_liked = store.playlists.upsert_playlist(other, 'LM', 'Other likes', 1, 'h', 1)
    ordinary = store.playlists.upsert_playlist(owner, 'MIX', 'Mix', 1, 'h', 1)
    track = store.tracks.upsert_track('retained-song', 'Retained Song', 'Artist', 'Album', 200)
    before = [] if status == 'LIKE' else [track]
    store.playlists.set_playlist_tracks(liked, before)
    store.playlists.set_playlist_track_count(liked, len(before), 1)
    store.playlists.set_playlist_tracks(other_liked, [track])
    store.playlists.set_playlist_tracks(ordinary, [track])

    # This is the saved exact-item action that the ordinary pending reconciler
    # revisits after incomplete projection. Prove it is eligible before calling it.
    store.tracks.record_item_rating(owner, 'retained-song', status, source='api', now=100)
    assert store.tracks.pending_action_ratings(owner) == [
        {'video_id': 'retained-song', 'status': status, 'observed_at': 100}]
    assert store.playlists.get_playlist_track_ids(liked) == before
    expected = [track] if status == 'LIKE' else []
    key = store.tracks.identity_key_for_video('retained-song')
    assert ratings.reconcile_pending(store, owner, None) == {key}
    assert store.playlists.get_playlist_track_ids(liked) == expected
    assert store.playlists.get_playlist(liked).track_count == len(expected)
    assert store.tracks.pending_action_ratings(owner) == []
    assert ratings.reconcile_pending(store, owner, None) == set()
    assert store.playlists.get_playlist_track_ids(liked) == expected
    assert store.playlists.get_playlist(liked).track_count == len(expected)
    for unrelated in (other_liked, ordinary):
        assert store.playlists.get_playlist_track_ids(unrelated) == [track]
        assert store.playlists.get_playlist(unrelated).track_count == 1
