"""Worker replay, probability estimates and feedback at the time it becomes knowable."""
from contextlib import closing

import numpy as np
import pytest

from tests.rec.test_listener_affinity import START, _listen
from tests.rec.test_permanent_taste import DAY, _complete, _track
from yt_playlist.composition.store import Store
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE
from yt_playlist.rec import listener_calibration, listener_forecasts, permanent_taste, rec_params


@pytest.mark.parametrize('correction', ['INDIFFERENT', 'DISLIKE'])
def test_rebuilt_forecasts_keep_evidence_until_the_rating_changes(store, correction):
    account = store.accounts.upsert_account('main', None, True)
    keys = {v: _track(store, v, v.upper(), 'Solo', 'rock') for v in 'ab'}

    def play(video, day, mark=None):
        at = START + day * DAY
        _listen(store, account, keys[video], video, at, 'OLAK5uy_album')
        if mark:
            store.tracks.record_item_ratings(account, {video: mark}, source='api', now=at + 15)

    def results(day, page=1):
        doc = _complete(store, START + day * DAY + 300, page)
        report = doc['response_forecasts']['listeners'][str(account)]
        return sorted(report['receipts'].values(), key=lambda r: r['at']), report['evaluation']['skull']

    play('a', 0, 'LIKE')
    play('b', 1, 'DISLIKE')
    original, errors = results(1)
    before = original[1]
    assert before['predictions']['like']['probability'] == .75
    assert before['predictions']['skull']['probability'] == .25
    assert errors['dates'][before['day']]['error'] == .5625
    play('a', 2, correction)
    play('b', 3)
    refreshed, _ = results(3)
    assert refreshed[1]['predictions'] == before['predictions']
    assert refreshed[3]['predictions']['like']['baseline'] < .5
    for day, page in ((3, 100), (120, 1)):
        store.rec_proposals.put_proposals(PERMANENT_SURFACE, {}, START + day * DAY)
        rebuilt, errors = results(day, page)
        assert rebuilt[1]['predictions'] == before['predictions']
        assert errors['dates'][before['day']]['error'] == .5625
        assert rebuilt[3]['predictions'] == refreshed[3]['predictions']


def test_only_rating_withdrawn_after_archived_unrated_plays(store):
    account = store.accounts.upsert_account('main', None, True)
    a = _track(store, 'a', 'First', 'Solo', 'rock')
    b = _track(store, 'b', 'Other', 'Solo', 'rock')
    _listen(store, account, a, 'a', START)
    store.tracks.record_item_ratings(account, {'a': 'LIKE'}, source='api', now=START + 10)
    for day in (12, 24, 36):
        _listen(store, account, b, 'b', START + day * DAY)
    store.tracks.record_item_ratings(account, {'a': 'INDIFFERENT'}, source='api', now=START + 30 * DAY)

    def forecast(page_size):
        now = START + 150 * DAY
        store.rec_proposals.put_proposals(PERMANENT_SURFACE, {}, now)
        document = _complete(store, now, page_size)
        assert document['calibration']['listeners'][str(account)]['like']['count'] == 0
        report = document['response_forecasts']
        assert a not in report['archive'][str(account)].get('marks', {})
        return sorted(report['listeners'][str(account)]['receipts'].values(), key=lambda r: r['at'])

    rows = forecast(1)
    assert rows == forecast(100)
    assert [row['predictions']['like']['baseline'] for row in rows] == [.5, .75, .5, .5]
    assert [row['predictions']['skull']['baseline'] for row in rows] == [.5, .25, 1 / 6, .5]
    assert rows[-1]['predictions']['like']['fallback'] == 'unobserved'


def test_reversal_keeps_fitted_probabilities_for_earlier_dates(store):
    account = store.accounts.upsert_account('main', None, True)
    keys = {v: _track(store, v, v.upper(), 'Solo', 'rock') for v in 'abc'}
    for day, video in enumerate('abcabcabcabc'):
        at = START + day * DAY
        _listen(store, account, keys[video], video, at, end='next' if day % 4 == 1 else 'ended')
        if day < 2:
            store.tracks.record_item_ratings(account, {video: 'LIKE' if day == 0 else 'DISLIKE'},
                                             source='api', now=at + 15)

    def predictions(day):
        doc = _complete(store, START + day * DAY, 100)
        receipts = doc['response_forecasts']['listeners'][str(account)]['receipts']
        return {key: row['predictions'] for key, row in receipts.items()}

    before = predictions(12)
    assert any(row['like']['reliability'] for row in before.values())
    store.tracks.record_item_ratings(account, {'a': 'DISLIKE'}, source='api', now=START + 13 * DAY)
    store.rec_proposals.put_proposals(PERMANENT_SURFACE, {}, START + 14 * DAY)
    after = predictions(14)
    for identity, estimates in before.items():
        for outcome, estimate in estimates.items():
            assert after[identity][outcome] == pytest.approx(estimate)


def test_forecast_ridge_matches_standardized_batch_and_clamps_predictions(store):
    params = rec_params.get_params(store, (*listener_calibration.PARAMETERS, *listener_forecasts.PARAMETERS))
    x = np.array([[0., 1., .04], [1., 1., .05], [3., 1., .03], [4., 1., .032]])
    y = np.array([0., 0., 1., 1.])
    stats = {}
    for i, row in enumerate(x):
        listener_forecasts._accumulate_response(stats, 'complete', row, int(y[i]), str(i), 'generated')
    rates, models = listener_forecasts._fit_responses(stats, params)
    z = (x - x.mean(axis=0)) / np.maximum(.1, x.std(axis=0))
    expected = .5 + z @ np.linalg.solve(z.T @ z + 30 * np.eye(3), z.T @ (y - .5))
    for row, want in zip(x, expected):
        result = listener_forecasts._probabilities(row, rates, models, 'generated')
        assert result['complete']['reliability'] == .25
        assert result['complete']['probability'] == pytest.approx(.5 + .25 * (want - .5))
        assert result['pause']['fallback'] == 'unobserved'
    for value, bound in ((-1000., 0.), (1000., 1.)):
        result = listener_forecasts._probabilities([value, 1., 0.], rates, models, 'generated')
        assert result['complete']['probability'] == .5 + .25 * (bound - .5)


def test_response_reliability_counts_dates_for_each_source_and_outcome(store):
    params = rec_params.get_params(store, (*listener_calibration.PARAMETERS, *listener_forecasts.PARAMETERS))
    stats = {}
    for day in range(30):
        for name in ('complete', 'like'):
            listener_forecasts._accumulate_response(stats, name, np.array([0.]), int(day > 0), day, 'generated')
    for _ in range(20):
        listener_forecasts._accumulate_response(stats, 'complete', np.array([1.]), 0, 30, 'playlist')
    rates, models = listener_forecasts._fit_responses(stats, params)
    playlist = listener_forecasts._probabilities([1.], rates, models, 'playlist')
    generated = listener_forecasts._probabilities([0.], rates, models, 'generated')
    assert generated['complete']['reliability'] == 30 / 42
    assert playlist['complete']['reliability'] == 1 / 13
    assert playlist['complete']['baseline'] - 1 / 13 <= playlist['complete']['probability']
    assert playlist['like']['probability'] == playlist['like']['baseline']
    assert playlist['like']['fallback'] == 'unobserved source'
    assert playlist['like']['reliability'] == 0


def test_worker_keeps_labels_separate_and_scorer_never_trains(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', None, False)
    store.playlists.upsert_playlist(account, 'PLmix', 'Mix', 3, '', START)
    store.playlists.mark_generated_playlist('PLmix')
    keys = [_track(store, str(i), f'Song {i}', 'Solo', 'rock') for i in range(4)]
    for i, (queue, end, seconds, status) in enumerate([
            ('PLmix', 'next', 15, 'DISLIKE'), ('OLAK5uy_album', 'ended', 180, 'LIKE'),
            ('PLmix', 'next', 140, None), ('PLmix', None, 0, None)]):
        at = START + i * DAY
        _listen(store, account, keys[i], str(i), at, queue, end=None)
        if status:
            store.tracks.record_item_ratings(account, {str(i): status}, source='api', now=at + 4)
        if i == 1:
            store.player_events.record_player_event(account, 'state', '1', 5, 180, queue, {'paused': True}, at + 5)
            store.player_events.record_player_event(account, 'state', '1', 5, 180, queue, {'paused': False}, at + 9)
        if end:
            store.player_events.record_player_event(account, end, str(i), seconds, 180, queue, None, at + seconds)
    now = START + 3 * DAY + 300
    document = _complete(store, now, 1)
    prepared = document['response_forecasts']['listeners'][str(account)]
    report = prepared['evaluation']
    samples = sorted(prepared['receipts'].values(), key=lambda r: r['at'])
    assert len(samples) == 4
    assert samples[0]['predictions']['complete']['baseline'] == .5
    assert samples[1]['predictions']['complete']['baseline'] == .25
    assert samples[1]['predictions']['complete']['fallback'] == 'one-sided'
    assert samples[2]['predictions']['complete']['fallback'] is None
    assert samples[2]['predictions']['late']['fallback'] == 'one-sided'
    assert samples[3]['actual'] == {}
    assert report['complete']['sources'] == {'generated': dict(starts=3, measured=2),
                                               'album': dict(starts=1, measured=1)}
    assert report['return']['error'] is None
    assert samples[1]['actual']['pause'] == samples[1]['actual']['like'] == 1
    assert samples[1]['actual']['skull'] == samples[1]['actual']['early'] == 0
    assert samples[0]['actual']['skull'] == samples[0]['actual']['early'] == 1
    assert samples[2]['actual']['late'] == 1
    assert report['pause']['sources']['generated']['measured'] == 0
    expected = [(r['actual']['complete'] - r['predictions']['complete']['probability']) ** 2
                for r in samples if 'complete' in r['actual']]
    assert report['complete']['error'] == pytest.approx(sum(expected) / 3)
    monkeypatch.setattr(np.linalg, 'solve', lambda *a: pytest.fail('training on read'))
    monkeypatch.setattr(store.history, 'listening_window_plays', lambda *a: pytest.fail('rescanning history'))
    reads = []
    fetch = store.rec_proposals.get_proposals

    def read(surface):
        reads.append(surface)
        return fetch(surface)

    monkeypatch.setattr(store.rec_proposals, 'get_proposals', read)
    forecast = listener_forecasts.response_forecasts(store, account, now)
    result = forecast(keys[1], 'Solo', None, 'generated')
    forecast(keys[2], 'Solo', None, 'album')
    assert reads.count(PERMANENT_SURFACE) == 1
    assert tuple(result) == listener_calibration.OUTCOMES
    assert all(0 <= response['probability'] <= 1 for response in result.values())
    assert result['complete']['reliability'] > 0
    assert result['pause']['reliability'] == result['return']['reliability'] == 0
    for owner, at in ((other, now), (account, now - 1)):
        cold = listener_forecasts.response_forecasts(store, owner, at)(keys[0], 'Solo', None, 'album')
        assert all(r['probability'] == r['baseline'] == .5 and not r['reliability'] for r in cold.values())


def test_unresolved_start_and_seven_full_dates_keep_original_forecasts(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'v', 'Song', 'Solo', 'rock')
    _listen(store, account, key, 'v', START, end=None)
    first = _complete(store, START + 1)['response_forecasts']['listeners'][str(account)]
    initial, = first['receipts'].values()
    assert initial['actual'] == {}
    store.player_events.record_player_event(account, 'ended', 'v', 180, 180, 'PL', None, START + 180)
    _listen(store, account, key, 'v', START + 7 * DAY)
    midnight = START - 3600 + 8 * DAY
    for at, mature in ((midnight - 1, False), (midnight, True)):
        published = _complete(store, at)['response_forecasts']['listeners'][str(account)]
        row, last = sorted(published['receipts'].values(), key=lambda r: r['at'])
        assert row['predictions'] == initial['predictions']
        assert row['actual']['complete'] == 1 and 'like' not in row['actual']
        assert ('return' in row['actual']) == mature
        assert last['predictions']['return']['baseline'] == .5
    assert row['actual']['return'] == 1
    assert published['evaluation']['return']['error'] == .25
    later = midnight + 120 * DAY
    idle = _complete(store, later)['response_forecasts']
    assert idle['through'] == later
    assert len(idle['listeners'][str(account)]['evaluation']['return']['dates']) == 2


def test_response_crossing_midnight_is_unavailable_to_that_dates_replay(store):
    account = store.accounts.upsert_account('main', None, True)
    keys = [_track(store, str(i), f'Song {i}', 'Solo', 'rock') for i in range(3)]
    midnight = START - 3600 + DAY
    _listen(store, account, keys[0], '0', midnight - 60)
    _listen(store, account, keys[1], '1', midnight + 600, end='next')
    _listen(store, account, keys[2], '2', midnight + DAY + 600)
    doc = _complete(store, midnight + DAY + 900)['response_forecasts']
    first, second, third = sorted(doc['listeners'][str(account)]['receipts'].values(), key=lambda r: r['at'])
    assert first['actual']['complete'] == 1
    assert second['predictions']['complete']['fallback'] == 'unobserved'
    assert third['predictions']['complete']['reliability'] == 2 / 14


def test_later_explicit_mark_survives_daily_label_limit(store):
    account = store.accounts.upsert_account('main', None, True)
    first = _track(store, 'a', 'First', 'Solo', 'rock')
    song = _track(store, 'b', 'Second', 'Solo', 'rock')
    _listen(store, account, first, 'a', START)
    store.tracks.record_item_ratings(account, {'a': 'LIKE'}, source='api', now=START + 35)
    _listen(store, account, song, 'b', START + DAY)
    _listen(store, account, song, 'b', START + DAY + 3600)
    store.tracks.record_item_ratings(account, {'b': 'DISLIKE'}, source='api', now=START + DAY + 3630)
    _listen(store, account, first, 'a', START + 2 * DAY)
    doc = _complete(store, START + 120 * DAY)['response_forecasts']
    assert doc['archive'][str(account)]['marks'][song]['status'] == 'DISLIKE'
    report = doc['listeners'][str(account)]['evaluation']['skull']
    assert [d['count'] for d in report['dates'].values()] == [1, 1, 1]


def test_historical_forecasts_resume_and_match_one_pass_with_open_tail(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    rec_params.set_param(store, 'recent_horizon_days', 7)
    keys = [_track(store, str(i), f'Song {i}', f'Artist {i}', 'rock') for i in range(3)]
    for day in range(40):
        i = day % 3
        _listen(store, account, keys[i], str(i), START + day * DAY, end='next' if i == 1 else 'ended')
    now = START + 40 * DAY
    assert permanent_taste.prepare(store, now, page_size=3)
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        _complete(reopened, now, 3)
        _listen(reopened, account, keys[0], '0', now + DAY)
        later = now + DAY + 300
        stepped = _complete(reopened, later, 5)['response_forecasts']
        assert len(stepped['listeners'][str(account)]['receipts']) == 41
        reopened.rec_proposals.put_proposals(PERMANENT_SURFACE, {}, later)
        once = _complete(reopened, later, 512)['response_forecasts']
        assert stepped == once
        owner = once['listeners'][str(account)]
        assert len(owner['evaluation']['complete']['dates']) == 41
        assert len(owner['evaluation']['return']['dates']) == 34
        rec_params.set_param(reopened, 'forecast_penalty', 120)
        changed = _complete(reopened, later, 512)['response_forecasts']['listeners'][str(account)]
        assert changed['models']['complete'] != owner['models']['complete']
        assert changed['receipts'] == owner['receipts']
