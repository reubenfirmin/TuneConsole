from contextlib import closing

import pytest

from tests.conftest import seed_catalog_track
from tests.rec.test_permanent_taste import DAY, _complete
from yt_playlist.composition.store import Store
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE, PERMANENT_WORK
from yt_playlist.rec import listener_calibration as calibration, permanent_taste, rec_params
from yt_playlist.repos import radio_provenance


START = 80 * DAY + 3600


def _play(store, account, at, key, video, queue, outcome=None):
    store.history.record_play_event(account, key, video, at, playlist_ytm_id=queue, source_timezone='UTC')
    if outcome:
        kind, position = outcome
        store.player_events.record_player_event(account, kind, video, position, 180, queue, None, at + position)


def test_first_observations_and_conflicting_directions(store):
    empty = calibration.for_listener(store, 1, START)
    assert tuple(empty) == calibration.OUTCOMES
    assert all(r['baseline'] == .5 and r['confidence'] == 0 and r['fallback'] == 'unobserved'
               for r in empty.values())
    settings = rec_params.get_params(store, calibration.PARAMETERS)
    first = calibration.estimate(1, 1, 1, settings)
    burst = calibration.estimate(25, 25, 1, settings)
    assert first['baseline'] == .75 and first['fallback'] == 'one-sided'
    assert burst['confidence'] == first['confidence']
    mixed = calibration.estimate(1, 2, 2, settings)
    assert mixed['baseline'] == .5 and mixed['confidence'] == 0
    reinforced = calibration.estimate(11, 12, 12, settings)
    assert reinforced['coverage'] == .5 and reinforced['confidence'] > first['confidence']
    assert reinforced['fallback'] is None
    assert calibration.estimate(1, 12, 12, settings)['confidence'] == reinforced['confidence']


@pytest.mark.parametrize('queue,artists', [('PLmix', 1), ('OLAK5uy_album', 1), ('PLmine', 1), ('PLmine', 4)])
def test_same_personal_baseline_without_a_variety_target(store, queue, artists):
    account = store.accounts.upsert_account('main', None, True)
    if queue == 'PLmix':
        store.playlists.upsert_playlist(account, queue, 'Mix', 1, 'mix', START)
        store.playlists.mark_generated_playlist(queue)
    for i in range(4):
        artist = f'artist {i % artists}'
        key, video = f'song {i}|{artist}', f'v{i}'
        seed_catalog_track(store, key, f'Song {i}', artist, video_id=video)
        at = START + i * DAY
        _play(store, account, at, key, video, queue, ('ended', 180) if i else ('next', 15))
        _play(store, account, at + 600, key, video, queue, ('ended', 180))
    now = START + 4 * DAY
    _complete(store, now, 1)
    rates = calibration.for_listener(store, account, now)
    assert rates['complete']['count'] == rates['early']['days'] == 4
    assert rates['complete']['baseline'] == pytest.approx((3 + .5) / 5)
    assert rates['early']['baseline'] == pytest.approx((1 + .5) / 5)
    assert rates['late']['count'] == 4 and rates['late']['hits'] == 0
    assert all(rates[name]['count'] == 0 for name in ('like', 'skull', 'pause', 'return'))
    assert calibration.for_listener(store, account, now - 1)['complete']['count'] == 0
    rec_params.set_param(store, 'calibration_smoothing', 2.)
    rec_params.set_param(store, 'calibration_confidence_days', 4)
    _complete(store, now)
    changed = calibration.for_listener(store, account, now)['complete']
    assert changed['baseline'] == pytest.approx(4 / 6)
    assert changed['coverage'] == .5
    rec_params.reset_param(store, 'calibration_smoothing')
    rec_params.reset_param(store, 'calibration_confidence_days')
    _complete(store, now)
    assert calibration.for_listener(store, account, now) == rates


def test_late_telemetry_pause_marks_and_withdrawal_stay_with_one_account(store):
    account = store.accounts.upsert_account('one', None, True)
    other = store.accounts.upsert_account('two', None, False)
    key = 'song|artist'
    seed_catalog_track(store, key, 'Song', 'Artist', video_id='v')
    for listener in (account, other):
        _play(store, listener, START, key, 'v', 'PL')
    store.player_events.record_player_event(account, 'state', 'v', 10, 180, 'PL', {'paused': True}, START + 10)
    store.player_events.record_player_event(account, 'state', 'v', 10, 180, 'PL', {'paused': False}, START + 20)
    store.player_events.record_player_event(account, 'next', 'v', 135, 180, 'PL', None, START + 145)
    store.tracks.record_item_ratings(account, {'v': 'LIKE'}, source='api', now=START + 30)
    def read(offset):
        _complete(store, START + offset, 1)
        return calibration.for_listener(store, account, START + offset)
    assert all(r['count'] == 0 for r in read(5).values())
    during = read(35)
    assert during['pause']['hits'] == during['like']['hits'] == 1
    assert during['complete']['count'] == 0
    after = read(146)
    assert after['late']['hits'] == 1
    assert after['early']['hits'] == after['complete']['hits'] == 0
    assert all(r['count'] == 0 for r in calibration.for_listener(store, other, START + 146).values())
    store.tracks.record_item_ratings(account, {'v': 'DISLIKE'}, source='api', now=START + 150)
    changed = read(151)
    assert changed['skull']['hits'] == 1 and changed['like']['hits'] == 0
    store.tracks.record_item_ratings(account, {'v': 'INDIFFERENT'}, source='api', now=START + 155)
    assert read(156)['skull']['count'] == 0


def test_new_pause_and_ending_update_current_without_replaying_history(store):
    account = store.accounts.upsert_account('main', None, True)
    key = 'song|artist'
    seed_catalog_track(store, key, 'Song', 'Artist', video_id='v')
    _play(store, account, START, key, 'v', 'PL')
    _complete(store, START + 1)
    for kind, offset, position, details, response in [('state', 12, 12, {'paused': True}, 'pause'),
                                                      ('state', 20, 12, {'paused': False}, 'pause'),
                                                      ('ended', 188, 180, None, 'complete')]:
        store.player_events.record_player_event(account, kind, 'v', position, 180, 'PL', details, START + offset)
        now = START + offset + 1
        assert not permanent_taste.prepare(store, now, page_size=1)
        assert calibration.for_listener(store, account, now)[response]['hits'] == 1


def test_replay_folds_closed_days_and_reconciles_the_live_boundary(store):
    account = store.accounts.upsert_account('main', None, True)
    key = 'song|artist'
    seed_catalog_track(store, key, 'Song', 'Artist', video_id='v')
    since = START + 21 * DAY
    now = since + rec_params.get_param(store, 'recent_horizon_days') * DAY
    for offset in (-21 * DAY, -14 * DAY, -6 * DAY, -300, 300, 2 * DAY):
        _play(store, account, since + offset, key, 'v', 'PL', ('ended', 180))
    assert permanent_taste.prepare(store, now, page_size=3)
    work = store.rec_proposals.get_proposals(PERMANENT_WORK)
    history = work['calibration_history']
    assert history['counts'][str(account)]['return'][:2] == [1, 1]
    assert len(history['pending']) == 2
    rates = _complete(store, now, 1)['calibration']['listeners'][str(account)]
    assert rates['complete']['count'] == 5
    assert rates['complete']['layers']['permanent'] == 4
    assert rates['return']['hits'] == 3
    store.rec_proposals.put_proposals(PERMANENT_SURFACE, {}, now)
    assert _complete(store, now, 30)['calibration']['listeners'][str(account)] == rates


def test_return_dates_mature_and_handoffs_survive_restart(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    key = 'song|artist'
    seed_catalog_track(store, key, 'Song', 'Artist', video_id='v')
    for at in (START, START + 600, START + 7 * DAY):
        _play(store, account, at, key, 'v', 'OLAK5uy_album', ('ended', 180))
    def read(now):
        result = _complete(store, now, 1)
        return result['calibration']['listeners'][str(account)]
    for at, layer in ((START + 200, 'now'), (START + 3600, 'today'), (START + DAY, 'recent')):
        counts = read(at)['complete']
        assert counts['layers'][layer] == counts['count'] == sum(counts['layers'].values()) == 1
    assert read(START + 7 * DAY + 180)['return']['count'] == 0
    mature = read(START + 8 * DAY)['return']
    assert mature['count'] == mature['hits'] == 1
    now = START + 60 * DAY
    later = read(now)
    assert later['return']['count'] == later['complete']['layers']['permanent'] == 2
    assert later['return']['hits'] == 1
    store.rec_proposals.put_proposals(PERMANENT_SURFACE, {}, now)
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        _complete(reopened, now, 1)
        assert calibration.for_listener(reopened, account, now) == later


def test_on_air_and_out_of_scope_generated_observations_do_not_enter_rates(store):
    account = store.accounts.upsert_account('one', None, True)
    seed_catalog_track(store, 'song|artist', 'Song', 'Artist', video_id='v')
    store.tracks.upsert_track('outside', 'Outside', 'Artist', library=False)
    for queue in ('PLradio', 'PLmix'):
        store.playlists.upsert_playlist(account, queue, queue, 1, 'hash', START)
        store.playlists.mark_generated_playlist(queue)
    with store._lock, store.conn:
        radio_provenance.remember(store.conn, 'PLradio', account)
    _play(store, account, START, 'song|artist', 'v', 'PLradio', ('ended', 180))
    _play(store, account, START + 300, 'outside|artist', 'outside', 'PLmix', ('ended', 180))
    rows = store.history.listening_window_plays(START, START + 500)
    assert [bool(r['in_scope']) for r in rows] == [True, False]
    before = _complete(store, START + 500)
    assert not before['calibration']['listeners']
    assert not before['affinity']['subjects']
    store.tracks.upsert_track('outside', 'Outside', 'Artist', library=True)
    after = _complete(store, START + 501)
    assert set(after['affinity']['subjects']) == {f'{account}:recording:outside|artist', f'{account}:artist:Artist'}
    added = after['calibration']['listeners'][str(account)]
    assert added['complete']['hits'] == added['complete']['count'] == 1
