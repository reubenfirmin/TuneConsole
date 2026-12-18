"""On Air playback facts survive recovery, replacement and collection."""
import json
from pathlib import Path

import pytest

from tests.file_custody_support import collect_collections, expire_file
from tests.test_radio_queue_rotation import _slot, _rotate, _settled, _start, queue_radio, rotation_library, silent_extension
from tests.test_radio_stream_play import select
from yt_playlist.composition.store import Store
from yt_playlist.core import radio_journal
from yt_playlist.library.rating_projection import record_confirmed


def test_visible_options_choice_and_local_replay(queue_radio):
    h = queue_radio
    _start(h)
    _rotate(h, 0)
    _settled(h, position=0)
    s = h.radio.session
    menu = s.directions.menu_id
    for _ in range(2):
        assert h.client.post('/radio/seen', json={'menu_id': menu}).json()['ok']
    target = (s.directions.active + 1) % 4
    head = s.directions.slots[target]['tracks'][0]['recording_id']
    assert select(h, target)['ok']
    _settled(h, position=0)
    body = {**_slot(h, 0), 'exit': {'reason': 'skip', 'started': s.started_at, 'audible': .2}}
    for _ in range(2):
        assert h.client.post('/radio/continue', json=body).json()['ok']
    _rotate(h, 1)
    _settled(h, position=1)
    assert select(h, target, 0)['ok']
    assert h.radio.work.wait(5)
    saved, _ = h.store.radio_checkpoints.load()
    assert saved['journal'] == s.journal
    events = h.store.radio_checkpoints.journal(s.episode_id)['journal']
    offered, = [e for e in events if e['kind'] == 'menu' and e['menu'] == menu]
    assert len(offered['options']) == 4
    assert next(o for o in offered['options'] if o['slot'] == target)['recordings'][0] == head
    choice, = [e for e in events if e['kind'] == 'choice']
    assert choice['slot'] == target and choice['recording'] == head
    assert len([e for e in events if e['kind'] == 'song']) == 1
    heard, = [e for e in events if e['kind'] == 'play']
    assert heard['exit'] == 'skip' and heard['audible_s'] == .2
    assert heard['at'] <= choice['at'] <= heard['ended_at']
    assert any(e['kind'] == 'slot' and e['recording'] == head for e in events)
    assert not any(key in json.dumps(events) for key in ('thumbnail', 'artist', 'title', 'posterior'))


def test_skipped_saved_song_stays_pending_until_it_really_plays(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('Owner', None, True)
    videos = ['ZzaqnOmV2fw', '9IqCAFk22Kc', 'Nim2CLdJ-0M']
    sources = [store.tracks.upsert_track(video, title, artist) for video, title, artist in zip(
        videos, ['FOIMAL', 'Forest of Wishes', 'Love Lights the Underground'], ['First', 'Kliment', 'Groove Armada'])]
    tracks = [store.radio_catalog.details([video])[video] for video in videos]
    playlist = store.playlists.create_device_playlist('On Air', [
        (source, track['recording_id'], None) for source, track in zip(sources, tracks)], generated=True)
    scope = store.playlists.get_playlist(playlist).playlist_scope_id
    entries = store.playlists.device_playlist(playlist)['entries']
    state = dict(version=2, phase='playing', episode_id='skipped', identity=None, started_at=99,
                 app_owned=True, local_id=playlist, tracks=tracks, heard=[], journal=[], position=-1)
    checkpoints = store.radio_checkpoints
    token = checkpoints.save(json.dumps(state), expected=None)
    for position in (0, 2):
        track = tracks[position]
        radio_journal.slot(state['journal'], track, entries[position]['id'], 100 + position)
        state['heard'].append(track)
        store.history.record_play_event(account, track['key'], videos[position], 100 + position,
                                        playlist_ytm_id=scope, browser_listen_id=f'start-{position}')
    state.update(position=2, furthest=2)
    token = checkpoints.save(json.dumps(state), expected=token)
    assert [row['state'] for row in checkpoints.repository.checkpoint_facts()['queue']] == [
        'played', 'pending', 'current']
    # Even an explicit selection and an unrelated play elsewhere are insufficient.
    radio_journal.slot(state['journal'], tracks[1], entries[1]['id'], 104)
    store.history.record_play_event(account, tracks[1]['key'], videos[1], 105,
                                    playlist_ytm_id='elsewhere', browser_listen_id='unrelated')
    token = checkpoints.save(json.dumps(state), expected=token)
    assert checkpoints.repository.checkpoint_facts()['queue'][1]['state'] == 'pending'
    store.history.record_play_event(account, tracks[1]['key'], videos[1], 106,
                                    playlist_ytm_id=scope, browser_listen_id='replay', new_queue_start=True)
    checkpoints.save(json.dumps(state), expected=token)
    assert checkpoints.repository.checkpoint_facts()['queue'][1]['state'] == 'played'


def test_archive_keeps_native_observations_and_collects_recovery(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('Owner', None, True)
    source = store.tracks.upsert_track('song', 'Title', 'Artist')
    rid = store.tracks.recording_for_source('song')
    playlist = store.playlists.create_device_playlist('On Air', [(source, rid, None)], generated=True)
    scope = store.playlists.get_playlist(playlist).playlist_scope_id
    track = store.radio_catalog.details(['song'])['song']
    events = []
    radio_journal.slot(events, track, 31, 100, group='rock')
    state = dict(version=2, phase='playing', episode_id='first', identity=None, started_at=99,
                 app_owned=True, local_id=playlist, tracks=[track], heard=[track], journal=events)
    checkpoints = store.radio_checkpoints
    token = checkpoints.save(json.dumps(state), expected=None)
    original = Path(checkpoints.repository.journal_header('first')['recovery_filename'])
    store.history.record_play_event(account, track['key'], 'song', 100, playlist_ytm_id=scope,
                                    browser_listen_id='listen')
    store.history.record_browser_duration(account, 'song', 'listen', 8, audible=True)
    record_confirmed(store, account, 'song', 'DISLIKE', 108, playlist=scope)
    for kind, at, payload in [('bye', 102, {'continuation': True}),
                              ('next', 109, {'rating_advance': True}), ('track_exit', 110, {})]:
        store.player_events.record_player_event(account, kind, 'song', 1520, 1700, scope,
                                               json.dumps(payload), at)
    store.player_events.record_player_event(account, 'next', 'song', 0, 0, 'other', None, 111)
    new = dict(state, episode_id='second', journal=[], heard=[])
    checkpoints.save(json.dumps(new), expected=token)
    store.history.record_browser_duration(account, 'song', 'listen', 9, audible=True)
    archive = Path(checkpoints.repository.journal_header('first')['recovery_filename'])
    assert archive != original
    for path in (archive, original):
        expire_file(path)
    collect_collections(store.conn)
    assert archive.exists() and not original.exists()
    assert not store.conn.execute("SELECT 1 FROM radio_queue_items WHERE session_id='first'").fetchone()
    reopened = Store(store._db_path)
    try:
        reopened.init_schema()
        assert reopened.radio_checkpoints.load()[0]['episode_id'] == 'second'
        saved = reopened.radio_checkpoints.journal('first')
        assert saved['archived'] and not saved['partial'] and 'tracks' not in saved
        play, rating = saved['journal']
        assert play['at'] == 100 and play['group'] == 'rock' and play['audible_s'] == 9
        assert play['exit'] == 'rating_advance' and play['ended_at'] == 109
        assert rating == dict(kind='rating', at=108, status='DISLIKE', recording=rid)
    finally:
        reopened.conn.close()


@pytest.mark.parametrize('reason', ['completed', 'rating_advance', 'interrupted', 'skip', 'unknown', 'failed'])
def test_local_repeat_and_duplicate_continuation(reason):
    events = []
    track = {'recording_id': 13, 'duration': 200}
    radio_journal.slot(events, track, 12, 100)
    radio_journal.finish(events, 12, 113, reason, started=102, audible=10 if reason != 'failed' else None)
    radio_journal.finish(events, 12, 114, 'skip')
    radio_journal.slot(events, track, 12, 130)
    first, second = radio_journal.timeline(events, [], [])
    assert first['kind'] == ('slot' if reason == 'failed' else 'play')
    assert first['exit'] == reason and first['ended_at'] == 113
    assert second['kind'] == 'slot' and 'exit' not in second


def test_replay_keeps_failed_start_and_short_listen_separate():
    track = {'recording_id': 13}
    events = []
    radio_journal.slot(events, track, 1, 100)
    radio_journal.finish(events, 1, 101, 'failed')
    radio_journal.slot(events, track, 2, 120)
    radio_journal.finish(events, 2, 124, 'skip', started=121, audible=3, capture='short')
    radio_journal.slot(events, track, 1, 130)
    radio_journal.finish(events, 1, 190, 'interrupted', started=135, audible=50, capture='long')
    play = dict(recording_id=13, played_at=165, local_capture_id='long', video_id=None,
                local_completed_at=None, audible_s=30)
    timeline = radio_journal.timeline(events, [play], [])
    assert [(p['exit'], p.get('audible_s')) for p in timeline] == [
        ('failed', None), ('skip', 3), ('interrupted', 50)]
    assert radio_journal.timeline(timeline, [play], []) == timeline


def test_invalid_failure_ignored_and_confirmed_failure_kept_once(queue_radio):
    h = queue_radio
    _start(h)
    s = h.radio.session
    body = {**_slot(h, 0), 'unplayed': True, 'exit': {'reason': 'failed'}}
    assert not h.client.post('/radio/continue', json={**body, 'unplayed_reason': 'timeout'}).json()['ok']
    assert [e['kind'] for e in s.journal] == ['seed']
    for _ in range(2):
        assert h.client.post('/radio/continue', json={**body, 'unplayed_reason': 'media_decode'}).json()['ok']
    failure, = [e for e in s.journal if e['kind'] == 'failure']
    assert failure['recording'] == s.tracks[0]['recording_id']
    assert not s.heard


def test_local_rating_and_immediate_replacement(queue_radio):
    h = queue_radio
    _start(h)
    _rotate(h, 0)
    _settled(h, position=0)
    s = h.radio.session
    recording = s.tracks[0]['recording_id']
    assert h.client.post(f'/track/recording/{recording}/rating', data={'status': 'LIKE'}).json()['ok']
    previous = dict(occurrence_id=_slot(h, 0)['occurrence_id'],
                    exit=dict(reason='interrupted', started=s.started_at, audible=.1))
    assert h.client.post('/radio/rotate', json={**_slot(h, 1), 'previous': previous}).json()['ok']
    assert h.client.post('/radio/resume', json={
        'episode_id': s.episode_id, 'playlist_id': s.local_id, 'position': 0}).json()['ok']
    _start(h, seed=4, launch='replace')
    events = h.store.radio_checkpoints.journal(s.episode_id)['journal']
    rating, = [e for e in events if e['kind'] == 'rating']
    played, = [e for e in events if e['kind'] == 'play']
    assert rating['recording'] == played['recording'] == recording and rating['status'] == 'LIKE'
    assert played['exit'] == 'interrupted' and played['audible_s'] == .1
    assert events[-1]['kind'] == 'replay' and events[-1]['recording'] == recording


def _device_playlist(store, title, tracks):
    members = []
    for track in tracks:
        detail = store.tracks.track_detail(track['video_id'])
        members.append((detail['id'], detail['recording_id'], None))
    return store.playlists.create_device_playlist(title, members)


def test_replaced_playlist_episode_retains_final_interrupted_play(queue_radio):
    h = queue_radio
    first_playlist = _device_playlist(h.store, 'First set', h.pool[:4])
    second_playlist = _device_playlist(h.store, 'Second set', h.pool[4:8])

    first = h.client.post('/radio/start', json={
        'playlist_id': first_playlist, 'launch_id': 'playlist-launch-1'}).json()
    assert first['ok'], first
    assert h.radio.work.wait(10)
    first_episode = first['episode_id']
    first_started = h.radio.session.started_at

    _rotate(h, 0)
    assert h.radio.work.wait(10)
    first_occ = _slot(h, 0)['occurrence_id']
    second_occ = _slot(h, 1)['occurrence_id']
    skipped = {'occurrence_id': first_occ,
               'exit': {'reason': 'skip', 'capture': 'cap-9', 'started': first_started, 'audible': .954}}
    assert h.client.post('/radio/rotate', json={**_slot(h, 1), 'previous': skipped}).json()['ok']
    assert h.radio.work.wait(10)
    second_track_started = h.radio.session.starts[h.radio.session.tracks[1]['key']]

    # Playlist-based On Air launch creates and persists episode 2 before the
    # player leaves episode 1 and reports episode 1's interrupted audio exit.
    second = h.client.post('/radio/start', json={
        'playlist_id': second_playlist, 'launch_id': 'playlist-launch-2'}).json()
    assert second['ok'] and second['episode_id'] != first_episode
    assert h.radio.work.wait(10)

    stop_payload = {
        'episode_id': first_episode,
        'occurrence_id': second_occ,
        'exit': {
            'reason': 'interrupted',
            'capture': 'cap-10',
            'started': second_track_started,
            'audible': 1.26,
        },
    }
    stopped = h.client.post('/radio/stop', json=stop_payload).json()
    assert stopped['ok'] and stopped['active'] and stopped['episode_id'] == second['episode_id']
    # A duplicate retry must not overwrite the recorded interruption.
    duplicate = h.client.post('/radio/stop', json={
        **stop_payload, 'exit': {**stop_payload['exit'], 'reason': 'skip', 'audible': .1},
    }).json()
    assert duplicate['ok'] and duplicate['episode_id'] == second['episode_id']
    assert h.radio.work.wait(5)

    assert h.radio.session.episode_id == second['episode_id']
    archived = h.store.radio_checkpoints.journal(first_episode)
    assert archived['archived'] and not archived['partial']
    plays = [event for event in archived['journal'] if event['kind'] == 'play']
    assert [(play['occurrence'], play['exit'], play['audible_s'], play.get('capture')) for play in plays] == [
        (first_occ, 'skip', .954, 'cap-9'),
        (second_occ, 'interrupted', 1.26, 'cap-10'),
    ]


def test_archived_episode_replaces_threshold_play_duration_and_collects_superseded_archive(file_backed_store):
    store = file_backed_store
    source = store.tracks.upsert_track('song-a', 'Title A', 'Artist A')
    rid = store.tracks.recording_for_source('song-a')
    playlist = store.playlists.create_device_playlist('On Air', [(source, rid, None)], generated=True)
    track = store.radio_catalog.details(['song-a'])['song-a']
    events = []
    radio_journal.slot(events, track, 31, 100, group='electronic')
    state = dict(version=2, phase='playing', episode_id='first', identity=None, started_at=99,
                 app_owned=True, local_id=playlist, tracks=[track], heard=[track], journal=events)
    checkpoints = store.radio_checkpoints
    token = checkpoints.save(json.dumps(state), expected=None)

    # Simulate the 30s local listening-threshold write recorded before replacement.
    capture_id = '11111111-2222-3333-4444-555555555555'
    reference_id = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
    store.conn.execute("""
        INSERT INTO play_events(account_id, raw_identity_key, recording_id, video_id, played_at,
            audible_s, membership_ref_id, local_entry_id, local_capture_id,
            local_recording_reference, local_timezone)
        VALUES (NULL, ?, ?, NULL, 131, 30.0, ?, ?, ?, ?, 'UTC')
    """, (track['key'], rid, playlist, source, capture_id, reference_id))
    store.conn.commit()

    second_state = dict(state, episode_id='second', journal=[], heard=[])
    checkpoints.save(json.dumps(second_state), expected=token)
    first_archive = Path(checkpoints.repository.journal_header('first')['recovery_filename'])
    before_stop = checkpoints.journal('first')
    assert before_stop['journal'][0]['exit'] == 'unknown' and before_stop['journal'][0]['audible_s'] == 30.0

    ending = dict(occurrence=31, reason='interrupted', started=101.0, audible=47.8, capture=capture_id)
    assert checkpoints.finish('first', ending, at=149.5)
    assert not checkpoints.finish('first', dict(ending, reason='skip', audible=5.0), at=150.0)
    updated_archive = Path(checkpoints.repository.journal_header('first')['recovery_filename'])
    assert updated_archive != first_archive

    for path in (first_archive, updated_archive):
        expire_file(path)
    collect_collections(store.conn)
    assert updated_archive.exists() and not first_archive.exists()

    reopened = Store(store._db_path)
    try:
        reopened.init_schema()
        saved = reopened.radio_checkpoints.journal('first')
        assert saved['archived'] and saved['ended_at'] >= 149.5
        play, = saved['journal']
        assert play['kind'] == 'play' and play['at'] == 101.0
        assert play['exit'] == 'interrupted' and play['audible_s'] == 47.8 and play['ended_at'] == 149.5
        assert 'timing' not in play
    finally:
        reopened.conn.close()


def test_unjoined_saved_episode_records_stop_ending_during_inflight_launch(queue_radio):
    from yt_playlist.web.radio_state import LaunchAdmission

    h = queue_radio
    _start(h)
    _rotate(h, 0)
    _settled(h, position=0)
    assert h.radio.work.wait(5)
    s = h.radio.session
    episode = s.episode_id
    occ = _slot(h, 0)['occurrence_id']
    started_at = s.starts[s.tracks[0]['key']]

    # Simulate a fresh process before join() with a replacement launch admitted.
    h.radio.stop_workers()
    h.radio.session = None
    inflight = LaunchAdmission('pending-replacement', requested_at=started_at + 5)
    h.radio.launch_requests[inflight.cancelled] = inflight
    try:
        response = h.client.post('/radio/stop', json={
            'episode_id': episode,
            'occurrence_id': occ,
            'exit': {'reason': 'interrupted', 'capture': 'cap-unjoined', 'started': started_at, 'audible': 2.5},
        }).json()
        assert response['ok'] and response['starting']
        assert not inflight.cancelled.is_set()
        assert h.radio.work.wait(5)
    finally:
        h.radio.launch_requests.pop(inflight.cancelled, None)

    saved = h.store.radio_checkpoints.journal(episode)
    plays = [event for event in saved['journal'] if event['kind'] == 'play']
    assert len(plays) == 1
    assert plays[0]['occurrence'] == occ and plays[0]['exit'] == 'interrupted' and plays[0]['audible_s'] == 2.5


def test_out_of_order_skip_and_interruption_archive_audible_plays_without_prior_rotate(queue_radio):
    h = queue_radio
    _start(h)
    s = h.radio.session
    episode = s.episode_id
    entries = h.store.playlists.device_playlist(s.local_id)['entries']
    occ0, occ1 = entries[0]['id'], entries[1]['id']
    t0 = s.started_at - 10.0

    # /radio/continue (skip) arrives before any /radio/rotate for occ0.
    cont = h.client.post('/radio/continue', json={
        'episode_id': episode,
        'occurrence_id': occ0,
        'exit': {'reason': 'skip', 'capture': 'cap-0', 'started': t0, 'audible': 2.0},
    }).json()
    assert cont['ok']

    # Late /radio/rotate for occ0 must not append a duplicate unfinished slot.
    rot0 = h.client.post('/radio/rotate', json={'episode_id': episode, 'occurrence_id': occ0}).json()
    assert rot0['ok']

    # /radio/stop (interrupted) for occ1 arrives before /radio/rotate for occ1.
    stopped = h.client.post('/radio/stop', json={
        'episode_id': episode,
        'occurrence_id': occ1,
        'exit': {'reason': 'interrupted', 'capture': 'cap-1', 'started': t0 + 3.0, 'audible': 1.5},
    }).json()
    assert stopped['ok']
    assert h.radio.work.wait(5)

    saved = h.store.radio_checkpoints.journal(episode)
    plays = [event for event in saved['journal'] if event['kind'] == 'play']
    assert [play['occurrence'] for play in plays] == [occ0, occ1]
    assert [play['exit'] for play in plays] == ['skip', 'interrupted']
    assert [play['audible_s'] for play in plays] == [2.0, 1.5]


def test_archived_episode_interruption_without_prior_rotate_resolves_recording(queue_radio):
    h = queue_radio
    first_playlist = _device_playlist(h.store, 'First set', h.pool[:4])
    second_playlist = _device_playlist(h.store, 'Second set', h.pool[4:8])

    first = h.client.post('/radio/start', json={
        'playlist_id': first_playlist, 'launch_id': 'playlist-launch-a'}).json()
    assert first['ok'], first
    assert h.radio.work.wait(10)
    first_episode = first['episode_id']
    entries = h.store.playlists.device_playlist(first['local_id'])['entries']
    occ0, occ1 = entries[0]['id'], entries[1]['id']
    t0 = h.radio.session.started_at - 10.0

    # Skip occ0 without any /radio/rotate.
    cont = h.client.post('/radio/continue', json={
        'episode_id': first_episode,
        'occurrence_id': occ0,
        'exit': {'reason': 'skip', 'capture': 'cap-a0', 'started': t0, 'audible': 1.25},
    }).json()
    assert cont['ok']

    # Start second playlist radio before /radio/rotate or /radio/stop arrives for occ1,
    # archiving first_episode with occ1 not yet slotted.
    second = h.client.post('/radio/start', json={
        'playlist_id': second_playlist, 'launch_id': 'playlist-launch-b'}).json()
    assert second['ok'] and second['episode_id'] != first_episode
    assert h.radio.work.wait(10)

    stopped = h.client.post('/radio/stop', json={
        'episode_id': first_episode,
        'occurrence_id': occ1,
        'exit': {'reason': 'interrupted', 'capture': 'cap-a1', 'started': t0 + 2.0, 'audible': 2.75},
    }).json()
    assert stopped['ok'] and stopped['episode_id'] == second['episode_id']
    assert h.radio.work.wait(5)

    archived = h.store.radio_checkpoints.journal(first_episode)
    assert archived['archived'] and not archived['partial']
    plays = [event for event in archived['journal'] if event['kind'] == 'play']
    assert [(play['occurrence'], play['exit'], play['audible_s'], play.get('capture')) for play in plays] == [
        (occ0, 'skip', 1.25, 'cap-a0'),
        (occ1, 'interrupted', 2.75, 'cap-a1'),
    ]
