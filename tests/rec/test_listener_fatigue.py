"""Repeat pressure comes from measured listening in the three temporary layers."""
from contextlib import closing

import pytest

from tests.rec.test_listener_affinity import START, _listen
from tests.rec.test_permanent_taste import DAY, _complete, _track
from tests.rec.test_shared_choice_attribution import drain
from yt_playlist.composition.store import Store
from yt_playlist.core.rec_model_policy import SESSION_IDLE_S
from yt_playlist.rec import (choice_evidence, listener_affinity, listener_fatigue,
                             permanent_taste, rec_params, search_choices)
from yt_playlist.repos import radio_provenance


def test_repeat_hands_off_to_today_and_recent_then_rests_without_losing_affinity(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'one', 'One', 'Solo', 'rock')
    rec_params.set_param(store, 'recent_horizon_days', 7)
    for day in range(1, 7):
        _listen(store, account, key, 'one', START - day * DAY)
    for offset in (0, 300, 600):
        at = START + offset
        _listen(store, account, key, 'one', at, end=None)
        store.player_events.record_player_event(account, 'ended', 'one', 180, 180, 'PL',
                                                '{"outputEnded":true}', at + 180)
    now = START + 800
    _complete(store, now, 1)
    affinity = listener_affinity.for_listener(store, account, now)['recording'][key]
    assert affinity['earned'] and affinity['score'] > 0

    def fatigue(at):
        return listener_fatigue.for_listener(store, account, at)['recording'].get(key)

    active = fatigue(now)
    assert [e['layer'] for e in active['evidence']] == ['now'] * 3 + ['recent'] * 6
    assert all(e['intervening'] == 0 for e in active['evidence'])
    today = fatigue(now + SESSION_IDLE_S)
    assert [e['layer'] for e in today['evidence']] == ['today'] + ['recent'] * 6
    later = fatigue(now + DAY)
    assert all(e['layer'] == 'recent' for e in later['evidence'])
    assert 0 < later['score'] < today['score'] < active['score'] < 1
    end = START + 600 + 7 * DAY
    assert fatigue(end - 1)['refresh_at'] == end
    assert fatigue(end) is None and fatigue(now - 1) is None
    _complete(store, end, 1)
    assert fatigue(end) is None
    assert listener_affinity.for_listener(store, account, end)['recording'][key]['score'] == affinity['score']


@pytest.mark.parametrize('same_artist', [True, False])
def test_intervening_plays_give_only_the_matching_subject_a_rest(file_backed_store, same_artist):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', None, False)
    for i in range(7):
        artist = 'Solo' if not i or same_artist else f'Artist {i}'
        release = 'MPREone' if i < 3 else 'MPREtwo'
        store.tracks.upsert_track(str(i), f'Song {i}', artist, album=release, album_browse_id=release)
        key = store.tracks.identity_key_for_video(str(i))
        _listen(store, account, key, str(i), START + i * 240, 'OLAK5uy_' + release)
    now = START + 7 * 240
    first = store.tracks.identity_key_for_video('0')
    _complete(store, now, 1)
    before = listener_fatigue.for_listener(store, account, now)
    assert not any(listener_fatigue.for_listener(store, other, now).values())
    song, = before['recording'][first]['evidence']
    assert song['intervening'] == 6 and song['age_s'] == now - START
    assert before['artist']['Solo']['evidence'][-1]['intervening'] == (0 if same_artist else 6)
    assert [e['intervening'] for e in before['release']['MPREone']['evidence']] == [4, 4, 4]
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        assert listener_fatigue.for_listener(reopened, account, now) == before
        rec_params.set_param(reopened, 'fatigue_half_plays', 3)
        shorter = listener_fatigue.for_listener(reopened, account, now)
        assert shorter['recording'][first]['evidence'][0]['contribution'] == pytest.approx(
            song['contribution'] / 2)
        if same_artist:
            assert shorter['artist']['Solo'] == before['artist']['Solo']


def test_generated_retries_bounces_unknowns_and_on_air_supply_no_extra_exposure(store):
    account = store.accounts.upsert_account('main', None, True)
    for queue in ('PLmix', 'PLradio'):
        store.playlists.upsert_playlist(account, queue, queue, 1, '', START)
        store.playlists.mark_generated_playlist(queue)
    with store._lock, store.conn:
        radio_provenance.remember(store.conn, 'PLradio', account)
    keys = [_track(store, str(i), f'Song {i}', 'Solo', 'rock') for i in range(4)]
    _listen(store, account, keys[0], '0', START, 'PLmix', end=None)
    assert not store.history.record_play_event(account, keys[0], '0', START + 10, playlist_ytm_id='PLmix')
    store.player_events.record_player_event(account, 'ended', '0', 180, 180, 'PLmix', None, START + 180)
    _listen(store, account, keys[1], '1', START + 200, 'PLmix', end=None)
    store.player_events.record_player_event(account, 'next', '1', 1, 180, 'PLmix', None, START + 201)
    _listen(store, account, keys[2], '2', START + 220, 'PLmix', end=None)
    _listen(store, account, keys[3], '3', START + 500, 'PLradio')
    now = START + 700
    _complete(store, now)
    result = listener_fatigue.for_listener(store, account, now)
    assert set(result['recording']) == {keys[0]}
    event, = result['artist']['Solo']['evidence']
    assert (event['origin'], event['outcome'], event['intervening']) == ('generated', 'completion', 0)


def test_requested_replay_relaxes_only_its_target_and_withdrawal_restores_repeats(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    rid = store.tracks.recording_for_source('song')
    _listen(store, account, key, 'song', START, end=None)
    store.player_events.record_player_event(account, 'ended', 'song', 180, 180, 'PL',
                                            '{"outputEnded":true}', START + 180)
    oid = choice_evidence.issue(store, 'search', [dict(id=str(rid), recording_id=rid)], START + 250, context={})
    details = dict(recording_id=rid, account_id=account)
    choice_evidence.respond(store, oid, 'choice', START + 260, option_id=str(rid),
                            action_id='choose', details=details)
    choice_evidence.respond(store, oid, 'start', START + 300, option_id=str(rid),
                            details=dict(details, video_id='song', choice_action_id='choose'))
    _listen(store, account, key, 'song', START + 300)
    drain(store)
    now = START + 500
    choice_evidence.compile_report(store, now)
    _complete(store, now)
    selected = listener_fatigue.for_listener(store, account, now)
    event, = selected['recording'][key]['evidence']
    assert event['request'] == 'choose'
    assert len(selected['artist']['Solo']['evidence']) == 2
    choice_evidence.respond(store, oid, 'withdraw', now + 1, details={'action_id': 'choose'})
    drain(store)
    choice_evidence.compile_report(store, now + 2)
    _complete(store, now + 2)
    ordinary = listener_fatigue.for_listener(store, account, now + 2)['recording'][key]
    assert ordinary['score'] > selected['recording'][key]['score']
    assert [e['request'] for e in ordinary['evidence']] == [None, None]


def test_device_search_acknowledgement_needs_a_unique_matching_start(store):
    account = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', None, False)
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    rid = store.tracks.recording_for_source('song')
    oid = search_choices.choose(store, rid, 'click', START)
    _listen(store, account, key, 'song', START + 1)
    search_choices.played(store, oid, dict(recordingId=rid, videoId='song'), START + 1.5)
    drain(store)
    now = START + 200
    choice_evidence.compile_report(store, now)
    _complete(store, now)
    event, = listener_fatigue.for_listener(store, account, now)['recording'][key]['evidence']
    assert event['request'] == oid + ':choice'
    _listen(store, other, key, 'song', START + 2)
    _complete(store, now + 1)
    for owner in (account, other):
        event, = listener_fatigue.for_listener(store, owner, now + 1)['recording'][key]['evidence']
        assert event['request'] is None


def test_skip_is_calibrated_temporary_and_recording_only_during_history_catchup(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'one', 'One', 'Solo', 'rock')
    for i in range(5):
        _listen(store, account, key, 'one', START - (50 + i) * DAY)
    _listen(store, account, key, 'one', START, end='next')
    now = START + 20
    assert permanent_taste.prepare(store, now, page_size=1)
    result = listener_fatigue.for_listener(store, account, now)
    assert not result['artist'] and not result['release']
    event, = result['recording'][key]['evidence']
    assert event['outcome'] == 'skip'
    _complete(store, now, 1)
    active = listener_fatigue.for_listener(store, account, now)['recording'][key]
    rec_params.set_param(store, 'skip_transient_w', 0)
    assert listener_fatigue.for_listener(store, account, now)['recording'][key]['score'] < active['score']
    assert not listener_fatigue.for_listener(store, account, now + 31 * DAY)['recording']


def test_active_session_crosses_midnight_then_rest_uses_the_original_day(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    midnight = 81 * DAY
    _listen(store, account, key, 'song', midnight - 200)
    _complete(store, midnight)
    result = listener_fatigue.for_listener(store, account, midnight)['recording'][key]
    event, = result['evidence']
    assert event['layer'] == 'now'
    after = listener_fatigue.for_listener(store, account, result['refresh_at'])['recording'][key]
    prior, = after['evidence']
    assert prior['layer'] == 'recent' and prior['day'] == event['day']
    assert prior['expires_at'] == event['expires_at']
    assert after['score'] < result['score']


def test_late_next_replaces_unknown_once_and_a_corrected_bounce_removes_it(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    store.history.record_play_event(account, key, 'song', START, playlist_ytm_id='PL',
                                    source_timezone='UTC', browser_listen_id='capture')
    _complete(store, START + 1)
    assert not any(listener_fatigue.for_listener(store, account, START + 1).values())
    store.player_events.record_player_event(account, 'next', 'song', 120, 180, 'PL', None, START + 120)
    _complete(store, START + 121)
    event, = listener_fatigue.for_listener(store, account, START + 121)['recording'][key]['evidence']
    assert event['outcome'] == 'late_next'
    assert store.history.record_browser_duration(account, 'song', 'capture', 1, audible=True)
    _complete(store, START + 122)
    assert not any(listener_fatigue.for_listener(store, account, START + 122).values())
