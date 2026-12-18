"""Unsigned familiarity shares the listener worker's recording, release and date boundaries."""
from contextlib import closing

import pytest

from tests.rec.test_listener_affinity import START, _listen
from tests.rec.test_permanent_taste import DAY, _complete, _track
from tests.rec.test_shared_choice_attribution import drain
from tests.test_discovery_presentations import discovery_track
from yt_playlist.composition.store import Store
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE
from yt_playlist.library.album_catalog import remember_album
from yt_playlist.rec import (choice_evidence, listener_affinity, listener_familiarity,
                             permanent_taste, rec_params)


@pytest.mark.parametrize('queue,origin', [('PLmix', 'generated'), ('PLmine', 'playlist'), ('OLAK5uy_album', 'album')])
def test_measured_plays_and_distinct_dates_survive_handoffs(store, queue, origin):
    account = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', None, False)
    rec_params.set_param(store, 'recent_horizon_days', 7)
    store.tracks.upsert_track('v', 'Song', 'Solo', album='One', album_browse_id='MPREone')
    key = store.tracks.identity_key_for_video('v')
    if origin != 'album':
        store.playlists.upsert_playlist(account, queue, 'List', 1, '', START)
    if origin == 'generated':
        store.playlists.mark_generated_playlist(queue)
    for at in (START - 20 * DAY, START - 7 * DAY, START - 7 * DAY + 600, START):
        _listen(store, account, key, 'v', at, queue, end=None)
        store.player_events.record_player_event(account, 'ended', 'v', 180, 180, queue,
                                                '{"outputEnded":true}', at + 180)
    now = START + 240
    _complete(store, now, 1)
    known = listener_familiarity.for_listener(store, account, now)
    assert not listener_familiarity.for_listener(store, other, now)['recording']
    assert not listener_familiarity.for_listener(store, account, now - 1)['recording']
    song = known['recording'][key]
    assert song['plays'] == 4 and song['days'] == 3
    assert song['sources'] == {origin: 4}
    assert song['layers'] == {'permanent': 2, 'recent': 1, 'now': 1}
    assert song == known['artist']['Solo']
    assert known['release'] == ({'MPREone': song} if origin == 'album' else {})
    for later in (now + DAY, now + 9 * DAY, now + 10 * DAY):
        _complete(store, later, 1)
        counts = listener_familiarity.for_listener(store, account, later)['recording'][key]
        assert (counts['days'], counts['plays']) == (3, 4)
    assert counts['layers'] == {'permanent': 4}


def test_visible_unheard_and_unseen_are_distinct_without_playlists(store):
    account = store.accounts.upsert_account('main', None, True)
    shown, recording = discovery_track(store)
    hidden, _ = discovery_track(store, 'hidden', 'Hidden')
    played = _track(store, 'heard', 'Heard', 'Artist', 'rock')
    _listen(store, account, played, 'heard', START)
    _listen(store, account, played, 'heard', START + DAY)
    now = START + DAY + 300
    _complete(store, now)
    affinity = listener_affinity.for_listener(store, account, now)
    for i in range(5):
        store.discovery.record_discovery_impressions('track', [shown], f'view-{i}', now + i)
    store.discovery.record_discovery_impressions('track', [shown], 'view-1', now + 6)
    store.discovery.record_discovery_impressions('track', [shown], 'play:1', now + 7)
    store.discovery.record_discovery_impressions('track', [hidden], 'future', now + DAY)
    store.tracks.observe_track_entry('outside', 'Outside', 'Artist')
    outside = store.tracks.identity_key_for_video('outside')
    catalog = store.tracks.recording_for_source('outside')
    ids = [str(recording), str(catalog)]
    oid = choice_evidence.issue(store, 'search', [dict(id=str(r), recording_id=r) for r in (recording, catalog)],
                                now, context={})
    choice_evidence.respond(store, oid, 'visible', now + 1, visible=ids)
    choice_evidence.respond(store, oid, 'visible', now + 2, visible=ids)
    drain(store)
    choice_evidence.compile_report(store, now + 3)
    revision = listener_affinity.choice_support(store)['version']
    for i in range(2):
        oid = choice_evidence.issue(store, 'albums', [dict(id='MPREone'), dict(id='MPREtwo')], now + 4 + i, context={})
        choice_evidence.respond(store, oid, 'visible', now + 6 + i, visible=['MPREone'])
    drain(store)
    choice_evidence.compile_report(store, now + 9)
    assert listener_affinity.choice_support(store)['version'] == revision
    _complete(store, now + 10)
    result = listener_familiarity.for_listener(store, account, now + 10)
    assert set(result['recording']) == {shown, played}
    assert outside not in result['recording'] and hidden not in result['recording']
    assert result['recording'][shown]['device_views'] == 6
    assert result['recording'][shown]['plays'] == result['recording'][shown]['days'] == 0
    assert result['recording'][played]['plays'] == 2
    assert result['artist']['Artist']['plays'] == 2
    assert result['artist']['Artist']['device_views'] == 6
    assert set(result['release']) == {'MPREone'}
    assert result['release']['MPREone']['device_views'] == 2
    assert result['release']['MPREone']['plays'] == 0
    assert listener_affinity.for_listener(store, account, now + 10) == affinity


def test_import_placement_unresolved_start_and_playlist_edits_create_no_listens(store):
    account = store.accounts.upsert_account('main', None, True)
    key = _track(store, 'song', 'Song', 'Solo', 'rock')
    store.history.import_play_events(account, [(key, 'song', START)])
    _listen(store, account, key, 'song', START + DAY, end=None)
    now = START + 2 * DAY
    _complete(store, now)
    affinity = listener_affinity.for_listener(store, account, now)
    playlist = store.playlists.upsert_playlist(account, 'PLmine', 'Own', 1, '', now)
    for entries in ([store.tracks.track_ids_for_videos(['song'])['song']], []):
        store.playlists.set_playlist_tracks(playlist, entries)
        _complete(store, now)
        assert not listener_familiarity.for_listener(store, account, now)['recording']
        assert listener_affinity.for_listener(store, account, now) == affinity


def test_replay_advances_across_the_live_cutoff_once(store):
    account = store.accounts.upsert_account('main', None, True)
    rec_params.set_param(store, 'recent_horizon_days', 7)
    key = _track(store, 'v', 'Song', 'Solo', 'rock')
    for day in (-12, -10, -6, 0):
        _listen(store, account, key, 'v', START + day * DAY)
    assert permanent_taste.prepare(store, START + 300, page_size=1)
    _complete(store, START + 2 * DAY, 1)
    known = listener_familiarity.for_listener(store, account, START + 2 * DAY)
    assert known['artist']['Solo']['layers'] == {'permanent': 3, 'recent': 1}
    assert known['recording'][key]['days'] == 4


def test_missing_then_confirmed_then_conflicting_album_queue_revises_the_same_play(store):
    account = store.accounts.upsert_account('main', None, True)
    album = dict(title='One', artists=[dict(name='Solo')], tracks=[dict(videoId='v', title='Song')])
    compilation = dict(album, title='Compilation')
    remember_album(store, 'MPREone', album)
    remember_album(store, 'MPREtwo', compilation)
    key = store.tracks.identity_key_for_video('v')
    _listen(store, account, key, 'v', START, 'RDAMPLOLAK5uy_album')
    now = START + 300

    def releases():
        _complete(store, now, 1)
        known = listener_familiarity.for_listener(store, account, now)
        assert known['recording'][key]['plays'] == 1
        return set(known['release'])

    assert not releases()
    remember_album(store, 'MPREone', dict(album, audioPlaylistId='OLAK5uy_album'))
    assert releases() == {'MPREone'}
    remember_album(store, 'MPREtwo', dict(compilation, audioPlaylistId='OLAK5uy_album'))
    assert not releases()


def test_visible_receipt_is_scoped_and_reversible_without_touching_listening(store):
    account = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', None, False)
    key = _track(store, 'v', 'Song', 'Solo', 'rock')
    rid = store.tracks.recording_for_source('v')
    oid = choice_evidence.issue(store, 'search', [dict(id=str(rid), recording_id=rid)], START, context={})
    choice_evidence.respond(store, oid, 'visible', START + 1, visible=[str(rid)],
                            action_id='shown', details=dict(account_id=account))
    drain(store)
    choice_evidence.compile_report(store, START + 2)
    assert not listener_familiarity.for_listener(store, other, START + 2)['recording']
    assert not listener_familiarity.for_listener(store, account, START)['recording']
    seen = listener_familiarity.for_listener(store, account, START + 2)['recording'][key]
    assert seen['views'] == 1 and seen['device_views'] == seen['plays'] == 0
    choice_evidence.respond(store, oid, 'withdraw', START + 3, details=dict(action_id='shown'))
    drain(store)
    choice_evidence.compile_report(store, START + 4)
    assert not listener_familiarity.for_listener(store, account, START + 4)['recording']


def test_five_month_replay_survives_restart_and_backfilled_outcomes(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    store.playlists.upsert_playlist(account, 'PLmix', 'Mix', 3, '', START)
    store.playlists.mark_generated_playlist('PLmix')
    keys = [_track(store, str(i), f'Song {i}', 'Solo', 'rock') for i in range(3)]
    for day in range(150):
        i = day % 3
        _listen(store, account, keys[i], str(i), START + day * DAY, 'PLmix', end=None if day == 0 else 'ended')
    now = START + 150 * DAY
    assert permanent_taste.prepare(store, now, page_size=11)
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        _complete(reopened, now, 11)
        before = listener_familiarity.for_listener(reopened, account, now)
        assert before['artist']['Solo']['days'] == 149
        assert before['recording'][keys[0]]['plays'] == 49
        reopened.player_events.record_player_event(account, 'ended', '0', 180, 180, 'PLmix', None, START + 180)
        _complete(reopened, now, 11)
        corrected = listener_familiarity.for_listener(reopened, account, now)
        assert corrected['artist']['Solo']['days'] == 150
        assert all(row['plays'] == row['days'] == 50 for row in corrected['recording'].values())
        reopened.rec_proposals.put_proposals(PERMANENT_SURFACE, {}, now)
        _complete(reopened, now, 512)
        assert listener_familiarity.for_listener(reopened, account, now) == corrected
