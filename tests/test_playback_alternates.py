"""Verified playback replacements belong to their recording."""
import pytest

from yt_playlist.repos import association_work


@pytest.mark.parametrize('difference', ['none', 'version', 'duration', 'artist', 'unknown_duration'])
def test_only_verified_same_recording_videos_are_preferred(store, difference):
    requested = {'video_id': 'original', 'title': 'Ride (Vince Clarke Remix)',
                 'artist': 'Dubfire & Miss Kittin', 'duration': 326}
    accepted = {**requested, 'video_id': 'playable', 'artist': 'Dubfire'}
    if difference == 'version':
        accepted['title'] = 'Ride (Original Mix)'
    elif difference == 'duration':
        accepted['duration'] = 600
    elif difference == 'artist':
        accepted['artist'] = 'Unrelated artist'
    elif difference == 'unknown_duration':
        accepted['duration'] = None
    for track in (requested, accepted):
        store.tracks.upsert_track(track['video_id'], track['title'], track['artist'], '', track['duration'])
    keys = [store.tracks.identity_key_for_video(t['video_id']) for t in (requested, accepted)]
    evidence = {'playlist': 'PL', 'set_video_id': 'occurrence'}
    store.tracks.remember_playback_source(requested, accepted, evidence=evidence, now=100)
    result = store.tracks.preferred_playback_sources(['original']).get('original')
    assert (result['video_id'] if result else None) == ('playable' if difference == 'none' else None)
    if difference == 'none':
        assert store.tracks.identity_key_for_video('playable') == keys[0]
        audit = next(event['evidence'] for event in association_work.history(store.conn, 'playable')
                     if event['source'] == 'youtube_playback_substitution')
        assert audit == {**evidence, 'requested_video_id': 'original'}
        assert store.tracks.track_detail('original')['playback_source']['video_id'] == 'playable'
        assert store.tracks.preferred_playback_sources(['playable']) == {}
        store.tracks.upsert_track('original', requested['title'], requested['artist'], '', 326, available=False)
        assert store.tracks.preferred_playback_sources(['original'])['original']['video_id'] == 'playable'
        store.tracks.upsert_track('playable', accepted['title'], accepted['artist'], '', 326, available=False)
        assert store.tracks.preferred_playback_sources(['original']) == {}
    else:
        assert [store.tracks.identity_key_for_video(t['video_id']) for t in (requested, accepted)] == keys
