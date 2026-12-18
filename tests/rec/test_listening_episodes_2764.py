"""Playback occurrences shared by the live window and paginated taste replay."""
from contextlib import closing

import pytest

from tests.rec.test_permanent_taste import DAY, _complete, _track
from yt_playlist.composition.store import Store
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE, PERMANENT_WORK
from yt_playlist.library import listening_evidence
from yt_playlist.rec import permanent_taste
from yt_playlist.repos import radio_provenance


def test_one_recording_keeps_separate_listeners_returns_and_dates(store):
    account = store.accounts.upsert_account('first', None, True)
    other = store.accounts.upsert_account('second', None, False)
    start = 25 * DAY + 3600
    original = dict(video_id='original', title='Song', artist='Artist', duration=180)
    alternate = {**original, 'video_id': 'alternate'}
    track = store.tracks.upsert_track('original', 'Song', 'Artist', '', 180)
    store.tracks.upsert_track('alternate', 'Song', 'Artist', '', 180)
    store.tracks.remember_playback_source(original, alternate,
        evidence={'playlist': 'PLpersonal', 'set_video_id': 'occurrence'}, now=start)
    key = store.tracks.identity_key_for_video('original')
    assert store.tracks.identity_key_for_video('alternate') == key
    playlist = store.playlists.upsert_playlist(account, 'PLpersonal', 'Personal', 1, 'hash', start)
    store.playlists.set_playlist_tracks(playlist, [track])
    assert listening_evidence.eligible_plays(store, 0, start) == []
    store.history.record_play_event(account, key, 'original', start, playlist_ytm_id='PLpersonal',
                                    browser_listen_id='first', source_timezone='UTC')
    store.history.record_play_event(other, key, 'original', start, browser_listen_id='first', source_timezone='UTC')
    store.history.record_play_event(account, key, 'alternate', start + 600, browser_listen_id='second',
                                    playlist_ytm_id='OLAK5uy_test', source_timezone='UTC')
    store.history.record_play_event(account, key, 'original', start + DAY, browser_listen_id='third')
    # Delayed retry after the return, plus two reports from an imported history.
    store.history.record_play_event(account, key, 'original', start + DAY + 5, browser_listen_id='first')
    for _ in range(2):
        store.history.import_listening_events(account, [(key, 'original', start), (key, 'original', start + 600)],
                                              source_timezone='UTC')
    until = start + DAY + 100
    rows = listening_evidence.eligible_plays(store, 0, until)
    assert len({row['id'] for row in rows}) == len(rows) == 4
    assert {row['identity_key'] for row in rows} == {key}
    assert [(row['account_id'], row['origin']) for row in rows] == [
        (account, 'playlist'), (other, 'unknown'), (account, 'album'), (account, 'unknown')]
    assert len({row['day'] for row in rows}) == 2
    assert all(row['known_at'] == row['played_at'] and row['audible_s'] is None for row in rows)
    assert all('completed_at' not in row for row in rows)
    assert listening_evidence.unpack(_complete(store, until, 1)['current']['stages'], 0) == rows


@pytest.mark.parametrize('page_size', [1, 10])
def test_completed_radio_stays_in_history_only_and_late_mix_has_one_proof(file_backed_store, page_size):
    store = file_backed_store
    account = store.accounts.upsert_account('listener', None, True)
    key = _track(store, 'song', 'Song', 'Artist', 'rock')
    start = 25 * DAY - 60
    for queue in ('PLradio', 'PLmix'):
        store.playlists.upsert_playlist(account, queue, queue, 1, 'hash', start)
        store.playlists.mark_generated_playlist(queue)
    with store._lock, store.conn:
        radio_provenance.remember(store.conn, 'PLradio', account)
    store.history.record_play_event(account, key, 'song', start - DAY, playlist_ytm_id='RDAMPLPLradio',
                                    source_timezone='UTC')
    store.player_events.record_player_event(account, 'ended', 'song', 180, 180, 'PLradio', None, start - DAY + 180)
    store.history.record_play_event(account, key, 'song', start, playlist_ytm_id='PLmix', source_timezone='UTC')
    until = start + 200
    assert 'artist:Artist' not in _complete(store, until, page_size)['evidence']
    for _ in range(2):
        store.player_events.record_player_event(account, 'ended', 'song', 180, 180, 'PLmix', None, start + 180)
    assert len(store.history.listening_window_plays(0, until)) == 2
    assert listening_evidence.eligible_plays(store, 0, start + 179) == []
    play, = listening_evidence.eligible_plays(store, 0, until)
    assert (play['origin'], play['playback_source']) == ('generated', 'youtube')
    assert (play['played_at'], play['known_at'], play['completed_at']) == (start, start + 180, start + 180)
    result = _complete(store, until, page_size)
    event, = result['evidence']['artist:Artist']
    assert event['at'] == start and event['known_day'] > event['day']
    assert (event['play_id'], event['known_at']) == (play['id'], play['known_at'])
    assert listening_evidence.unpack(result['current']['stages'], 0) == [play]
    assert listening_evidence.eligible_plays(store, 0, until) == [play]

    for surface in (PERMANENT_SURFACE, PERMANENT_WORK):
        store.rec_proposals.put_proposals(surface, {}, until)
    assert permanent_taste.prepare(store, until, page_size=1)
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        repeated = _complete(reopened, until, page_size=1)
        assert repeated['evidence'] == result['evidence']
        assert repeated['current']['stages'] == result['current']['stages']


def test_late_audio_and_album_proof_refresh_the_same_occurrence(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('listener', None, True)
    key = _track(store, 'song', 'Song', 'Artist', 'rock')
    at = 25 * DAY
    store.history.record_play_event(account, key, 'song', at, source_timezone='UTC', browser_listen_id='start')
    first, = listening_evidence.unpack(_complete(store, at + 20)['current']['stages'], 0)
    assert first['audible_s'] is None and first['origin'] == 'unknown'
    store.history.record_browser_duration(account, 'song', 'start', 15, audible=True)
    measured, = listening_evidence.eligible_plays(store, 0, at + 20)
    assert measured['id'] == first['id'] and measured['audible_s'] == 15
    _complete(store, at + 20)
    store.player_events.record_player_event(account, 'listen_start', 'song', None, None, None, {'album': True}, at)
    corrected, = listening_evidence.eligible_plays(store, 0, at + 20)
    assert corrected == {**measured, 'origin': 'album'}


def test_advancing_browser_audio_does_not_reset_replay(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('listener', None, True)
    key = _track(store, 'song', 'Song', 'Artist', 'rock')
    now = 25 * DAY + 60
    for day in (23, 24, 25):
        store.history.record_play_event(account, key, 'song', day * DAY, source_timezone='UTC',
                                        browser_listen_id=str(day))
    for day in (23, 24, 25):
        seconds = day - 20
        store.history.record_browser_duration(account, 'song', '25', seconds, audible=True)
        assert permanent_taste.prepare(store, now, page_size=1)
        assert store.rec_proposals.get_proposals(PERMANENT_WORK)['after'][0] == day * DAY
        current = store.rec_proposals.get_proposals(PERMANENT_SURFACE)['current']
        assert listening_evidence.unpack(current['stages'], 0)[-1]['audible_s'] == seconds
