"""Check confidence through the worker, including replacement of published evidence."""
import pytest

from tests.rec.test_listener_affinity import START, _listen
from tests.rec.test_permanent_taste import DAY, _complete, _track
from yt_playlist.rec import (listener_affinity, listener_appetite, listener_calibration,
                             listener_familiarity, listener_fatigue, rec_params)


def test_confidence_returns_conflict_and_withdrawal_at_every_level(store):
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('v', 'Song', 'Solo', album='Album', album_browse_id='MPREone')
    key = store.tracks.identity_key_for_video('v')
    queue = 'OLAK5uy_album'
    for day in range(7):
        _listen(store, account, key, 'v', START + day * DAY, queue)
    exit_at = START + 7 * DAY
    store.history.record_play_event(account, key, 'v', exit_at, playlist_ytm_id=queue,
                                    source_timezone='UTC', browser_listen_id='exit')
    store.player_events.record_player_event(account, 'next', 'v', 15, 180, queue, None, exit_at + 15)
    for day in (0, 6, 7):
        now = START + day * DAY + 300
        _complete(store, now, 1)
        result = listener_affinity.for_listener(store, account, now)
        row = result['recording'][key]
        assert row == result['artist']['Solo'] == result['release']['MPREone']
        rate = row['response_rates']['complete']
        personal = listener_calibration.for_listener(store, account, now)['complete']['baseline']
        assert rate['baseline'] == personal
        assert rate['count'] == row['reliability']['independent_days'] == day + 1
        late = row['response_rates']['late']
        assert late['count'] == (1 if day == 7 else 0)
        if day < 7:
            assert late['rate'] == late['baseline'] and late['confidence'] == 0
        if day == 0:
            assert row['score'] == 0
            assert row['reliability']['reasons'] == ['sparse']
            assert row['confidence'] == pytest.approx(1 / 3)
            assert rate['rate'] == pytest.approx(personal + (1 - personal) / 3)
            assert personal < rate['rate'] < 1
        elif day == 6:
            agreed = row
            assert row['confidence'] == pytest.approx(7 / 9)
            assert 0 < row['score'] < row['raw_score']
        else:
            assert row['reliability']['negative_days'] == 1
            assert row['reliability']['reasons'] == ['conflicting']
            assert row['confidence'] < agreed['confidence']
            assert 0 < row['score'] < agreed['score']
            assert rate['hits'] == 7
    rec_params.set_param(store, 'confidence_conflict', 0)
    assert listener_affinity.for_listener(store, account, now)['artist']['Solo']['confidence'] == pytest.approx(.8)
    rec_params.reset_param(store, 'confidence_conflict')
    assert store.history.record_browser_duration(account, 'v', 'exit', 1, audible=True)
    _complete(store, now + 1, 1)
    corrected = listener_affinity.for_listener(store, account, now + 1)
    for level, subject in (('recording', key), ('artist', 'Solo'), ('release', 'MPREone')):
        after = corrected[level][subject]
        assert after['confidence'] == agreed['confidence']
        assert after['reliability'] == agreed['reliability']
        assert after['response_rates']['complete']['count'] == 7


def test_one_episode_crosses_midnight_and_survives_archiving(store):
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('v', 'Song', 'Solo', album='Album', album_browse_id='MPREone')
    key = store.tracks.identity_key_for_video('v')
    midnight = START - 3600
    for offset in (-240, 60):
        at = midnight + offset
        _listen(store, account, key, 'v', at, 'OLAK5uy_album', end=None)
        store.player_events.record_player_event(account, 'ended', 'v', 180, 180, 'OLAK5uy_album',
                                                '{"outputEnded":true}', at + 180)
    now = midnight + 300
    _complete(store, now, 1)
    for model in (listener_affinity, listener_appetite, listener_fatigue, listener_familiarity):
        rows = model.for_listener(store, account, now)
        for level, subject in (('recording', key), ('artist', 'Solo'), ('release', 'MPREone')):
            row = rows[level][subject]
            assert row['reliability']['independent_days'] == 1
            assert 0 < row['confidence'] <= 1 / 3
            if model is listener_familiarity:
                assert row['plays'] == row['days'] == 2
            else:
                assert row['response_rates']['complete']['count'] == 1
    boundary = midnight + rec_params.get_param(store, 'recent_horizon_days') * DAY
    for later in (boundary, boundary + DAY):
        _complete(store, later, 1)
        archived = listener_familiarity.for_listener(store, account, later)['recording'][key]
        assert archived['plays'] == archived['days'] == 2
        assert archived['reliability']['independent_days'] == 1


def test_opposite_responses_to_two_albums_leave_only_the_artist_uncertain(store):
    account = store.accounts.upsert_account('main', None, True)
    for i, outcome in enumerate(('ended', 'next')):
        video, album = str(i), f'MPRE{i}'
        store.tracks.upsert_track(video, f'Song {i}', 'Solo', album=album, album_browse_id=album)
        key = store.tracks.identity_key_for_video(video)
        for day in range(6):
            _listen(store, account, key, video, START + (i * 6 + day) * DAY, f'OLAK5uy_{album}', end=outcome)
    now = START + 12 * DAY
    _complete(store, now, 1)
    result = listener_affinity.for_listener(store, account, now)
    positive, negative = result['release']['MPRE0'], result['release']['MPRE1']
    assert positive['score'] > 0 > negative['score']
    assert positive['confidence'] == negative['confidence'] == .75
    assert positive == result['recording'][store.tracks.identity_key_for_video('0')]
    assert negative == result['recording'][store.tracks.identity_key_for_video('1')]
    artist = result['artist']['Solo']
    assert artist['confidence'] == pytest.approx(12 / 14 / 2)
    assert artist['score'] == 0 and artist['response_rates']['complete']['rate'] == .5
    assert artist['response_rates']['pause']['count'] == 0
    assert artist['response_rates']['late']['count'] == 6
    assert artist['response_rates']['late']['confidence'] == .75


def test_aging_uses_existing_windows_and_does_not_double_decay(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'v', 'Song', 'Solo', 'rock')
    for day in range(6):
        _listen(store, account, key, 'v', START + day * DAY)
    now = START + 5 * DAY + 300
    _complete(store, now)
    earned = listener_affinity.for_listener(store, account, now)['recording'][key]
    for model in (listener_appetite, listener_fatigue):
        fresh = model.for_listener(store, account, now)['recording'][key]
        older = model.for_listener(store, account, now + DAY)['recording'][key]
        assert 0 < older['confidence'] < fresh['confidence']
        assert older['reliability']['independent_days'] == fresh['reliability']['independent_days']
    horizon = rec_params.get_param(store, 'recent_horizon_days')
    fade = rec_params.get_param(store, 'permanent_fade_days')
    later = now + DAY * (horizon + fade)
    _complete(store, later)
    assert listener_affinity.for_listener(store, account, later)['recording'][key] == earned
    other = _track(store, 'other', 'Other', 'Band', 'jazz')
    _listen(store, account, other, 'other', later, end=None)
    _complete(store, later + 1)
    aged = listener_affinity.for_listener(store, account, later + 1)['recording'][key]
    assert aged['confidence'] == pytest.approx(earned['confidence'] / 2)
    assert aged['score'] == pytest.approx(earned['score'] / 2)


def test_settings_temper_estimates_but_leave_direct_judgments_and_counts_alone(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'v', 'Song', 'Solo', 'rock')
    _listen(store, account, key, 'v', START)
    store.tracks.record_item_ratings(account, {'v': 'DISLIKE'}, source='api', now=START + 200)
    now = START + 300
    _complete(store, now)
    models = (listener_appetite, listener_affinity, listener_familiarity, listener_fatigue)
    before = [model.for_listener(store, account, now)['recording'][key] for model in models]
    rec_params.set_param(store, 'confidence_days', 10)
    for model, old in zip(models, before):
        row = model.for_listener(store, account, now)['recording'][key]
        if model in (listener_appetite, listener_affinity):
            assert row['score'] == old['score'] == row['raw_score'] < 0
            assert row['reliability']['reasons'] == ['explicit']
        else:
            assert row['confidence'] < old['confidence']
            if model is listener_familiarity:
                assert row['plays'] == old['plays'] == 1
            else:
                assert 0 < row['score'] < old['score']
