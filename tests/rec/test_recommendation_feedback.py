import json

import pytest

from tests.rec.test_permanent_taste import _complete, _track
from tests.test_home_tuning import client_at
from yt_playlist.rec import rec_params, recommendation_feedback, score_weights, surfaces, transient


DAY = 86400
START = 40 * DAY + 3600


@pytest.mark.parametrize('playlist_request,direction', [(False, 1), (True, -1)])
def test_repeated_sound_choices_keep_their_direction_after_recent_expiry(file_backed_store, playlist_request, direction):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'sound', 'Sound', 'Jazz band', 'jazz')
    one_off = _track(store, 'single', 'Other sound', 'Other band', 'rock')
    pid = store.playlists.upsert_playlist(account, 'PLSound', 'Sound playlist', 1, '', START)
    store.playlists.set_playlist_tracks(pid, [store.tracks.track_ids_for_videos(['sound'])['sound']])
    clock = [START]
    axis, other_axis = 'artist:Jazz band', 'artist:Other band'
    form = {'pid': pid} if playlist_request else {'keys': json.dumps([key])}

    with client_at(store, clock) as client:
        for day in range(3):
            clock[0] = START + day * DAY
            assert client.post('/recs/mood', data={**form, 'dir': direction}).status_code == 200
            assert direction * transient.facet_leans(store, clock[0])[axis] > 0
        assert client.post('/recs/mood', data={'keys': json.dumps([one_off]), 'dir': 1}).status_code == 200
        assert transient.facet_leans(store, clock[0])[other_axis] > 0

        clock[0] += (rec_params.get_param(store, 'recent_horizon_days') + 1) * DAY
        published = _complete(store, clock[0])
        assert axis not in transient.facet_leans(store, clock[0])
        assert other_axis not in transient.facet_leans(store, clock[0])
        assert direction * (store.rec_model.get_weights(now=clock[0])[axis] - 1.) > 0
        assert other_axis not in published['weights']
        assert 'journey:energy_arc' not in published['weights']
        assert len(published['evidence'][axis]) == 3
        assert {row['direction'] for row in published['evidence'][axis]} == {direction}
        label = 'More/less like this playlist' if playlist_request else 'More/less like this song'
        evidence = client.get('/taste/learning/evidence', params={'facet': axis, 'through': published['through']})
        assert evidence.text.count(label) == 3


def test_flow_votes_affect_ordering_and_opposing_sessions_offset(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    clock = [START]
    pid = store.playlists.upsert_playlist(account, 'PLFlow', 'Flow', 0, '', START)
    store.playlists.mark_generated_playlist('PLFlow')
    playlist = store.playlists.get_playlist(pid)
    store.playlist_recipes.set_recipe(playlist.playlist_scope_id, {'journey': 'energy_arc'}, START)
    axis = 'journey:energy_arc'

    with client_at(store, clock) as client:
        for day in range(3):
            clock[0] = START + day * DAY
            assert client.post('/recs/journey', data={'pid': pid, 'dir': 1}).status_code == 200
            assert store.rec_model.get_session_weights(clock[0])[axis] > 1.

        clock[0] += DAY
        result = _complete(store, clock[0])
        assert not store.rec_model.get_session_weights(clock[0])
        assert score_weights.facet_preferences(store, clock[0], recent={}).weights[axis] > 1.
        assert set(result['weights']) == {axis}
        assert {row['source'] for row in result['evidence'][axis]} == {'Playlist flow feedback'}

        for day in (3, 4, 5):
            clock[0] = START + day * DAY
            assert client.post('/recs/journey', data={'pid': pid, 'dir': -1}).status_code == 200
            assert store.rec_model.get_session_weights(clock[0])[axis] < result['weights'][axis]

    result = _complete(store, clock[0] + DAY)
    assert axis not in result['weights']
    assert {row['direction'] for row in result['evidence'][axis]} == {-1, 1}


def test_playlist_reasons_change_only_target_suggestion_ranking(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    clock = [START]
    target = store.playlists.upsert_playlist(account, 'PLTarget', 'Target playlist', 2, '', START)
    other = store.playlists.upsert_playlist(account, 'PLOther', 'Other playlist', 2, '', START)
    for video, title, genre in [('jazz-seed', 'Jazz anchor', 'jazz'), ('rock-seed', 'Rock anchor', 'rock'),
                                ('jazz-fit', 'A jazz fit', 'jazz'), ('rock-fit', 'Z rock fit', 'rock')]:
        _track(store, video, title, 'Band', genre)
    members = list(store.tracks.track_ids_for_videos(['jazz-seed', 'rock-seed']).values())
    store.playlists.set_playlist_tracks(target, members)
    store.playlists.set_playlist_tracks(other, members)

    def rank(pid):
        return [item.title for item in surfaces.complete_playlist(store, pid, now=clock[0])]

    assert rank(target) == rank(other) == ['A jazz fit', 'Z rock fit']
    playlist = store.playlists.get_playlist(target)
    with client_at(store, clock) as client:
        for day in range(3):
            clock[0] = START + day * DAY
            key = _track(store, f'jazz-{day}', f'Jazz example {day}', f'Band {day}', 'jazz')
            response = client.post('/recs/feedback', data={'item': key, 'surface': 'suggest', 'scope': target,
                                                          'kind': 'dismiss', 'reason': 'vibe'})
            assert response.status_code == 200
            assert recommendation_feedback.playlist_weights(store, playlist, clock[0])['genre:jazz'] < 1.
            assert key in store.rec_model.suppressed_keys('suggest', now=clock[0], scope=str(target))
            assert key not in store.rec_model.suppressed_keys('suggest', now=clock[0], scope=str(other))
            assert rank(target) == ['Z rock fit', 'A jazz fit']
            assert rank(other) == ['A jazz fit', 'Z rock fit']

        clock[0] += DAY
        assert recommendation_feedback.playlist_weights(store, playlist, clock[0]) == {}
        result = _complete(store, clock[0])
        assert 'genre:jazz' not in result['weights']
        assert result['playlist_feedback'][playlist.playlist_scope_id]['weights']['genre:jazz'] < 1.
        assert rank(target) == ['Z rock fit', 'A jazz fit']
        assert rank(other) == ['A jazz fit', 'Z rock fit']
        learning = client.get('/taste/panels/learning')
        assert learning.status_code == 200
        assert 'Target playlist' in learning.text and 'Wrong vibe' in learning.text
        assert 'Other playlist' not in learning.text


def test_permanent_taste_ignores_null_source_mood_events(store):
    key = _track(store, 'mood-null-source', 'Ambient track', 'Ambient Artist', 'ambient')
    store.rec_signals.record_mood([key], 1, START)
    assert store.player_events.recommendation_feedback(0., START + DAY) == []
    assert store.player_events.recommendation_feedback_revision(START + DAY) is None
    assert store.player_events.next_recommendation_feedback(0.) is None
    assert recommendation_feedback.repeated(store, START + DAY) == []
    assert _complete(store, START + DAY) is not None
    assert store.rec_signals.recent_mood_events(limit=5)
