"""Presentation excludes consumed suggestions while preserving queued replays."""
from yt_playlist.web.radio_projection import history_tracks, upcoming_tracks


def test_consumed_suggestions_are_hidden_but_explicit_future_occurrences_remain():
    tracks = [{'key': 'current', 'saved': False}, {'key': 'next', 'saved': False},
              {'key': 'replay', 'saved': True}]
    assert upcoming_tracks(tracks, [{'key': 'current'}, {'key': 'replay'}]) == tracks[1:]
    assert len(tracks) == 3


def test_selection_preserves_explicit_future_occurrences_without_display_flags():
    tracks = [{'key': 'current'}, {'key': 'next'}, {'key': 'replay'}]
    assert upcoming_tracks(tracks, [{'key': 'current'}, {'key': 'replay'}], [{'key': 'replay'}]) == tracks[1:]


def test_history_positions_follow_the_saved_queue_after_repeats_and_removals():
    a, b, c, removed = [{'key': key} for key in ('a', 'b', 'c', 'removed')]
    history = history_tracks([a, b, c], [a, b, a, removed, c], 2, 2)
    assert [track['key'] for track in history] == ['a', 'b', 'a', 'removed', 'c']
    assert [track['radio_position'] for track in history] == [0, 1, 0, None, 2]
    assert all('radio_position' not in track for track in (a, b, c, removed))


def test_missing_song_is_not_inserted_into_history_when_music_jumps_ahead():
    tracks = [{'key': key} for key in ('FOIMAL', 'Forest of Wishes', 'Love Lights the Underground')]
    history = history_tracks(tracks, [tracks[0], tracks[2]], 2, 2)
    assert [row['radio_position'] for row in history] == [0, 2]


def test_attempted_songs_remain_visible_without_becoming_listening_evidence():
    tracks = [{'key': key, **({'unplayed': True} if key in {'failed-a', 'failed-b'} else {})}
              for key in ('first', 'failed-a', 'failed-b', 'current', 'future')]
    heard = [tracks[0], tracks[3]]
    history = history_tracks(tracks, heard, 3, 3)
    assert [track['key'] for track in history] == ['first', 'failed-a', 'failed-b', 'current']
    assert [track['radio_position'] for track in history] == [0, 1, 2, 3]
    assert [track['key'] for track in heard] == ['first', 'current']
    assert [track['key'] for track in upcoming_tracks(tracks, history)] == ['future']


def test_alternate_video_keeps_the_recordings_saved_position():
    track = {'key': '@recording:5445|quantic', 'video_id': 'catalog-video'}
    observed = {**track, 'video_id': 'alternate-video', '_radio_queue_video_id': 'alternate-video'}
    history = history_tracks([track], [observed], 0, 0)
    assert len(history) == 1
    assert history[0]['radio_position'] == 0
    assert upcoming_tracks([track], history) == []


def test_catalog_reassociation_does_not_add_a_second_playback_row():
    old = {'key': 'song|artist', 'recording_id': 1647, 'video_id': 'same-video', 'liked': False}
    current = {**old, 'key': '@musicbrainz-recording:identified', 'identity_key': '@musicbrainz-recording:identified',
               'recording_id': 18677, 'liked': True}
    next_song = {'key': 'next|artist', 'recording_id': 145, 'video_id': 'next-video'}
    history = history_tracks([current, next_song], [old], 1, 1)
    assert [row['recording_id'] for row in history] == [18677, 145]
    assert history[0]['key'] == history[0]['identity_key'] == current['key']
    assert history[0]['liked'] is True
    assert [row['radio_position'] for row in history] == [0, 1]
    assert old['recording_id'] == 1647 and old['liked'] is False


def test_reassociation_preserves_a_real_return_to_the_same_song():
    old = {'key': 'song|artist', 'recording_id': 1647, 'video_id': 'same-video', 'liked': False}
    current = {**old, 'key': 'identified-song', 'recording_id': 18677, 'liked': True}
    other = {'key': 'other', 'recording_id': 145, 'video_id': 'other-video'}
    history = history_tracks([current, other], [old, other, old], 0, 1)
    assert [row['recording_id'] for row in history] == [18677, 145, 18677]
    assert [row['radio_position'] for row in history] == [0, 1, 0]
    assert all(row['liked'] for row in history if row['video_id'] == 'same-video')


def test_changed_native_video_retains_its_own_identity_and_rating():
    queued = {'key': 'queued', 'video_id': 'queued-video', 'recording_id': 1, 'liked': True}
    observed = {'key': 'actual', 'video_id': 'actual-video', 'recording_id': 2, 'liked': False,
                '_radio_queue_video_id': 'queued-video'}
    history = history_tracks([queued], [observed], 0, 0)
    assert len(history) == 1
    assert history[0] == {**observed, 'radio_position': 0}


def test_stream_projection_preserves_explicit_pending_jobs_without_count_inference():
    from types import SimpleNamespace

    from yt_playlist.web.radio_projection import saved_view, status_view
    from yt_playlist.web.radio_state import Session

    branches = [
        {'slot': 0, 'tracks': [{'key': 'short-complete'}], 'filling': True,
         'preparing': False, 'more_pending': False},
        {'slot': 1, 'tracks': [{'key': 'pending-refill'}], 'filling': False,
         'preparing': False, 'more_pending': True},
        {'slot': 2, 'tracks': [{'key': 'retained-alternative'}], 'filling': False,
         'preparing': True, 'more_pending': False},
    ]
    directions = SimpleNamespace(public=lambda *args, **kwargs: [dict(branch) for branch in branches],
                                 active=0, menu_id='menu', revision=1)
    session = Session(SimpleNamespace(tuning={}), 'Radio',
                      directions=directions)
    visible = status_view(session, active=True, connected=True, now=10)['directions']
    assert [(branch['preparing'], branch['more_pending']) for branch in visible] == [
        (False, False), (False, True), (True, False)]
    assert visible[2]['tracks'] == [{'key': 'retained-alternative'}]

    saved = saved_view({'app_owned': True, 'directions': {'active': 0, 'filling': True,
        'slots': [{'tracks': [{'key': 'short-saved'}]}]}}, active=True)
    assert saved['directions'][0]['more_pending'] is False
    assert saved['directions'][0]['preparing'] is False


def test_history_tracks_ignores_queued_future_replays_and_preserves_occurrence_positions():
    a = {'key': 'a', 'video_id': 'vid-a', 'title': 'Song A'}
    b = {'key': 'b', 'video_id': 'vid-b', 'title': 'Song B'}
    a_replay = {**a, '_radio_replay': True}

    # Queued replay at index 2 must not duplicate Song A while still at position 0.
    at_start = history_tracks([a, b, a_replay], [a], 0, 0)
    assert [row['key'] for row in at_start] == ['a']
    assert [row['radio_position'] for row in at_start] == [0]

    # Once the replay actually plays at position 2, each row keeps its own queue position.
    after_replay = history_tracks([a, b, a_replay], [a, b, a_replay], 2, 2)
    assert [row['key'] for row in after_replay] == ['a', 'b', 'a']
    assert [row['radio_position'] for row in after_replay] == [0, 1, 2]

    # Auto-queued _radio_replay in scheduled must not rescue a stale now-playing entry.
    stale_menu = [{'key': 'b'}, {'key': 'a', '_radio_replay': True}]
    scheduled_replay = [{'key': 'a', '_radio_replay': True}, {'key': 'b', '_radio_replay': True}]
    assert [t['key'] for t in upcoming_tracks(stale_menu, [a, b], scheduled_replay)] == ['a']
