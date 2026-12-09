"""Ordinary On Air playlist lifecycle, independent of provider observations."""
from copy import deepcopy
import time

import pytest

from tests.radio_session_support import (
    completed_poc as poc, completed_radio_schema, completed_radio_store,
)
from tests.test_radio_one_way_launch import _wait_for
from yt_playlist.web.radio_session import PlaylistRadio


def saved(controller):
    return controller.ctx.store.playlists.device_playlist(controller.session.local_id)


def settled(controller, *, position=None):
    """Wait for actual reader jobs; provider output is deliberately absent."""
    def ready():
        s = controller.session
        return (s is not None and (position is None or s.position == position)
                and len(saved(controller)['entries']) >= max(0, s.furthest) + 3
                and not s.directions.pending and not s.directions_worker_active)
    _wait_for(ready, 'On Air reader jobs did not publish current plus two', timeout=15)
    assert controller.work.wait(5)


def rotate(controller, position):
    occurrence = saved(controller)['entries'][position]['id']
    result = controller.rotate_recording(controller.session.episode_id, occurrence)
    assert result['ok'], result
    settled(controller, position=position)
    return result


@pytest.mark.parametrize('prior_count', [0, 1, 2])
def test_radio_session_titles_are_numbered_per_local_day(poc, prior_count):
    c, *_ = poc
    store = c.ctx.store
    account = store.accounts.get_master_account().id
    for index in range(prior_count):
        store.playlists.upsert_playlist(account, f'PRIOR-{index}',
            f'Radio Session · 2026-10-22 #{index + 1}', 0, '', 0)
    first = c.start(local_date='2026-10-22')
    assert first['ok'] and first['title'] == f'Radio Session · 2026-10-22 #{prior_count + 1}'
    settled(c)
    assert saved(c)['title'] == first['title']
    assert c.stop()['ok']
    second = c.start(local_date='2026-10-22')
    assert second['ok'] and second['title'] == f'Radio Session · 2026-10-22 #{prior_count + 2}'
    assert c.stop()['ok']
    assert c.start(local_date='2026-10-23')['title'] == 'Radio Session · 2026-10-23 #1'


def test_three_saved_to_start_then_one_append_per_app_slot(poc):
    c, _, frames, *_ = poc
    assert c.start()['ok']
    settled(c)
    assert len(saved(c)['entries']) == 3
    prefix = deepcopy(saved(c)['entries'])
    for position in range(5):
        rotate(c, position)
        rows = saved(c)['entries']
        assert len(rows) == position + 3
        assert rows[:len(prefix)] == prefix
        prefix = deepcopy(rows)
        assert c.status()['ahead'] == 2
        assert not rotate(c, position)['changed']
    assert len({row['identity_key'] for row in prefix}) == len(prefix)
    assert all(frame['type'] != 'navigate' for frame in frames)
    checkpoint = c.persistence.load()
    assert checkpoint['app_owned'] and checkpoint['position'] == 4
    assert [track['key'] for track in checkpoint['tracks']] == [row['identity_key'] for row in prefix]
    assert c.ctx.store.history.play_events_since(0) == []


def test_skip_forward_catches_up_and_going_back_preserves_saved_tail(poc):
    c, *_ = poc
    c.start()
    settled(c)
    rotate(c, 2)
    rows = deepcopy(saved(c)['entries'])
    assert len(rows) == 5
    rotate(c, 0)
    assert saved(c)['entries'] == rows
    assert c.session.furthest == 2


@pytest.mark.parametrize('restored', [False, True])
def test_cached_seed_suggestions_recheck_skip_breaks_and_return_after_expiry(poc, restored):
    c, *_ = poc
    offer = c.seeds()
    track = offer['tracks'][0]
    c.ctx.store.player_events.record_player_event(
        c.ctx.store.accounts.get_master_account().id, 'next', track['video_id'], 1, 200, '', None, 1234)
    if restored:
        assert c.work.wait(5)
        c.offer = None
    assert track['key'] not in {item['key'] for item in c.bootstrap()['seeds']}
    assert c.bootstrap()['seedMenu'] == offer['menu_id']
    c.ctx.now_fn = lambda: 1234 + 86400
    assert track['key'] in {item['key'] for item in c.bootstrap()['seeds']}


@pytest.mark.parametrize('presence', ['missing', 'paused', 'stale', 'disconnected', 'other_playlist'])
def test_output_presentation_neither_rotates_nor_stops_the_app_session(poc, presence):
    c, *_ = poc
    c.start()
    settled(c)
    bridge = c.ctx.bridge
    bridge.now_playing = {'video_id': 'v3', 'playlist_ytm_id': 'PLSESSION', 'paused': False}
    bridge.now_playing_seen_at = time.monotonic()
    if presence == 'missing':
        bridge.now_playing = None
    elif presence == 'paused':
        bridge.now_playing['paused'] = True
    elif presence == 'stale':
        bridge.now_playing_seen_at -= 20
    elif presence == 'disconnected':
        bridge.disconnect()
    else:
        bridge.now_playing['playlist_ytm_id'] = 'OTHER'
    rows = deepcopy(saved(c)['entries'])
    for _ in range(3):
        state = c.status()
        assert state['active'] and state['app_owned'] and not state['starting']
    assert c.session.position == -1 and c.session.heard == []
    assert saved(c)['entries'] == rows
    assert c.stop()['ok'] and not c.status()['active']


def test_stop_preserves_playlist_and_rejects_later_rotation(poc):
    c, *_ = poc
    c.start()
    settled(c)
    rotate(c, 0)
    rows = deepcopy(saved(c)['entries'])
    event = c.session.episode_id, rows[1]['id']
    assert c.stop()['ok']
    assert not c.rotate_recording(*event)['ok']
    assert c.work.wait(5)
    assert saved(c)['entries'] == rows and not c.status()['active']
    assert c.persistence.load()['stopped']


def test_restart_rejoins_saved_app_queue_without_replaying_audio(poc):
    c, _, frames, *_ = poc
    c.start()
    settled(c)
    rotate(c, 1)
    rows, episode = deepcopy(saved(c)['entries']), c.session.episode_id
    c.stop_workers()
    c.session.stop.set()
    assert c.work.wait(5)
    before = len(frames)
    restarted = PlaylistRadio(c.ctx)
    c.ctx.radio = restarted
    state = restarted.join()
    assert state['active'] and state['episode_id'] == episode and state['position'] == 1
    settled(restarted)
    assert saved(restarted)['entries'] == rows
    assert not any(frame['type'] == 'navigate' for frame in frames[before:])


def test_chosen_seed_outside_prepared_pool_keeps_its_recording_identity(poc):
    c, *_ = poc
    source = c.ctx.store.tracks.upsert_track('v40', 'Outside', 'Artist', '', 200)
    key = c.ctx.store.tracks.catalog_subject(source)['identity_key']
    assert c.start('v40')['ok']
    assert saved(c)['entries'][0]['identity_key'] == key


def test_short_catalog_continues_by_replaying_oldest_played_track(poc):
    c, _, _, _, pool = poc
    del pool[2:]
    assert c.start()['ok']
    _wait_for(lambda: len(saved(c)['entries']) == 2 and not c.session.directions_worker_active,
              'On Air reader jobs did not fill the two-track catalog', timeout=15)
    assert c.work.wait(5)
    # Before playback starts and while song 0 is playing, song 0 is not replayed.
    assert [row['identity_key'] for row in saved(c)['entries']] == [pool[0]['key'], pool[1]['key']]
    assert c.rotate_recording(c.session.episode_id, saved(c)['entries'][0]['id'])['ok']
    assert c.work.wait(5)
    assert [row['identity_key'] for row in saved(c)['entries']] == [pool[0]['key'], pool[1]['key']]
    # Once song 1 plays, oldest played track (song 0) is replayed without back-to-back repeat.
    assert c.rotate_recording(c.session.episode_id, saved(c)['entries'][1]['id'])['ok']
    _wait_for(lambda: len(saved(c)['entries']) == 3 and not c.session.directions_worker_active,
              'On Air reader jobs did not replay oldest played track', timeout=15)
    assert c.work.wait(5)
    rows = saved(c)['entries']
    assert len(rows) == 3
    assert [row['identity_key'] for row in rows] == [pool[0]['key'], pool[1]['key'], pool[0]['key']]
    assert 'exhausted' not in c.status()


def test_stop_during_preparation_prevents_session_adoption(poc, monkeypatch):
    c, _, frames, *_ = poc
    prepare = c.recordings.start

    def stopped(*args, **kwargs):
        prepared = prepare(*args, **kwargs)
        c.stop()
        return prepared

    monkeypatch.setattr(c.recordings, 'start', stopped)
    assert not c.start()['ok']
    assert c.session is None and not c.launch_requests
    assert not frames


def test_real_three_track_library_rotates_replays_and_handles_replay_clicks(store):
    from fastapi.testclient import TestClient
    from tests.test_playlist_mirroring import MirrorClient
    from yt_playlist.web.app import create_app

    account = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.upsert_playlist(account, 'LIBRARY', 'Library', 3, 'hash', 1)
    entries = []
    for index in range(3):
        vid = f'vid0000000{index}'
        tid = store.tracks.upsert_track(vid, f'Song {index}', f'Artist {index}', '', duration_s=180, available=True)
        entries.append(tid)
    store.playlists.set_playlist_tracks(playlist, entries)

    app = create_app(store, lambda: {account: MirrorClient()}, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        seed = next(row for row in store.radio_catalog.starter_library_tracks(600)
                    if row['video_id'] == 'vid00000000')
        started = radio.start(recording_key=seed['key'])
        assert started['ok']
        settled(radio)

        # Advance through positions 0 -> 3; replay must rotate all 3 tracks with no back-to-back repeats.
        for pos in range(4):
            rotate(radio, pos)
            videos = [t['video_id'] for t in radio.session.tracks]
            assert len(videos) >= pos + 3
            assert all(videos[i] != videos[i - 1] for i in range(1, len(videos))), videos
            status = radio.status()
            active = next(b for b in status['directions'] if b['active'])
            active_keys = [t['key'] for t in active['tracks']]
            assert len(active_keys) == len(set(active_keys)), active_keys
            assert active['tracks']

        # Clicking a _radio_replay song in an alternative stream must play that exact song.
        status = radio.status()
        alt = next(b for b in status['directions'] if not b['active'] and b['tracks'])
        queued_future = {t['key'] for t in radio.session.tracks[radio.session.position + 1:]}
        target_song = next((t for t in alt['tracks'] if t['key'] not in queued_future), alt['tracks'][0])
        before_pos = radio.session.position
        result = radio.select(alt['id'], status['menu_id'], recording_key=target_song['key'])
        assert result['ok'], result
        assert result['entries'][0]['title'] == target_song['title']
        assert len(radio.session.tracks) >= before_pos + 2
        settled(radio)

        # Clicking an alternative stream heading whose tracks are replays must append its head and tail cleanly.
        status = radio.status()
        other = next(b for b in status['directions'] if not b['active'] and b['tracks'])
        heading_result = radio.select(other['id'], status['menu_id'])
        assert heading_result['ok'], heading_result
        tail = [t['video_id'] for t in radio.session.tracks[max(0, radio.session.position):]]
        assert len(tail) >= 3
        assert all(tail[i] != tail[i - 1] for i in range(1, len(tail))), tail
        assert tail[1] == other['tracks'][0]['video_id']
        settled(radio)
