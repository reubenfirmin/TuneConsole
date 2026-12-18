from contextlib import closing

import pytest

from tests.rec.test_permanent_taste import DAY, _complete, _track
from tests.rec.test_shared_choice_attribution import drain
from yt_playlist.composition.store import Store
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE, PERMANENT_WORK
from yt_playlist.rec import (album_feedback, choice_evidence, layers, listener_affinity, permanent_taste,
                              rec_params, search_choices)


START = 80 * DAY + 3600


def _listen(store, account, key, video, at, queue='PL', *, end='ended'):
    store.history.record_play_event(account, key, video, at, playlist_ytm_id=queue, source_timezone='UTC')
    if end:
        seconds = 180 if end == 'ended' else 15
        store.player_events.record_player_event(account, end, video, seconds, 180, queue, None, at + seconds)


def _affinity(store, account, now, page=8):
    _complete(store, now, page)
    return listener_affinity.for_listener(store, account, now)


def test_one_artist_and_independent_interests_never_imply_a_song_rating(store):
    account = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', None, False)
    keys = [_track(store, str(i), f'Song {i}', 'Solo', 'rock') for i in range(7)]
    second = _track(store, 'blue', 'Blue', 'Second', 'jazz')
    for i in range(6):
        _listen(store, account, keys[i], str(i), START + i * DAY)
    now = START + 6 * DAY
    first = _affinity(store, account, now)
    assert set(first['artist']) == {'Solo'}
    assert first['artist']['Solo']['score'] > 0
    assert keys[-1] not in first['recording']
    assert not any(song['score'] for song in first['recording'].values())
    assert not listener_affinity.for_listener(store, other, now)['artist']
    assert not listener_affinity.for_listener(store, account, now - 1)['artist']
    for i in range(6):
        _listen(store, account, second, 'blue', now + i * DAY)
    both = _affinity(store, account, now + 6 * DAY)
    assert all(both['artist'][name]['score'] > 0 for name in ('Solo', 'Second'))
    assert both['recording'][second]['score'] > 0


@pytest.mark.parametrize('queue,days', [('PLmix', 12), ('OLAK5uy_album', 6), ('PLmine', 6)])
def test_repeated_days_qualify_and_playlist_membership_cannot_move_affinity(store, queue, days):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    mix = store.playlists.upsert_playlist(account, 'PLmix', 'Mix', 1, '', START)
    store.playlists.mark_generated_playlist('PLmix')
    for day in range(days):
        _listen(store, account, key, 'song', START + day * DAY, queue)
    now = START + days * DAY
    first = _affinity(store, account, now, page=1)
    vote = first['recording'][key]
    assert vote['earned'] and vote['score'] > 0 and vote['days'] == days
    assert {r['layer'] for r in vote['evidence']} == {'permanent'}
    assert all(r['source'] == 'complete' for r in vote['evidence'])
    # Move the song into and out of generated-only membership without a listen.
    track = store.tracks.track_ids_for_videos(['song'])['song']
    store.playlists.set_playlist_tracks(mix, [track])
    assert _affinity(store, account, now) == first
    own = store.playlists.upsert_playlist(account, 'PLown', 'Own', 1, '', now)
    store.playlists.set_playlist_tracks(own, [track])
    assert _affinity(store, account, now) == first
    store.playlists.set_playlist_tracks(own, [])
    assert _affinity(store, account, now) == first


def test_burst_stays_temporary_and_opposing_generated_exits_reverse_support(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    store.playlists.upsert_playlist(account, 'PLmix', 'Mix', 1, '', START)
    store.playlists.mark_generated_playlist('PLmix')
    for i in range(10):
        _listen(store, account, key, 'song', START + 300 * i)
    for offset, layer in ((3000, 'now'), (8000, 'today'), (DAY, 'recent')):
        subject = _affinity(store, account, START + offset)['recording'][key]
        assert subject['score'] == 0 and subject['days'] == 1
        assert [e['layer'] for e in subject['evidence']] == [layer]
    for day in range(1, 8):
        _listen(store, account, key, 'song', START + day * DAY + 30)
    initial = _affinity(store, account, START + 8 * DAY)['recording'][key]
    assert initial['score'] > 0
    for day in range(8, 23):
        _listen(store, account, key, 'song', START + day * DAY + 30, 'PLmix', end='next')
    mixed = _affinity(store, account, START + 9 * DAY)['recording'][key]
    assert mixed['opposing_days'] == 1 and mixed['score'] < initial['score']
    rejected = _affinity(store, account, START + 23 * DAY)['recording'][key]
    assert rejected['score'] < 0
    assert sum(e['source'] == 'early' for e in rejected['evidence']) == 15
    assert all(e['direction'] < 0 for e in rejected['evidence'] if e['source'] == 'early')


def test_signed_marks_reverse_and_withdraw_even_during_replay(store):
    account = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', None, False)
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    for i in range(4):
        _listen(store, account, key, 'song', START + i * DAY)
    for day, (status, sign) in enumerate([('LIKE', 1), ('DISLIKE', -1), ('INDIFFERENT', 0)], 5):
        now = START + day * DAY
        store.tracks.record_item_ratings(account, {'song': status}, source='api', now=now)
        permanent_taste.prepare(store, now + 1, page_size=1)
        subject = listener_affinity.for_listener(store, account, now + 1)['recording'][key]
        assert (subject['score'] > 0) - (subject['score'] < 0) == sign
        assert ('direct' in subject) == bool(sign)
        assert _affinity(store, account, now + 1, 1)['recording'][key] == subject
        assert not listener_affinity.for_listener(store, other, now + 1)['recording']


def test_future_change_does_not_hide_the_active_mark_at_cutoff(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    store.tracks.record_item_ratings(account, {'song': 'LIKE'}, source='api', now=START)
    store.tracks.record_item_ratings(account, {'song': 'DISLIKE'}, source='api', now=START + DAY)
    assert _affinity(store, account, START + 1)['recording'][key]['score'] > 0
    assert _affinity(store, account, START + DAY)['recording'][key]['score'] < 0


def test_silence_and_other_accounts_never_age_an_earned_interest(store):
    account = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', None, False)
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    for i in range(6):
        _listen(store, account, key, 'song', START + i * DAY)
    first = _affinity(store, account, START + 6 * DAY)['recording'][key]
    horizon = rec_params.get_param(store, 'recent_horizon_days')
    for days in (horizon + 1, horizon + 3, 4 * horizon):
        now = START + days * DAY
        _listen(store, other, key, 'song', now)
        assert _affinity(store, account, now + 200)['recording'][key] == first
    new_key = _track(store, 'other', 'Other', 'Second', 'blues')
    _listen(store, account, new_key, 'other', now + DAY, end=None)
    assert _affinity(store, account, now + DAY + 1)['recording'][key]['score'] < first['score']


def test_replay_finishing_does_not_replace_new_live_days(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    for i in range(6):
        _listen(store, account, key, 'song', START + i * DAY)
    cutoff = START + 6 * DAY
    assert permanent_taste.prepare(store, cutoff, page_size=1)
    _listen(store, account, key, 'song', cutoff + 60)
    for _ in range(10):
        permanent_taste.prepare(store, cutoff + 300, page_size=1)
        assert listener_affinity.for_listener(store, account, cutoff + 300)['recording'][key]['days'] == 7
        if not store.rec_proposals.get_proposals(PERMANENT_WORK):
            return
    pytest.fail('Replay never finished')


def test_only_deliberate_unscoped_artist_commands_change_standing(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    for day in range(3):
        at = START + day * DAY
        store.player_events.record_recommendation_vote('artist:Solo', 'playlist_artist', -1, at,
                                                       account, at, playlist='PLmine')
        store.player_events.record_sound_feedback([key], 'playlist_sound', 1, at, account, at)
    assert not _affinity(store, account, START + 3 * DAY)['artist']
    for day in range(3, 6):
        at = START + day * DAY
        session = layers.PlaybackSession(account, at, at) if day != 4 else None
        store.player_events.record_steering('artist:Solo', 'taste_genres', -1, at, session)
        if session is None:
            # Steering just before playback follows the account that actually started.
            _listen(store, account, key, 'song', at + 10)
    assert _affinity(store, account, START + 6 * DAY)['artist']['Solo']['score'] < 0


def test_release_choice_return_save_and_withdrawal_are_release_only(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    album = dict(browse='MPREtest', title='An album', artist='Solo')
    store.collection.add_saved_album(album, account_id=account)
    first = _affinity(store, account, START)
    assert first['release']['MPREtest']['score'] > 0
    assert not first['recording'] and not first['artist']
    store.collection.remove_saved_album('MPREtest', account_id=account)
    assert not _affinity(store, account, START + 1)['release']
    option = dict(id='MPREtest', tracks=[dict(key=key, video_id='song')])
    for day in range(3):
        at = START + day * DAY + 10
        oid = choice_evidence.issue(store, 'albums', [option], at, context={}, opportunity_id=f'album-{day}')
        choice_evidence.respond(store, oid, 'choice', at + 1, option_id=option['id'],
                                action_id=f'choose-{day}', details={'account_id': account})
        choice_evidence.respond(store, oid, 'start', at + 2, option_id=option['id'],
                                details={'video_id': 'song', 'account_id': account})
    drain(store)
    now = START + 3 * DAY
    choice_evidence.compile_report(store, now)
    result = _affinity(store, account, now)
    assert result['release']['MPREtest']['score'] > 0
    assert not result['recording'] and not result['artist']
    choice_evidence.respond(store, oid, 'withdraw', now + 1, details={'action_id': 'choose-2'})
    drain(store)
    choice_evidence.compile_report(store, now + 2)
    assert _affinity(store, account, now + 2)['release']['MPREtest']['score'] == 0


def test_saved_album_feedback_uses_existing_controls_and_clears_independently(store):
    account = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', None, False)
    album = dict(browse='MPREtest', title='An album', artist='Solo')
    store.collection.add_saved_album(album, account_id=account)
    saved = _affinity(store, account, START)
    for i, kind in enumerate(('more', 'reject', 'known', 'clear'), 1):
        album_feedback.set_feedback(store, 'MPREtest', kind, START + i, account_id=account)
        changed = _affinity(store, account, START + i)
        if kind == 'more':
            assert changed['release']['MPREtest']['score'] > saved['release']['MPREtest']['score']
        elif kind == 'reject':
            assert changed['release']['MPREtest']['score'] < 0
        else:
            assert changed == saved
        assert not changed['artist'] and not changed['recording']
        assert not listener_affinity.for_listener(store, other, START + i)['release']
    rec_params.set_param(store, 'album_saved_weight', 0)
    assert _affinity(store, account, START + 5)['release']['MPREtest']['score'] == 0


def test_album_listening_uses_the_release_only_in_album_context(store):
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('song', 'Song', 'Solo', album='Album', album_browse_id='MPREtest')
    key = store.tracks.identity_key_for_video('song')
    for i in range(6):
        _listen(store, account, key, 'song', START + i * DAY)
    assert not _affinity(store, account, START + 6 * DAY)['release']
    for i in range(6, 12):
        _listen(store, account, key, 'song', START + i * DAY, 'OLAK5uy_album')
    release = _affinity(store, account, START + 12 * DAY)['release']['MPREtest']
    assert release['days'] == 6 and release['score'] > 0
    assert all(event['origin'] == 'album' for event in release['evidence'])


def test_confirmed_song_requests_survive_restart_and_distinct_days_are_required(file_backed_store):
    store = file_backed_store
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    rid = store.tracks.recording_for_source('song')
    for day in range(3):
        at = START + day * DAY
        oid = search_choices.choose(store, rid, str(day), at)
        search_choices.played(store, oid, dict(recordingId=rid, videoId='song'), at + 1)
    drain(store)
    now = START + 60 * DAY
    choice_evidence.compile_report(store, now)
    result = _affinity(store, None, now, 1)
    assert result['recording'][key]['score'] > 0
    assert {e['source'] for e in result['recording'][key]['evidence']} == {'request'}
    store.rec_proposals.put_proposals(PERMANENT_SURFACE, {}, now)
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        assert _affinity(reopened, None, now) == result
