"""Current appetite follows the listening clock, without promoting a busy session."""
from contextlib import closing

import pytest

from tests.rec.test_listener_affinity import START, _listen
from tests.rec.test_permanent_taste import DAY, _complete, _track
from tests.rec.test_shared_choice_attribution import drain
from yt_playlist.composition.store import Store
from yt_playlist.core.rec_model_policy import SESSION_IDLE_S
from yt_playlist.rec import (choice_evidence, layers, listener_affinity, listener_appetite,
                             permanent_taste, rec_params, search_choices)
from yt_playlist.repos import radio_provenance


def test_guest_burst_hands_off_once_and_expires_without_worker_ticks(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'guest', 'Song', 'Guest', 'folk')
    rec_params.set_param(store, 'recent_horizon_days', 7)
    for i in range(5):
        at = START + i * 300
        _listen(store, account, key, 'guest', at, end=None)
        store.player_events.record_player_event(account, 'ended', 'guest', 180, 180, 'PL',
                                                '{"outputEnded":true}', at + 180)
    now = START + 1500
    _complete(store, now, 1)

    def guest(at):
        return listener_appetite.for_listener(store, account, at)['artist']['Guest']

    active = guest(now)
    assert len(active['evidence']) == 5
    assert {e['layer'] for e in active['evidence']} == {'now'}
    assert not listener_affinity.for_listener(store, account, now)['artist']['Guest']['score']
    today = guest(now + SESSION_IDLE_S)
    recent = guest(now + DAY)
    assert 0 < recent['score'] < today['score'] < active['score']
    assert [e['layer'] for e in today['evidence']] == ['today']
    assert [e['layer'] for e in recent['evidence']] == ['recent']
    assert recent['refresh_at'] == recent['evidence'][0]['expires_at'] == START + 1200 + 7 * DAY
    assert not listener_appetite.for_listener(store, account, recent['refresh_at'])['artist']
    assert not listener_appetite.for_listener(store, account, now - 1)['artist']


def test_current_rejection_overrides_prior_listening_only_for_that_recording(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'one', 'One', 'Guest', 'folk')
    for day in range(7):
        _listen(store, account, key, 'one', START + day * DAY)
    now = START + 6 * DAY + 200
    store.tracks.record_item_ratings(account, {'one': 'DISLIKE'}, source='api', now=now)
    _complete(store, now)
    for at in (now, now + SESSION_IDLE_S):
        result = listener_appetite.for_listener(store, account, at)
        assert result['recording'][key]['score'] < 0
        assert [e['source'] for e in result['recording'][key]['evidence']] == ['DISLIKE']
        assert result['artist']['Guest']['score'] > 0


def test_single_request_reversal_clear_and_scoped_priority(store):
    account = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', None, False)
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    _listen(store, account, key, 'song', START)
    session = layers.PlaybackSession(account, START, START)

    def steer(direction, at):
        store.player_events.record_steering('artist:Solo', 'taste_genres', direction, at, session)
        _complete(store, at)
        return listener_appetite.for_listener(store, account, at)['artist']['Solo']

    less = steer(-1, START + 190)
    assert less['score'] < 0 and len(less['evidence']) == 1
    assert less['evidence'][0]['source'] == 'taste_genres'
    now = START + 200
    assert steer(1, now)['score'] > 0
    store.player_events.record_recommendation_vote('artist:Solo', 'playlist_artist', -1, now + 1,
                                                   account, START, playlist='PLmine')
    _complete(store, now + 1)
    local = listener_appetite.for_listener(store, account, now + 1, playlist='PLmine')['artist']['Solo']
    assert local['score'] < 0
    assert listener_appetite.for_listener(store, account, now + 1, playlist='PLother')['artist']['Solo']['score'] > 0
    assert not listener_appetite.for_listener(store, other, now + 1, playlist='PLmine')['artist']
    assert steer(0, now + 2)['evidence'][0]['source'] == 'complete'
    expired = listener_appetite.for_listener(store, account, local['refresh_at'], playlist='PLmine')
    assert expired['artist']['Solo']['score'] > 0
    assert expired['artist']['Solo']['evidence'][0]['layer'] == 'today'


def test_preplay_steering_attaches_only_to_first_session(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'one', 'One', 'Guest', 'folk')
    store.player_events.record_steering('artist:Guest', 'taste_genres', -1, START, None)
    _listen(store, account, key, 'one', START + 60)
    _complete(store, START + 300)
    first = listener_appetite.for_listener(store, account, START + 300)
    assert first['artist']['Guest']['score'] < 0
    assert first['recording'][key]['score'] > 0
    later = START + 2 * SESSION_IDLE_S
    _listen(store, account, key, 'one', later)
    _complete(store, later + 190)
    second = listener_appetite.for_listener(store, account, later + 190)
    assert second['artist']['Guest']['score'] > 0
    assert [e['at'] for e in second['artist']['Guest']['evidence']] == [later]


def test_song_request_waits_for_confirmation_and_never_credits_the_artist(store):
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    rid = store.tracks.recording_for_source('song')
    oid = search_choices.choose(store, rid, 'one', START)
    search_choices.played(store, oid, dict(recordingId=rid, videoId='song'), START + 10)
    drain(store)
    choice_evidence.compile_report(store, START + 10)
    _complete(store, START + 5)
    assert not any(listener_appetite.for_listener(store, None, START + 5).values())
    _complete(store, START + 10)
    result = listener_appetite.for_listener(store, None, START + 10)
    assert [e['source'] for e in result['recording'][key]['evidence']] == ['request']
    assert not result['artist'] and not result['release']


def test_exploration_returns_calibration_and_active_settings(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'blue', 'Blue', 'Second', 'jazz')
    store.playlists.upsert_playlist(account, 'PLmix', 'Mix', 1, '', START)
    store.playlists.mark_generated_playlist('PLmix')
    for i in range(3):
        _listen(store, account, key, 'blue', START + i * DAY, 'PLmix')
    now = START + 3 * DAY
    published = _complete(store, now, 1)
    heard = listener_appetite.for_listener(store, account, now)['recording'][key]
    assert len(heard['evidence']) == 3
    assert all(e['layer'] == 'recent' for e in heard['evidence'])
    rates = published['calibration']['listeners'][str(account)]['complete']
    params = rec_params.get_params(store, listener_appetite.PARAMETERS)
    contribution = (params['play_transient_w'] * params['permanent_generated']
                    * (1 - rates['baseline'] * rates['coverage']) * 2 ** (-1 / params['play_halflife_d']))
    assert heard['evidence'][-1]['contribution'] == pytest.approx(contribution)
    assert 0 < listener_appetite.for_listener(store, account, now + DAY)['recording'][key]['score'] < heard['score']
    assert not listener_affinity.for_listener(store, account, now)['recording'][key]['earned']
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        assert listener_appetite.for_listener(reopened, account, now)['recording'][key] == heard
        rec_params.set_param(reopened, 'play_halflife_d', .5)
        assert listener_appetite.for_listener(reopened, account, now)['recording'][key]['score'] < heard['score']
        rec_params.set_param(reopened, 'play_transient_w', 0)
        assert not listener_appetite.for_listener(reopened, account, now)['recording']


def test_release_request_owns_its_day_and_withdrawal_restores_only_actual_listening(store):
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('song', 'Song', 'Solo', album='Album', album_browse_id='MPREtest')
    key = store.tracks.identity_key_for_video('song')
    option = dict(id='MPREtest', tracks=[dict(key=key, video_id='song')])
    oid = choice_evidence.issue(store, 'albums', [option], START, context={}, opportunity_id='album')
    choice_evidence.respond(store, oid, 'choice', START + 1, option_id=option['id'],
                            action_id='choose', details={'account_id': account})
    choice_evidence.respond(store, oid, 'start', START + 2, option_id=option['id'],
                            details={'video_id': 'song', 'account_id': account})
    _listen(store, account, key, 'song', START + 2, 'OLAK5uy_album')
    drain(store)
    now = START + 200
    choice_evidence.compile_report(store, now)
    _complete(store, now)
    current = listener_appetite.for_listener(store, account, now)
    assert [e['source'] for e in current['release']['MPREtest']['evidence']] == ['request']
    assert current['release']['MPREtest']['evidence'][0]['layer'] == 'now'
    assert [e['source'] for e in current['recording'][key]['evidence']] == ['complete']
    assert [e['source'] for e in current['artist']['Solo']['evidence']] == ['complete']
    choice_evidence.respond(store, oid, 'withdraw', now + 1, details={'action_id': 'choose'})
    drain(store)
    choice_evidence.compile_report(store, now + 2)
    _complete(store, now + 2)
    release = listener_appetite.for_listener(store, account, now + 2)['release']['MPREtest']
    assert [e['source'] for e in release['evidence']] == ['complete']


def test_generated_exit_rating_reversal_and_withdrawal_during_catchup(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    store.playlists.upsert_playlist(account, 'PLmix', 'Mix', 1, '', START)
    store.playlists.mark_generated_playlist('PLmix')
    for i in range(5):
        _listen(store, account, key, 'song', START - (50 + i) * DAY)
    _listen(store, account, key, 'song', START, 'PLmix', end='next')
    for i, (status, source, sign) in enumerate([(None, 'early', -1), ('LIKE', 'LIKE', 1),
                                               ('DISLIKE', 'DISLIKE', -1), ('INDIFFERENT', 'early', -1)]):
        now = START + 100 + i
        if status:
            store.tracks.record_item_ratings(account, {'song': status}, source='api', now=now)
        assert permanent_taste.prepare(store, now, page_size=1)
        result = listener_appetite.for_listener(store, account, now)
        assert sign * result['recording'][key]['score'] > 0
        assert [e['source'] for e in result['recording'][key]['evidence']] == [source]
        assert not result['artist']
    _complete(store, now, 1)
    assert listener_appetite.for_listener(store, account, now)['recording'][key]['score'] < 0


def test_radio_with_rounded_takeout_alternate_never_supplies_appetite(store):
    account = store.accounts.upsert_account('main', None, True)
    original = dict(video_id='requested', title='Song', artist='Artist', duration=180)
    store.tracks.upsert_track('requested', 'Song', 'Artist', '', 180)
    store.tracks.upsert_track('playing', 'Song', 'Artist', '', 180)
    store.tracks.remember_playback_source(original, dict(original, video_id='playing'),
        evidence={'playlist': 'PLradio', 'set_video_id': 'occurrence'}, now=START)
    key = store.tracks.identity_key_for_video('requested')
    assert key == store.tracks.identity_key_for_video('playing')
    store.playlists.upsert_playlist(account, 'PLradio', 'Radio', 1, '', START)
    store.playlists.mark_generated_playlist('PLradio')
    with store._lock, store.conn:
        radio_provenance.remember(store.conn, 'PLradio', account)
    for day in range(6):
        at = START + day * DAY
        _listen(store, account, key, 'playing', at + .48, 'PLradio')
    for _ in range(2):
        store.history.import_listening_events(account, [(key, 'requested', START + i * DAY) for i in range(6)],
                                              source_timezone='UTC')
    now = START + 5 * DAY + 200
    _complete(store, now, 2)
    assert not any(listener_appetite.for_listener(store, account, now).values())
    assert not any(listener_affinity.for_listener(store, account, now).values())
