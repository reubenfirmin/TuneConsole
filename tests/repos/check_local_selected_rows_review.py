"""Challenge page-scoped Local details with shared files and unrelated evidence."""
from yt_playlist.library import ratings
from yt_playlist.library.local_music import file_revision


def test_selected_local_files_keep_recording_counts_and_ratings_separate(store, tmp_path, record_property):
    main = store.accounts.upsert_account('Main', None, True)
    other = store.accounts.upsert_account('Other', 'other', False)
    files = {}
    for local_id, title, artist, mbid in (
            ('review-a1', 'Shared Song', 'Artist One', 'b6e98506-5896-47ba-8a99-af2dd8cebb18'),
            ('review-a2', 'Shared Song', 'Artist One', 'b6e98506-5896-47ba-8a99-af2dd8cebb18'),
            ('review-c', 'Different Song', 'Artist Two', '2258a756-8b67-4f06-94e1-e85bb1f9460d')):
        path = tmp_path / (local_id + '.mp3')
        path.write_bytes(b'private review audio fixture')
        files[local_id] = {'root': str(tmp_path), 'file': path.name,
            'revision': file_revision(path.stat()), 'title': title, 'artist': artist,
            'duration': 180, 'tagged': True, 'identification': {
                'verified': True, 'recording_id': mbid, 'title': title, 'artist': artist}}
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True, 'indexed': 3}},
                                     'files': files}, 20)
    first = store.tracks.recording_for_source('review-a1')
    assert first == store.tracks.recording_for_source('review-a2')
    different = store.tracks.recording_for_source('review-c')
    assert first != different
    for video, title, artist, recording in (
            ('review-va', 'Shared Song', 'Artist One', first),
            ('review-vb', 'Shared Song', 'Artist One', first),
            ('review-vc', 'Different Song', 'Artist Two', different)):
        store.tracks.upsert_track(video, title, artist, duration_s=180, available=True)
        store.tracks.associate_youtube_item(video, recording, source='review',
            evidence={'same_recording': True}, now=20, same_recording=True)
    outside = store.tracks.upsert_track('review-outside', 'Unrelated', 'Other Artist', duration_s=180, available=True)
    key = store.tracks.identity_key_for_video('review-va')
    different_key = store.tracks.identity_key_for_video('review-vc')
    outside_key = store.tracks.identity_key_for_video('review-outside')
    store.history.record_history_plays(main, 1000, [key, key], source_timezone='UTC')
    store.history.record_history_plays(main, 87400, [key], source_timezone='UTC')
    for video, at in (('review-va', 1100), ('review-vb', 1800)):
        store.history.record_play_event(main, key, video, at, source_timezone='UTC')
    for i in range(4):
        store.history.record_play_event(main, different_key, 'review-vc', 1000 + i * 86400,
                                        source_timezone='UTC')
    for i in range(20):
        store.history.record_play_event(other, outside_key, 'review-outside', 2000 + i * 86400,
                                        source_timezone='UTC')
    ratings.record_observations(store, main, {'review-va': 'LIKE'}, source='sync', now=30)
    ratings.record_observations(store, other, {'review-vc': 'DISLIKE', 'review-outside': 'DISLIKE'},
                                 source='sync', now=30)

    expected = {'review-a1': (first, 3, 'LIKE'), 'review-a2': (first, 3, 'LIKE'),
                'review-c': (different, 4, 'DISLIKE')}
    observed = []
    for ids in (['review-a1', 'review-a2', 'missing'], ['review-c'],
                ['review-a1', 'review-a2', 'review-c']):
        rows = store.charts.registered_album_tracks(ids)
        assert {row['requested_local_id'] for row in rows} == set(ids) - {'missing'}
        for row in rows:
            recording, plays, status = expected[row['requested_local_id']]
            assert (row['recording_id'], row['plays'], row['rating_status']) == (recording, plays, status)
            assert row['liked'] is (status == 'LIKE')
            assert row['title'] == ('Shared Song' if recording == first else 'Different Song')
            assert row['artist'] == ('Artist One' if recording == first else 'Artist Two')
        observed.append(rows)
    # A competing account affects both files for that recording, never another recording.
    ratings.record_observations(store, other, {'review-vb': 'DISLIKE'}, source='sync', now=40)
    assert all(row['rating_status'] == 'DISLIKE' and row['plays'] == 3
               for row in store.charts.registered_album_tracks(['review-a1', 'review-a2']))
    ratings.record_observations(store, other, {'review-vb': 'INDIFFERENT'}, source='sync', now=50)
    ratings.record_observations(store, main, {'review-va': 'INDIFFERENT'}, source='api', now=50)
    cleared = store.charts.registered_album_tracks(['review-a1', 'review-a2', 'review-c'])
    assert [row['rating_status'] for row in sorted(cleared, key=lambda row: row['requested_local_id'])] == [
        'INDIFFERENT', 'INDIFFERENT', 'DISLIKE']
    assert store.charts.registered_album_tracks(['missing']) == []
    assert outside not in {row['track_id'] for row in cleared}
    record_property('selected_rows_before_clear', observed)
    record_property('selected_rows_after_clear', cleared)
