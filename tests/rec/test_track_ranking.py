"""Independent ranking checks against real listener publications and candidate delivery."""
from math import tanh

import pytest

from tests.rec.test_listener_affinity import START, _listen
from tests.rec.test_permanent_taste import DAY, _complete, _track
from yt_playlist.composition.surface_composition import queries
from yt_playlist.core import personal_score_cache
from yt_playlist.library import personal_scores
from yt_playlist.rec import listener_calibration, rec_params, recording_ranking, track_ranking


def test_generated_returns_and_album_interest_without_personal_playlists(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    store.playlists.upsert_playlist(account, 'PLmix', 'Mix', 1, '', START)
    store.playlists.mark_generated_playlist('PLmix')
    song = _track(store, 'a', 'First', 'Solo', 'rock')
    sibling = _track(store, 'b', 'Second', 'Solo', 'rock')
    other = _track(store, 'c', 'Blue', 'Jazz', 'jazz')
    cold = _track(store, 'd', 'Unheard', 'Elsewhere', 'rock')
    for day in range(12):
        _listen(store, account, song, 'a', START + day * DAY, 'PLmix')
    now = START + 12 * DAY
    _complete(store, now)
    single = track_ranking.prepare(store, now)
    traces = single.traces(store, single.scores)
    assert traces[song]['durable'] > traces[sibling]['durable'] > 0
    assert traces[song]['plays'] == 12
    assert traces[sibling]['plays'] == 0
    assert single.scores[cold] == single.scores[other] == 0
    assert single.explore[song] < single.scores[song]
    assert single.explore[sibling] == single.scores[sibling]
    for day in range(6):
        _listen(store, account, other, 'c', now + day * DAY, 'OLAK5uy_album')
    now += 6 * DAY
    _complete(store, now)
    assert personal_scores.prepare(store, now)
    ranking = personal_score_cache.get(store).ranking
    after = ranking.traces(store, ranking.scores)
    assert after[other]['durable'] > 0 and after[song]['durable'] > 0
    assert after[cold]['final'] == 0 and not after[cold]['subjects']
    assert set(after[song]['predictions']) == set(listener_calibration.OUTCOMES)
    recording_ranking.run_batch(store, now)
    published = store.recommendations.page('home', 'all', 'explore')
    assert {row['key']: row['score'] for row in published} == pytest.approx(ranking.explore)
    assert [row['key'] for row in published] == [item.key for item in queries(store).catalog(now)]
    # Hold the library and all responses constant but change ownership and baskets.
    playlist = store.playlists.upsert_playlist(account, 'PLmine', 'My list', 2, '', now)
    entries = store.tracks.track_ids_for_videos(['b', 'c', 'd'])
    for pair in [('b', 'd'), ('c', 'b')]:
        store.playlists.set_playlist_tracks(playlist, [entries[v] for v in pair])
        updated = track_ranking.prepare(store, now)
        assert updated.scores == ranking.scores
        assert updated.explore == ranking.explore


def test_eligible_neighbors_follow_feedback_in_one_fixed_pool(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    a, b, c = [_track(store, v, v.upper(), 'Solo', 'rock') for v in 'abc']
    now = START + 300
    _complete(store, now)
    assert track_ranking.prepare(store, now).scores == {a: 0., b: 0., c: 0.}
    store.tracks.record_item_ratings(account, {'c': 'LIKE'}, source='api', now=START)
    _complete(store, now)
    personal_scores.prepare(store, now)
    ranking = personal_score_cache.get(store).ranking
    recording_ranking.run_batch(store, now)
    rows = store.recommendations.page('home', 'all', 'wheelhouse')
    assert rows[0]['key'] == c and rows[0]['score'] == ranking.scores[c] > ranking.scores[a]
    assert ranking.scores[a] == ranking.scores[b]
    command = queries(store)
    before = command.wheelhouse(now, limit=1, include_traces=True, explain=True, prepared=ranking)
    assert before['decisions'][c]['next'][0] == a
    assert before['traces'][c]['durable'] > 0
    assert before['traces'][a]['durable'] == 0
    radio = personal_score_cache.get(store).radio_scores
    rec_params.set_param(store, 'track_rank_affinity', 0)
    personal_scores.prepare(store, now)
    updated = personal_score_cache.get(store)
    assert updated.ranking.scores[c] < ranking.scores[c]
    assert updated.radio_scores == radio
    store.rec_model.record_feedback('for_you', a, 'dismiss', until=now+5, now=now)
    limited = command.wheelhouse(now, limit=1, include_traces=True, explain=True, prepared=ranking)
    assert limited['decisions'][c]['next'][0] == b
    assert a not in limited['candidates']
    restored = command.wheelhouse(now+6, limit=1, include_traces=True, explain=True, prepared=ranking)
    assert restored['decisions'][c]['next'][0] == a


def test_latest_direct_request_is_scoped_and_temporary(store):
    store.accounts.upsert_account('main', None, True)
    a, b = [_track(store, v, v.upper(), 'Solo', 'rock') for v in 'ab']
    store.rec_signals.record_mood([a], -1, now=START)
    before = personal_scores.listener_ranking(store, START)
    assert before.explore[a] < before.explore[b] == 0
    store.rec_model.record_feedback('for_you', a, 'more', now=START + 1)
    after = personal_scores.listener_ranking(store, START + 1)
    assert after.scores[a] > after.scores[b] == 0
    assert after.traces(store, [a])[a]['feedback'] == rec_params.get_param(store, 'track_rank_appetite')
    later = START + (1 + rec_params.get_param(store, 'recent_horizon_days')) * DAY
    assert personal_scores.listener_ranking(store, later).scores == {a: 0., b: 0.}


def test_generated_forecast_lift_is_relative_to_personal_baseline(store):
    account = store.accounts.upsert_account('main', None, True)
    store.playlists.upsert_playlist(account, 'PLmix', 'Mix', 1, '', START)
    store.playlists.mark_generated_playlist('PLmix')
    keys = [_track(store, v, v.upper(), 'Solo', 'rock') for v in 'ab']
    for day in range(6):
        i = day % 2
        _listen(store, account, keys[i], 'ab'[i], START + day * DAY, 'PLmix',
                end='next' if i else 'ended')
    now = START + 6 * DAY
    _complete(store, now)
    ranking = track_ranking.prepare(store, now)
    traces = ranking.traces(store, keys)
    for key, row in traces.items():
        responses = row['predictions']
        assert set(responses) == set(listener_calibration.OUTCOMES)
        assert responses['pause']['contribution'] == 0
        assert row['predicted'] == pytest.approx(sum(r['contribution'] for r in responses.values()))
        assert row['final'] == pytest.approx(tanh(row['durable'] + row['transient_delta'] +
            row['fatigue'] + row['freshness'] + row['predicted']))
    assert ranking.scores[keys[0]] > ranking.scores[keys[1]]
    rec_params.set_param(store, 'track_rank_early', 0)
    reranked = track_ranking.prepare(store, now)
    assert any(r['predictions']['early']['contribution'] for r in traces.values())
    for key, row in traces.items():
        assert reranked.scores[key] == pytest.approx(tanh(
            row['combined'] - row['predictions']['early']['contribution']))
