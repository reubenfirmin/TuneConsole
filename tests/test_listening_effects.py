"""Listening explanations must report the scorer's changes, including sparse coverage."""
import numpy as np
import pytest

from yt_playlist.library import listening_effect_inputs
from yt_playlist.rec import embedding_vectors, group_viz, listening_effects, rec_params, scoring, score_weights, taste_context
from tests.conftest import seed_catalog_track
from tests.group_support import publish_keyed
from tests.taste_support import _client


def test_counterfactual_reapplies_percentiles_and_keeps_the_population_fixed():
    keys = ['a', 'b', 'c', 'outside']
    components = {'combined': np.array([.9, .6, .7, 1.]),
                  'now': np.array([.8, 0., 0., 0.]), 'session': np.zeros(4)}
    result = listening_effects.rank_effects(keys, components, {'b': 1.4}, {'a', 'b', 'c'}, cap=1.4)
    # With NOW: b (.25 * 1.4) follows c (.5) and a (.75). Without NOW:
    # b (.5 * 1.4) follows c (.75). The outside recording has no position.
    assert result['now'] == {'total': 3, 'moved': 3, 'adjusted': True,
                              'up': [{'key': 'a', 'before': 3, 'after': 1, 'cause': 'score'}],
                              'down': [{'key': 'c', 'before': 1, 'after': 2, 'cause': 'score'},
                                       {'key': 'b', 'before': 2, 'after': 3, 'cause': 'score'}]}
    assert result['session'] == {'total': 3, 'moved': 0, 'adjusted': False, 'up': [], 'down': []}


def test_changed_scores_without_changed_order_are_not_claimed_as_ranking_movement():
    result = listening_effects.rank_effects(['a', 'b'], {
        'combined': np.array([.5, .5]), 'now': np.array([.2, .2]), 'session': np.zeros(2)},
        None, {'a', 'b'}, cap=1.4)
    assert result['now']['adjusted']
    assert result['now']['moved'] == 0
    assert result['now']['up'] == [] and result['now']['down'] == []
    assert not result['session']['adjusted']


def test_mix_weight_comparison_does_not_activate_the_today_fallback():
    head = {'groups': [{'group_id': gid, 'size': 10, 'name': gid, 'rep_keys': [gid]}
                       for gid in ('a', 'b')]}
    result = listening_effects.mix_effects(head, {}, {'a': 1., 'b': 1.}, 'now', {'a': .5}, 1.)
    rows = {row['id']: row for row in result['now']['rows']}
    assert rows['a']['before'] == pytest.approx(50)
    assert rows['a']['after'] == pytest.approx(60)
    assert rows['b']['after'] == pytest.approx(40)
    assert rows['a']['after_width'] == 100
    assert result['session'] == {'rows': [], 'active': False, 'superseded': True}
    disabled = listening_effects.mix_effects(head, {}, {'a': 1., 'b': 1.}, 'session', {'a': 1.}, 0.)
    assert all(not effect['rows'] and not effect['active'] for effect in disabled.values())


def _listening(store, *, grouped):
    now = 100_000.
    account = store.accounts.upsert_account('main', None, True)
    keys = [f'song {index}|artist {index}' for index in range(8)]
    for index, key in enumerate(keys):
        seed_catalog_track(store, key, f'Song {index}', f'Artist {index}', video_id=f'song-{index}',
                           thumbnail='/static/nag/intro.webp')
    if grouped:
        publish_keyed(store, [('House', keys[:4], .2), ('Jazz', keys[4:], .8)])
    vectors = [(key, np.array([1., index / 8], dtype=np.float32).tobytes())
               for index, key in enumerate(keys)]
    store.rec_model.replace_rec_vectors(vectors)
    ids = store.tracks.track_ids_for_videos(f'song-{index}' for index in range(8))
    playlist = store.playlists.upsert_playlist(account, 'saved', 'Saved songs', 8, 'saved', now)
    store.playlists.set_playlist_tracks(playlist, list(ids.values()))
    for index, key in enumerate(keys[:3]):
        store.history.record_play_event(account, key, f'song-{index}', now - 120 + index * 30,
                                        source_timezone='UTC')
    return now, keys


def test_song_effects_work_without_group_or_genre_coverage_and_match_the_production_scorer(store):
    now, keys = _listening(store, grouped=False)
    result = listening_effect_inputs.read(store, now, None)
    assert result['now']['heard'] == 3
    assert result['now']['mixes']['rows'] == []
    assert all('Not yet matched' not in row['note'] for row in result['now']['songs'])
    ranking = result['now']['rankings'][0]
    assert ranking['total'] == len(keys)
    assert ranking['adjusted']
    assert result['session']['rankings'][0]['deduplicated']
    assert not result['session']['rankings'][0]['adjusted']
    model_keys, matrix, index = embedding_vectors.load_vectors(store)
    taste = taste_context.playlist_taste(store, now=now)
    components = scoring.personalized_track_components(store, taste, matrix, index, now)
    scored = score_weights._apply_axis_weights(store, dict(zip(model_keys, components['combined'])), now)
    without = score_weights._apply_axis_weights(store, dict(zip(model_keys, components['combined'] - components['now'])), now)
    for row in ranking['up'] + ranking['down']:
        assert row['after'] == 1 + sum(value > scored[row['key']] for value in scored.values())
        assert row['before'] == 1 + sum(value > without[row['key']] for value in without.values())


def test_group_effects_do_not_require_track_vectors_and_details_keep_unmatched_and_incomplete_songs(store):
    now, keys = _listening(store, grouped=True)
    store.rec_model.replace_rec_vectors([])
    # A generated start is visible listening, but cannot become model evidence
    # until playback has been verified. A fourth ordinary track has no group.
    account = store.accounts.get_accounts()[0].id
    seed_catalog_track(store, 'unmatched|artist', 'Unmatched', 'Artist', video_id='unmatched')
    store.history.record_play_event(account, 'unmatched|artist', 'unmatched', now - 10, source_timezone='UTC')
    store.playlists.upsert_playlist(account, 'generated', 'Mix', 1, 'mix', now - 10)
    store.playlists.mark_generated_playlist('generated')
    store.history.record_play_event(account, keys[4], 'song-4', now - 5,
                                    playlist_ytm_id='generated', source_timezone='UTC')
    reading = listening_effect_inputs.read(store, now, group_viz.prepared(store))
    assert reading['now']['mixes']['rows']
    assert not reading['now']['rankings']
    notes = {row['key']: row['note'] for row in reading['now']['songs']}
    assert notes['unmatched|artist'] == 'Not yet matched to similar music for choosing mixes.'
    assert notes[keys[4]] == 'This play has no confirmed completion yet.'
    assert notes[keys[0]] == 'Used to choose the music for mixes.'
    assert reading['session']['mixes']['superseded']


def test_rendered_cards_show_music_comparisons_and_plain_reasons(store):
    now, keys = _listening(store, grouped=False)
    client = _client(store, now=now)
    initial = client.get('/taste/panels/learning')
    assert initial.status_code == 200
    assert 'hx-get="/taste/viz/listening-effects"' in initial.text
    assert 'Song 0' in initial.text
    response = client.get('/taste/viz/listening-effects')
    assert response.status_code == 200
    html = response.text
    assert initial.text.count('Recommendation changes</h3>') == 1
    assert '<h4>Now</h4>' in html and '<h4>Today</h4>' in html
    assert '<h5>Music for mixes</h5>' not in html  # No published groups in this library.
    assert html.count('<h5>Moving up</h5>') == 1
    assert html.count('<h5>Moving down</h5>') == 1
    assert 'Listening patterns raises this song' in html
    assert 'Listening details' in initial.text
    assert '/static/nag/intro.webp' in html
    assert 'Song ' in html
    assert 'eligible tracks' not in html and 'help choose music groups' not in html


def test_no_listening_does_not_load_vector_models(store, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError('There is no listening to compare')
    monkeypatch.setattr(embedding_vectors, 'load_vectors', unexpected)
    monkeypatch.setattr(embedding_vectors, 'load_content_vectors', unexpected)
    result = listening_effect_inputs.read(store, 100_000., None)
    assert result['now']['songs'] == []
    assert result['session']['rankings'] == []
