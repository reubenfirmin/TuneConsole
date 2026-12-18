"""Recurring application readers enrich On Air without controlling playback."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event, current_thread

from tests.derived_rating_support import seed_dislike, seed_like
from tests.test_radio_queue_rotation import _start, queue_radio, rotation_library, silent_extension  # noqa: F401


def test_slow_metadata_reader_keeps_writer_and_stop_available(queue_radio, monkeypatch):
    h = queue_radio
    _start(h)
    s = h.radio.session
    s.seen_menus.add('visible')
    s.candidates_checked_at = float('inf')
    entered, release = Event(), Event()
    model = s.candidates.planning_model()
    refresh = type(model).refresh_metadata
    calls = []

    def held(candidates, tracks):
        calls.append(current_thread().name)
        entered.set()
        assert release.wait(10)
        return refresh(candidates, tracks)

    monkeypatch.setattr(type(model), 'refresh_metadata', held)
    with ThreadPoolExecutor(1) as requests:
        maintaining = requests.submit(h.radio._maintain_recordings, s)
        try:
            assert entered.wait(5)
            assert h.radio.work.submit(lambda: 'available').result(2) == 'available'
            assert h.client.post('/radio/stop', json={}).json()['ok']
            assert s.stop.is_set()
        finally:
            release.set()
        maintaining.result(10)
    assert calls and all(name.startswith('worker-reader') for name in calls)
    assert h.radio.session is s and s.stop.is_set()


def test_metadata_updates_visible_and_heard_rows_without_changing_saved_audio(queue_radio, monkeypatch):
    h = queue_radio
    _start(h)
    s = h.radio.session
    saved = h.store.playlists.device_playlist(s.local_id)
    assert h.client.post('/radio/rotate', json={
        'episode_id': s.episode_id, 'occurrence_id': saved['entries'][0]['id']}).json()['ok']
    assert h.radio.work.wait(10)
    s.seen_menus.add('visible')
    s.candidates_checked_at = float('inf')
    before_queue = deepcopy(h.store.playlists.device_playlist(s.local_id)['entries'])
    before_audio = [(track['key'], track.get('video_id'), track.get('local_id')) for track in s.tracks]
    before_commands = list(h.frames)
    details = h.store.radio_catalog.recording_details

    def enriched(keys):
        return {key: {**row, 'genre': 'Ambient', 'year': '2001', 'duration': 245,
                      'video_id': 'another-catalog-representative', 'local_id': 'another-file'}
                for key, row in details(keys).items()}

    monkeypatch.setattr(h.store.radio_catalog, 'recording_details', enriched)
    h.radio._maintain_recordings(s)

    assert s.metadata_revision == 1
    assert s.heard and s.heard[-1]['year'] == '2001'
    assert all(track['genre'] == 'Ambient' and track['duration'] == 245 for track in s.tracks)
    assert [(track['key'], track.get('video_id'), track.get('local_id')) for track in s.tracks] == before_audio
    assert h.store.playlists.device_playlist(s.local_id)['entries'] == before_queue
    assert h.frames == before_commands


def test_recurring_feedback_applies_likes_and_exclusions_without_player_reports(queue_radio):
    h = queue_radio
    _start(h)
    s = h.radio.session
    s.candidates_checked_at = float('inf')
    current = deepcopy(s.tracks[0])
    saved = deepcopy(h.store.playlists.device_playlist(s.local_id)['entries'])
    cached = {track['key']: track for branch in s.directions.slots for track in branch['tracks']}
    liked, blocked = list(cached.values())[:2]
    now = s.started_at + 10
    h.radio.ctx.now_fn = lambda: now
    seed_like(h.store, liked['key'], now - 1, provenance='action')
    seed_dislike(h.store, blocked['key'], now + 3600, now - 1)
    # Saving evidence does not synchronously invoke any On Air operation.
    assert liked['key'] not in s.directions.feedback
    assert blocked['video_id'] not in s.directions.blocked

    s.feedback_checked_at = 0
    h.radio._maintain_recordings(s)
    assert h.radio.work.wait(10)
    assert s.directions.feedback[liked['key']] == .45
    assert blocked['video_id'] in s.directions.blocked
    assert blocked['key'] in s.candidates.blocked
    assert all(track['key'] != blocked['key']
               for branch in s.directions.slots for track in branch['tracks'])
    assert s.tracks[0] == current and s.position == -1 and s.heard == []
    assert h.store.playlists.device_playlist(s.local_id)['entries'] == saved
    assert h.bridge.now_playing is None
    before = deepcopy(s.directions.slots)
    feedback = dict(s.directions.feedback)
    s.feedback_checked_at = 0
    h.radio._maintain_recordings(s)
    assert h.radio.work.wait(5)
    assert s.directions.feedback == feedback and s.directions.slots == before


def test_recurring_skip_feedback_uses_app_recording_starts_and_saved_account(queue_radio):
    h = queue_radio
    _start(h)
    s = h.radio.session
    s.candidates_checked_at = float('inf')
    saved = h.store.playlists.device_playlist(s.local_id)
    mirror = h.store.youtube.mirror_state(s.local_id)
    clock = [s.started_at + 1]
    h.radio.ctx.now_fn = lambda: clock[0]
    for index in (0, 1):
        assert h.client.post('/radio/rotate', json={
            'episode_id': s.episode_id, 'occurrence_id': saved['entries'][index]['id']}).json()['ok']
        assert h.radio.work.wait(10)
        clock[0] += 5
    previous, current = s.heard[-2:]
    assert previous['key'] in s.starts and previous['video_id'] not in s.starts
    # A different account and a different playlist cannot teach this session.
    other = h.store.accounts.upsert_account('Other', 'other-account', False)
    for account, playlist in ((other, mirror['provider_playlist_id']),
                              (mirror['account_id'], 'ANOTHER_PLAYLIST')):
        h.store.player_events.record_player_event(account, 'track_exit', previous['video_id'],
            20, 180, playlist, None, clock[0])
    s.feedback_checked_at = 0
    h.radio._maintain_recordings(s)
    assert previous['key'] not in s.directions.feedback

    h.store.player_events.record_player_event(mirror['account_id'], 'track_exit', previous['video_id'],
        20, 180, mirror['provider_playlist_id'], None, clock[0])
    # The current app slot remains current even if an exit report arrives early.
    h.store.player_events.record_player_event(mirror['account_id'], 'track_exit', current['video_id'],
        20, 180, mirror['provider_playlist_id'], None, clock[0])
    before = (s.position, s.transition, deepcopy(s.heard))
    s.feedback_checked_at = 0
    h.radio._maintain_recordings(s)
    assert h.radio.work.wait(10)
    assert s.directions.feedback[previous['key']] == -.18
    assert current['key'] not in s.directions.feedback
    assert (s.position, s.transition, s.heard) == before
    s.feedback_checked_at = 0
    h.radio._maintain_recordings(s)
    assert s.directions.feedback[previous['key']] == -.18


def test_slow_feedback_reader_keeps_writer_and_stop_available(queue_radio, monkeypatch):
    from yt_playlist.controllers.radio_inputs import RadioInputs

    h = queue_radio
    _start(h)
    s = h.radio.session
    s.candidates_checked_at = float('inf')
    entered, release = Event(), Event()
    feedback = RadioInputs.feedback

    def held(inputs, started_at, now):
        assert current_thread().name.startswith('worker-reader')
        entered.set()
        assert release.wait(10)
        return feedback(inputs, started_at, now)

    monkeypatch.setattr(RadioInputs, 'feedback', held)
    with ThreadPoolExecutor(1) as requests:
        maintaining = requests.submit(h.radio._maintain_recordings, s)
        try:
            assert entered.wait(5)
            assert h.radio.work.submit(lambda: 'available').result(2) == 'available'
            assert h.client.post('/radio/stop', json={}).json()['ok']
        finally:
            release.set()
        maintaining.result(10)
    assert s.stop.is_set() and s.directions.feedback == {}
