"""Exercise On Air's ordinary playlist through the actual /play handoff."""
from copy import deepcopy
import threading
import time
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from tests.test_local_source_storage import snapshot
from tests.test_playlist_mirroring import MirrorClient, SubstitutingMirror, _playlist, _video, settle_mirror
from yt_playlist.web.app import create_app
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN


class DelayedMirror(MirrorClient):
    """Accept writes immediately, then expose the pre-write sequence briefly."""

    stale_reads = 0
    stale = None

    def create_playlist(self, title, description, *, video_ids=None):
        identity = super().create_playlist(title, description, video_ids=video_ids)
        if video_ids:
            self.stale = {**super().get_playlist(identity), 'tracks': [], 'trackCount': 0}
            self.stale_reads = 6
        return identity

    def add_playlist_items(self, identity, videos, *, duplicates=False):
        before = self.get_playlist(identity)
        result = super().add_playlist_items(identity, videos, duplicates=duplicates)
        self.stale = before
        self.stale_reads = 6
        return result

    def get_playlist(self, identity, limit=None):
        if self.stale_reads:
            self.stale_reads -= 1
            return deepcopy(self.stale)
        return super().get_playlist(identity, limit=limit)


CONTEXT_FIELDS = [('playlistId', 'occurrenceId'), (), ('playlistId',), ('occurrenceId',)]
CONTEXT_NAMES = ['complete', 'omitted', 'playlist-only', 'occurrence-only']


def _next_from(rows):
    ordered = tuple(rows)
    return lambda view: next((row for row in ordered
                              if row['key'] not in {track['key'] for track in view.selected}), None)


def _wait_prepared(radio):
    # A yielded calculation or parallel mirror publish can be scheduled between
    # admitted Activity turns. Wait until directions, fills, membership publish,
    # and queued coordinator work have all settled.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        radio.work.wait(.05)
        session = radio.session
        if (not session.directions_worker_active
                and not radio.queue.filling(session)
                and not getattr(session, 'membership_publishing', False)
                and radio.work.wait(.02)):
            break
        time.sleep(.01)
    assert not radio.session.directions_worker_active
    assert not radio.queue.filling(radio.session)
    assert not getattr(radio.session, 'membership_publishing', False)
    return True


@pytest.mark.parametrize('opener', ['dual-source', 'local-only', 'unavailable-youtube'])
def test_on_air_prefers_youtube_after_selection_and_prepares_it_during_a_local_opener(
        store, tmp_path, monkeypatch, opener):
    from yt_playlist.core.music_api_contract import CreateMusicPlaylist
    from yt_playlist.repos import track_sources
    from yt_playlist.composition.music_api_composition import music_api

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    local = store.conn.execute("SELECT id,recording_id FROM track_sources WHERE local_id='local-file-0'").fetchone()
    account = store.accounts.upsert_account('main', None, True)
    for video in ('preferred-one', 'preferred-two', 'preferred-three', 'preferred-four'):
        store.tracks.upsert_track(video, video, video, duration_s=180, available=True)
    if opener != 'local-only':
        with store.conn:
            track_sources.reassign(store.conn, 'preferred-one', local['recording_id'])
            store.conn.execute('UPDATE track_sources SET playback_preferred=(id=?) WHERE recording_id=?',
                               (local['id'], local['recording_id']))
        if opener == 'unavailable-youtube':
            store.tracks.upsert_track('preferred-one', 'preferred-one', 'preferred-one', available=False)
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        api = music_api(ctx)
        rows = store.radio_catalog.starter_library_tracks(600)
        seed = next(row for row in rows if row['recording_id'] == local['recording_id'])
        by_video = {row['video_id']: row for row in rows if row['video_id']}
        successors = [by_video[f'preferred-{name}'] for name in ('two', 'three', 'four')]
        monkeypatch.setattr(ctx.radio.policy, 'next_track', lambda view: next(
            (row for row in successors if row['key'] not in {track['key'] for track in view.selected}), None))
        started = ctx.radio.start(recording_key=seed['key'])
        assert started['ok'] and _wait_prepared(ctx.radio)
        first = started['entries'][0]
        expected_source = 'youtube' if opener == 'dual-source' else 'local'
        assert first['source'] == expected_source
        assert first['recordingId'] == local['recording_id']
        # Dispatch re-resolves the occurrence, rather than trusting the queue's
        # saved source ID. It must apply the same policy as initial selection.
        resolved = client.get(f'/playback/playlist/{started["local_id"]}/{first["occurrenceId"]}').json()['entry']
        assert resolved['source'] == expected_source
        assert ctx.radio.rotate_recording(started['episode_id'], first['occurrenceId'])['ok']
        _wait_prepared(ctx.radio)
        saved = store.playlists.device_playlist(started['local_id'])
        assert [item['recording_id'] for item in saved['entries']] == [
            local['recording_id'], by_video['preferred-two']['recording_id'], by_video['preferred-three']['recording_id']]
        if opener == 'dual-source':
            # The old auto-saved local source and preferred flag are both
            # present; neither may override On Air's playback policy.
            assert saved['entries'][0]['track_source_id'] == local['id']
        # Prepare YouTube while the local opener is still current, before any
        # /play request can create a mirror as a side effect of handoff.
        if expected_source == 'local':
            assert [item['videoId'] for item in remote.playlists['PL_MIRROR_1']['tracks']] == [
                'preferred-two', 'preferred-three']
        # Source-policy coverage below checks an already available native
        # context. Reconciliation now finishes on a separate reader after
        # preparation; unconfirmed dispatch is covered by the held-provider
        # playback tests and must remain free to send the selected video.
        _settle(client, store, started['local_id'], {account: remote})
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
            if expected_source == 'youtube':
                _, query = _dispatch(client, extension, first)
                assert query == {'v': ['preferred-one'], 'list': ['PL_MIRROR_1'], 'index': ['0']}
            following = ctx.radio.recording_transition(started['episode_id'], first['occurrenceId'], advance=True)
            second, = following['entries']
            assert second['source'] == 'youtube' and second['videoId'] == 'preferred-two'
            _, query = _dispatch(client, extension, second, continuation=True)
            assert query == {'v': ['preferred-two'], 'list': ['PL_MIRROR_1'],
                             'index': ['1' if expected_source == 'youtube' else '0']}
            assert ctx.radio.rotate_recording(started['episode_id'], second['occurrenceId'])['ok']
            _wait_prepared(ctx.radio)
            # This fixture disables the recurring worker. Run the maintenance
            # wake that publishes appended songs independently of dispatch.
            ctx.radio.playback.sync(ctx.radio._delivery(ctx.radio.session))
            assert [item['videoId'] for item in remote.playlists['PL_MIRROR_1']['tracks']] == (
                ['preferred-one'] if expected_source == 'youtube' else []) + [
                    'preferred-two', 'preferred-three', 'preferred-four']
            assert remote.creations == 1


def test_saved_playlist_native_occurrence_is_shared_by_status_and_end_observation(store):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'saved-repeat', 'saved-repeat', 'saved-last')
    remote = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: remote}) == 'confirmed'
    saved = store.playlists.device_playlist(playlist)
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        bridge = app.state.ctx.bridge
        playing = dict(video_id='saved-repeat', playback_id='a' * 32,
            output_ready=True, paused=False, brand_known=True, brand_id='',
            playlist_ytm_id='PL_MIRROR_1', queue_item={'index': 1})
        bridge.observe_player(playing)
        with client.websocket_connect('ws://localhost/live/ws') as ws:
            entry = ws.receive_json()['state']['now_playing']['queue_entry']
            assert entry == {'playlistId': playlist, 'occurrenceId': saved['entries'][1]['id'],
                             'source': 'youtube', 'videoId': 'saved-repeat',
                             'actualRecordingId': store.tracks.recording_for_source('saved-repeat')}
            for invalid in ({'brand_id': 'other-account'}, {'brand_known': False},
                            {'playlist_ytm_id': 'other-playlist'}, {'queue_item': {'index': 2}},
                            {'queue_item': {}}, {'paused': True}, {'ended': True},
                            {'output_ready': False}, {'muted': True}, {'tab_muted': True}):
                bridge.observe_player({**playing, **invalid})
                assert ws.receive_json()['state']['now_playing'].get('queue_entry') is None, invalid
        assert store.playlists.device_playlist(playlist) == saved


@pytest.mark.parametrize('confirmed', [False, True])
def test_saved_playlist_adopts_the_observed_counterpart_without_changing_saved_sources(store, confirmed):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'original-first', 'original-second')
    remote = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: remote}) == 'confirmed'
    if not confirmed:
        from yt_playlist.repos.playlist_mirrors import write_mirror_baseline
        with store.conn.atomic():
            write_mirror_baseline(store.conn, playlist, None)
            store.conn.execute('UPDATE playlists SET mirror_baseline_revision=NULL WHERE id=?', (playlist,))
    saved = store.playlists.device_playlist(playlist)
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        bridge = app.state.ctx.bridge
        bridge.now_playing = dict(video_id='sounding-counterpart', playback_id='a' * 32,
            output_ready=True, paused=False, brand_known=True, brand_id='',
            playlist_ytm_id='PL_MIRROR_1', queue_item={
                'playlist': 'PL_MIRROR_1', 'video_id': 'original-second', 'index': 1})
        bridge.now_playing_seen_at = time.monotonic()
        entry = client.get('/bridge/status').json()['now_playing']['queue_entry']
        assert entry == {'playlistId': playlist, 'occurrenceId': saved['entries'][1]['id'],
                         'source': 'youtube', 'videoId': 'sounding-counterpart', 'actualRecordingId': None}
        for item in ({'playlist': 'foreign', 'video_id': 'original-second', 'index': 1},
                     {'playlist': 'PL_MIRROR_1', 'video_id': 'unsaved', 'index': 1}):
            bridge.now_playing['queue_item'] = item
            assert client.get('/bridge/status').json()['now_playing'].get('queue_entry') is None
        assert store.playlists.device_playlist(playlist) == saved


def test_native_repeat_is_identified_by_its_confirmed_occurrence_through_status(store, monkeypatch):
    """The next saved occurrence may deliberately use the current video again."""
    from tests.home_fixture_support import returning_listener

    returning_listener(store, 'radio')
    account = store.accounts.upsert_account('main', None, True)
    original = _playlist(store, account, 'repeated-native', 'repeated-native', 'after-repeat')
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        monkeypatch.setattr(radio.policy, 'next_track', lambda _: None)
        started = client.post('/radio/start', json={
            'playlist_id': original, 'launch_id': 'review-native-repeat',
        }).json()
        assert started['ok'], started
        saved = store.playlists.device_playlist(started['local_id'])
        first, repeated, after = saved['entries']
        assert first['id'] != repeated['id']
        assert first['recording_id'] == repeated['recording_id'] != after['recording_id']
        assert settle_mirror(store.youtube, started['local_id'], {account: remote}) == 'confirmed'
        context = store.youtube.occurrence_playback_context(
            started['local_id'], first['id'], 'repeated-native')
        assert radio.rotate_recording(started['episode_id'], first['id'])['ok']
        bridge = app.state.ctx.bridge
        bridge.now_playing = dict(video_id='repeated-native', playback_id='a' * 32,
            output_ready=True, paused=False, brand_known=True, brand_id='',
            playlist_ytm_id=context['provider_id'], queue_item={'index': 0})
        # Status identifies current output even when the backend is already
        # caught up; retained browsers can still trail it. Reading cannot advance.
        assert client.get('/bridge/status').json()['now_playing']['queue_entry']['occurrenceId'] == first['id']
        assert radio.session.position == 0
        bridge.now_playing['queue_item'] = {}
        assert client.get('/bridge/status').json()['now_playing'].get('queue_entry') is None
        # The same document and video at index one identifies the second play.
        bridge.now_playing['queue_item'] = {'index': 1}
        observed = client.get('/bridge/status').json()['now_playing']
        assert observed.get('queue_entry', {}).get('occurrenceId') == repeated['id'], {
            'native_index': observed['queue_item']['index'], 'video': observed['video_id'],
            'returned_entry': observed.get('queue_entry'), 'expected_occurrence': repeated['id'],
            'saved_occurrences': [row['id'] for row in saved['entries']],
            'heard_position': radio.session.position,
        }
        assert radio.session.position == 0
        for _ in range(2):
            assert radio.rotate_recording(started['episode_id'], repeated['id'])['ok']
        assert radio.session.position == 1 and radio.session.transition == 1
        assert len(radio.session.heard) == 2
        assert store.playlists.device_playlist(started['local_id'])['entries'] == saved['entries']


def test_application_rotation_refills_once_and_native_status_identifies_the_exact_song(store, monkeypatch):
    from yt_playlist.web.context import Ctx

    account = store.accounts.upsert_account('main', None, True)
    for index in range(5):
        store.tracks.upsert_track(f'autoplay-{index}', f'Song {index}', f'Artist {index}',
                                  duration_s=180, available=True)
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        radio = ctx.radio
        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        monkeypatch.setattr(radio.policy, 'next_track', _next_from(rows[f'autoplay-{index}'] for index in range(1, 5)))
        started = radio.start(recording_key=rows['autoplay-0']['key'])
        _wait_prepared(radio)
        _settle(client, store, started['local_id'], {account: remote})
        radio.rotate_recording(started['episode_id'], started['entries'][0]['occurrenceId'])
        assert _wait_prepared(radio)
        writes = remote.writes
        playing = dict(video_id='autoplay-1', playback_id='a' * 32, output_ready=True, paused=False,
                       brand_known=True, brand_id='', playlist_ytm_id='PL_MIRROR_1')
        commands = Ctx.playback_commands(ctx)
        entry = commands.native_radio_entry(playing)
        assert entry['recordingId'] == rows['autoplay-1']['recording_id']
        for invalid in ({'brand_id': 'some-other-account'}, {'brand_known': False},
                        {'playlist_ytm_id': 'other-playlist'}, {'paused': True}, {'output_ready': False},
                        {'ended': True}, {'muted': True}, {'tab_muted': True}):
            assert commands.native_radio_entry({**playing, **invalid}) is None, invalid
        # The actual unique source owns identity despite a lagging slot or a
        # missed earlier observation. Resolution itself does not invent listens.
        assert commands.native_radio_entry({**playing, 'queue_item': {'index': 0}}) == entry
        assert commands.native_radio_entry({**playing, 'video_id': 'autoplay-2'})['videoId'] == 'autoplay-2'
        assert commands.native_radio_entry({**playing, 'video_id': 'autoplay-2',
                                            'correcting_queue': True}) is None
        assert radio.session.position == 0 and len(radio.session.heard) == 1
        for _ in range(2):
            assert radio.rotate_recording(started['episode_id'], entry['occurrenceId'])['ok']
        assert _wait_prepared(radio)
        assert radio.session.position == 1 and radio.session.transition == 1
        assert [track['key'] for track in radio.session.heard] == [
            rows[f'autoplay-{index}']['key'] for index in range(2)]
        assert len(store.playlists.device_playlist(started['local_id'])['entries']) == 4
        _settle(client, store, started['local_id'], {account: remote})
        assert remote.creations == 1 and remote.writes == writes + 1


@pytest.mark.parametrize('reason', [None, '', 'startup_timeout', 'buffering'])
def test_unconfirmed_startup_cannot_advance_a_playing_radio_occurrence(store, monkeypatch, caplog, reason):
    account = store.accounts.upsert_account('main', None, True)
    for index in range(5):
        store.tracks.upsert_track(f'playing-{index}', f'Song {index}', f'Artist {index}',
                                  duration_s=180, available=True)
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        successors = [rows[f'playing-{index}'] for index in range(1, 5)]
        monkeypatch.setattr(radio.policy, 'next_track', lambda view: next(
            (row for row in successors if row['key'] not in {track['key'] for track in view.selected}), None))
        started = radio.start(recording_key=rows['playing-0']['key'])
        first = started['entries'][0]
        radio.rotate_recording(started['episode_id'], first['occurrenceId'])
        assert _wait_prepared(radio)
        before = store.playlists.device_playlist(started['local_id'])
        # Planning can hydrate artist credits without adding or advancing a listen.
        heard = [(track['key'], track['video_id']) for track in radio.session.heard]
        # A retained browser can still send the old 30-second timeout request.
        # Neither that request nor its retry establishes an unplayable song.
        with caplog.at_level('INFO'):
            for _ in range(2):
                response = client.post('/radio/continue', json={
                    'episode_id': started['episode_id'], 'occurrence_id': first['occurrenceId'],
                    'unplayed': True, 'unplayed_reason': reason,
                }).json()
                assert not response['ok'] and response['entries'] == []
        assert 'unsupported unplayed reason' in caplog.text
        assert radio.session.position == 0
        assert [(track['key'], track['video_id']) for track in radio.session.heard] == heard
        assert not any(track.get('unplayed') for track in radio.session.tracks)
        assert store.playlists.device_playlist(started['local_id']) == before
        # Normal completion/explicit Next still advances exactly once.
        continued = client.post('/radio/continue', json={
            'episode_id': started['episode_id'], 'occurrence_id': first['occurrenceId'],
        }).json()
        assert continued['ok'] and continued['entries'][0]['videoId'] == 'playing-1'
        retried = client.post('/radio/continue', json={
            'episode_id': started['episode_id'], 'occurrence_id': first['occurrenceId'],
        }).json()
        assert retried['ok'] and retried['entries'] == continued['entries']
        assert [(track['key'], track['video_id']) for track in radio.session.heard] == heard


def test_native_output_after_consecutive_unplayed_occurrences_can_be_highlighted(store, monkeypatch, caplog):
    from yt_playlist.web.context import Ctx

    account = store.accounts.upsert_account('main', None, True)
    for index in range(7):
        store.tracks.upsert_track(f'failed-{index}', f'Song {index}', f'Artist {index}',
                                  duration_s=180, available=True)
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        monkeypatch.setattr(radio.policy, 'next_track', _next_from(rows[f'failed-{index}'] for index in range(1, 7)))
        started = radio.start(recording_key=rows['failed-0']['key'])
        radio.rotate_recording(started['episode_id'], started['entries'][0]['occurrenceId'])
        assert _wait_prepared(radio)
        second = radio.recordings.entries(radio.session, position=1, count=1)[0]
        with caplog.at_level('INFO'):
            third, = client.post('/radio/continue', json={
                'episode_id': started['episode_id'], 'occurrence_id': second['occurrenceId'],
                'unplayed': True, 'unplayed_reason': 'media_unsupported',
            }).json()['entries']
        assert 'media_unsupported' in caplog.text
        pending = radio.recording_transition(started['episode_id'], third['occurrenceId'],
                                              advance=True, unplayed=True, unplayed_reason='media_decode')
        if not pending['ok']:
            assert pending['entries'] == []
            _wait_prepared(radio)
            pending = radio.recording_transition(started['episode_id'], third['occurrenceId'],
                                                advance=True, unplayed=True, unplayed_reason='media_decode')
        fourth, = pending['entries']
        _settle(client, store, started['local_id'], {account: remote})
        assert radio.session.position == 0
        assert [track['key'] for track in radio.session.heard] == [rows['failed-0']['key']]
        commands = Ctx.playback_commands(app.state.ctx)
        playing = dict(video_id='failed-3', playback_id='a' * 32, output_ready=True, paused=False,
                       brand_known=True, brand_id='', playlist_ytm_id='PL_MIRROR_1')
        assert commands.native_radio_entry(playing)['occurrenceId'] == fourth['occurrenceId']
        # Missing an earlier observation must not veto actual current output.
        # It also must not manufacture a listen for that intervening song.
        radio.session.tracks[2].pop('unplayed')
        assert commands.native_radio_entry(playing)['occurrenceId'] == fourth['occurrenceId']
        radio.session.tracks[2]['unplayed'] = True
        assert radio.rotate_recording(started['episode_id'], fourth['occurrenceId'])['ok']
        assert radio.session.position == 3
        assert [track['key'] for track in radio.session.heard] == [rows['failed-0']['key'], rows['failed-3']['key']]


def _dispatch(client, extension, entry, *, continuation=False, context_fields=('playlistId', 'occurrenceId')):
    request = {
        'url': f'https://music.youtube.com/watch?v={entry["videoId"]}',
        'mixed': True, 'generated': True, 'continuation': continuation,
    }
    request.update({field: entry[field] for field in context_fields})
    response = client.post('/play', json=request).json()
    assert response['ok'], response
    frame = extension.receive_json()
    while frame == {'ping': 1} or frame.get('type') == 'radio-session':
        frame = extension.receive_json()
    assert frame['type'] == 'navigate'
    assert frame['playbackId'] == response['playback_id']
    assert frame['generatedSelection'] is True
    assert bool(frame.get('continuation')) == continuation
    return frame, parse_qs(urlparse(frame['url']).query)


def _wait_for_directions(radio):
    # The connected bridge owns other long-lived activity in these tests.
    # Wait for the planning worker rather than for the whole app to go idle.
    deadline = time.monotonic() + 10
    while radio.session.directions_worker_active and time.monotonic() < deadline:
        time.sleep(.01)
    assert not radio.session.directions_worker_active


def _settle(client, store, playlist, clients):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        result = client.app.state.ctx.work.start_worker(settle_mirror,
            args=(store.youtube, playlist, clients)).result(10)
        if result == 'confirmed':
            return
        time.sleep(.02)
    pytest.fail(f'Native publication did not complete: {result}')


def test_confirmed_on_air_seed_dispatch_does_not_wait_for_a_pending_append(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    for index in range(3):
        store.tracks.upsert_track(f'fast-{index}', f'Song {index}', f'Artist {index}',
                                  duration_s=180, available=True)
    provider = MirrorClient()
    app = create_app(store, lambda: {account: provider}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        monkeypatch.setattr(radio.policy, 'next_track', lambda _: None)
        seed = next(row for row in store.radio_catalog.starter_library_tracks(600)
                    if row['video_id'] == 'fast-0')
        started = radio.start(recording_key=seed['key'])
        _wait_prepared(radio)
        _settle(client, store, started['local_id'], {account: provider})
        saved = store.playlists.device_playlist(started['local_id'])
        store.playlists.edit_device_playlist(started['local_id'], saved['content_hash'], 'append',
                                             added=[_video(store, 'fast-1')])

        def unexpected_reconciliation(*args, **kwargs):
            pytest.fail('a confirmed seed must not wait for tail publication')

        monkeypatch.setattr(store.youtube, 'reconcile_mirror', unexpected_reconciliation)
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
            _, query = _dispatch(client, extension, started['entries'][0])
        assert query == {'v': ['fast-0'], 'list': ['PL_MIRROR_1'], 'index': ['0']}
        assert provider.creations == 1 and provider.writes <= 1


def test_saved_radio_playback_and_rotation_precede_busy_preparation(store, monkeypatch):
    from threading import Event, current_thread

    account = store.accounts.upsert_account('main', None, True)
    original = _playlist(store, account, 'priority-first', 'priority-second', 'priority-third', 'priority-fourth')
    provider = MirrorClient()
    app = create_app(store, lambda: {account: provider}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        monkeypatch.setattr(radio.policy, 'next_track', lambda _: None)
        started = radio.start(playlist_id=original)
        episode = started['episode_id']
        first, second, third, _ = started['entries']
        assert radio.rotate_recording(episode, first['occurrenceId'])['ok']
        assert _wait_prepared(radio)
        assert settle_mirror(store.youtube, started['local_id'], {account: provider}) == 'confirmed'
        saved = store.playlists.device_playlist(started['local_id'])
        entered, release = Event(), Event()
        writer_threads = []
        write = radio.persistence._write

        def record_write(*args, **kwargs):
            writer_threads.append(current_thread().name)
            return write(*args, **kwargs)

        monkeypatch.setattr(radio.persistence, '_write', record_write)

        def busy_preparation():
            entered.set()
            assert release.wait(10), 'playback waited for preparation'

        # Hold a reader calculation. The foreground writer remains available
        # for playback checkpoints while that calculation is still pending.
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
            pending = radio.work.coordinator.submit(busy_preparation)
            assert entered.wait(5)
            # Connection bookkeeping may have saved before this turn began.
            # No save can run during the held writer below.
            writer_threads.clear()
            try:
                for _ in range(2):
                    result = client.post('/radio/continue', json={
                        'episode_id': episode, 'occurrence_id': first['occurrenceId']}).json()
                    assert result['entries'] == [second]
                assert radio.session.position == 0 and len(radio.session.heard) == 1
                _, query = _dispatch(client, extension, second, continuation=True)
                assert query == {'v': ['priority-second'], 'list': ['PL_MIRROR_1'], 'index': ['1']}
                for _ in range(2):
                    rotated = radio.rotate_recording(episode, second['occurrenceId'])
                    assert rotated['ok'] and radio.session.position == 1
                assert len(radio.session.heard) == 2 and radio.session.transition == 1
                following = client.post('/radio/continue', json={
                    'episode_id': episode, 'occurrence_id': second['occurrenceId']}).json()
                assert following['entries'] == [third]
                assert radio.session.position == 1 and len(radio.session.heard) == 2
                assert not release.is_set() and not pending.done()
                radio.work.command(lambda: None)
                assert writer_threads and set(writer_threads) == {'worker-coordinator'}
                assert radio.persistence.load()['position'] == 1
                assert store.playlists.device_playlist(started['local_id']) == saved
                rejected = client.post('/radio/continue', json={
                    'episode_id': 'replaced-episode', 'occurrence_id': first['occurrenceId']}).json()
                assert not rejected['ok']
            finally:
                release.set()
                pending.result(5)
            radio.work.command(lambda: None)  # All admitted progress saves precede this command.
            checkpoint = radio.persistence.load()
            assert checkpoint['position'] == 1 and checkpoint['transition'] == 1
            assert [row['key'] for row in checkpoint['heard']] == [first['recordingKey'], second['recordingKey']]
            assert writer_threads and set(writer_threads) == {'worker-coordinator'}


@pytest.mark.parametrize('context_fields', CONTEXT_FIELDS, ids=CONTEXT_NAMES)
def test_on_air_prepares_two_forthcoming_songs_without_native_completion(store, monkeypatch, context_fields):
    account = store.accounts.upsert_account('main', None, True)
    for index in range(7):
        store.tracks.upsert_track(f'forward-{index}', f'Song {index}', f'Artist {index}',
                                  duration_s=180, available=True)
    remote = DelayedMirror() if len(context_fields) < 2 else MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        successors = [rows[f'forward-{index}'] for index in range(1, 7)]
        monkeypatch.setattr(radio.policy, 'next_track', lambda view: next(
            (row for row in successors if row['key'] not in {track['key'] for track in view.selected}), None))
        started = radio.start(recording_key=rows['forward-0']['key'])
        first = started['entries'][0]
        _wait_prepared(radio)
        saved = store.playlists.device_playlist(started['local_id'])
        assert [row['recording_id'] for row in saved['entries']] == [
            rows[f'forward-{index}']['recording_id'] for index in range(3)]
        assert radio.session.heard == []
        assert store.history.listening_window_plays(0, 10**12) == []

        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
            _settle(client, store, started['local_id'], {account: remote})
            _, initial = _dispatch(client, extension, first, context_fields=context_fields)
            assert initial == {'v': ['forward-0'], 'list': ['PL_MIRROR_1'], 'index': ['0']}
            assert [track['videoId'] for track in remote.playlists['PL_MIRROR_1']['tracks']] == [
                'forward-0', 'forward-1', 'forward-2']
            assert radio.session.position == -1 and radio.session.heard == []
            assert radio.rotate_recording(started['episode_id'], first['occurrenceId'])['ok']
            _wait_for_directions(radio)
            assert len(store.playlists.device_playlist(started['local_id'])['entries']) == 3
            next_entry, = radio.recording_transition(
                started['episode_id'], first['occurrenceId'], advance=True)['entries']
            radio.playback.sync(radio._delivery(radio.session))
            assert store.youtube.occurrence_playback_context(started['local_id'],
                next_entry['occurrenceId'], next_entry['videoId'], allow_pending_append=True), (
                    store.youtube.mirror_state(started['local_id']), remote.playlists)
            _, second = _dispatch(client, extension, next_entry, continuation=True,
                                  context_fields=context_fields)
            assert second == {'v': ['forward-1'], 'list': ['PL_MIRROR_1'], 'index': ['1']}
            assert [track['videoId'] for track in remote.playlists['PL_MIRROR_1']['tracks']] == [
                'forward-0', 'forward-1', 'forward-2']
            saved = store.playlists.device_playlist(started['local_id'])
            # Retry the same transition: return its existing successor and do
            # not consume another recommendation or grow the forward window.
            assert radio.recording_transition(started['episode_id'], first['occurrenceId'],
                                              advance=True)['entries'] == [next_entry]
            assert store.playlists.device_playlist(started['local_id']) == saved
            assert [row['key'] for row in radio.session.heard] == [rows['forward-0']['key']]
            assert radio.rotate_recording(started['episode_id'], next_entry['occurrenceId'])['ok']
            assert _wait_prepared(radio)
            assert [track['videoId'] for track in remote.playlists['PL_MIRROR_1']['tracks']] == [
                'forward-0', 'forward-1', 'forward-2', 'forward-3']
            history = list(radio.session.heard)
            assert radio.recording_transition(started['episode_id'], first['occurrenceId'],
                                              advance=True)['entries'] == [next_entry]
            assert radio.session.position == 1 and radio.session.transition == 1
            assert radio.session.heard == history
            assert remote.creations == 1


@pytest.mark.parametrize('request_kind', ['ordinary', 'different_song', 'explicit_playlist',
                                         'foreign_playlist', 'foreign_occurrence', 'invalid_playlist',
                                         'invalid_occurrence', 'stopped'])
def test_missing_ids_do_not_borrow_unrelated_on_air_context(store, monkeypatch, request_kind):
    account = store.accounts.upsert_account('main', None, True)
    for index in range(4):
        store.tracks.upsert_track(f'guard-{index}', f'Song {index}', f'Artist {index}',
                                  duration_s=180, available=True)
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        monkeypatch.setattr(radio.policy, 'next_track', _next_from(rows[f'guard-{index}'] for index in range(1, 3)))
        started = radio.start(recording_key=rows['guard-0']['key'])
        request = {'url': 'https://music.youtube.com/watch?v=guard-0', 'mixed': True, 'generated': True}
        if request_kind == 'ordinary':
            request['generated'] = False
        elif request_kind == 'different_song':
            request['url'] = 'https://music.youtube.com/watch?v=guard-3'
        elif request_kind == 'explicit_playlist':
            playlist = _playlist(store, account, 'other')
            request.update(playlistId=playlist, occurrenceId=store.playlists.device_playlist(playlist)['entries'][0]['id'])
        elif request_kind == 'foreign_playlist':
            request['playlistId'] = _playlist(store, account, 'guard-0')
        elif request_kind == 'foreign_occurrence':
            playlist = _playlist(store, account, 'guard-0')
            request['occurrenceId'] = store.playlists.device_playlist(playlist)['entries'][0]['id']
        elif request_kind == 'invalid_playlist':
            request['playlistId'] = str(started['local_id'])
        elif request_kind == 'invalid_occurrence':
            request['occurrenceId'] = str(started['entries'][0]['occurrenceId'])
        else:
            radio.stop(episode_id=started['episode_id'])
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
            response = client.post('/play', json=request).json()
            assert response['ok'], response
            frame = extension.receive_json()
            while frame == {'ping': 1} or frame.get('type') == 'radio-session':
                frame = extension.receive_json()
            assert 'list' not in parse_qs(urlparse(frame['url']).query)
            if request_kind in ('explicit_playlist', 'foreign_playlist'):
                assert frame['playlistContext'] == store.playlists.get_playlist(request['playlistId']).playlist_scope_id
                assert frame['playlistContext'] != store.playlists.get_playlist(started['local_id']).playlist_scope_id
            else:
                assert 'playlistContext' not in frame


@pytest.mark.parametrize('cancel', ['another_play', 'stop'])
@pytest.mark.parametrize('readback_ready', [False, True])
def test_retained_player_recovery_cannot_dispatch_after_a_new_user_action(store, monkeypatch, cancel, readback_ready):
    account = store.accounts.upsert_account('main', None, True)
    for index in range(3):
        store.tracks.upsert_track(f'cancel-{index}', f'Song {index}', f'Artist {index}',
                                  duration_s=180, available=True)
    remote = DelayedMirror()
    clients = {}
    app = create_app(store, lambda: clients, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        monkeypatch.setattr(ctx.radio.policy, 'next_track', _next_from(rows[f'cancel-{index}'] for index in range(1, 3)))
        started = ctx.radio.start(recording_key=rows['cancel-0']['key'])
        _wait_prepared(ctx.radio)
        publish_items = remote.ensure_playlist_items
        create_playlist = remote.create_playlist
        cancelled = []

        def trigger_cancel():
            if not cancelled:
                cancelled.append(len(sent))
                if cancel == 'another_play':
                    ctx.bridge.begin_playback_intent()
                else:
                    ctx.radio.stop(episode_id=started['episode_id'])

        def create_and_cancel(*args, **kwargs):
            identity = create_playlist(*args, **kwargs)
            if not readback_ready:
                trigger_cancel()
            return identity

        def ensure_and_cancel(identity, items, *, exact=False):
            result = publish_items(identity, items, exact=exact)
            if readback_ready and len(remote.playlists[identity]['tracks']) == 3:
                trigger_cancel()
            return result

        monkeypatch.setattr(remote, 'create_playlist', create_and_cancel)
        monkeypatch.setattr(remote, 'ensure_playlist_items', ensure_and_cancel)
        sent = []
        # Keep send_control's real playback-intent check, and observe only
        # frames that actually pass it and reach the connected transport.
        monkeypatch.setattr(ctx.bridge, '_queue_control', sent.append)
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}):
            response = client.post('/play', json={'url': 'https://music.youtube.com/watch?v=cancel-0',
                                                  'generated': True, 'mixed': True}).json()
            # The explicit Play owns the request before provider CRUD is
            # available. Cancellation during either readback state must keep
            # its completed mirror work from dispatching a later queue frame.
            clients[account] = remote
            deadline = time.monotonic() + 10
            while not cancelled and time.monotonic() < deadline:
                time.sleep(.01)
            assert ctx.work.wait(10)
        assert cancelled and response['ok'] is True
        assert sum(frame['type'] == 'navigate' for frame in sent) == 1
        assert sent[0]['type'] == 'navigate'
        # Stop can only release the queue. A newer Play owns its own queue.
        assert sent[cancelled[0]:] == ([{'type': 'radio-session', 'stop': True}] if cancel == 'stop' else [])
        assert remote.creations == 1
        assert [track['videoId'] for track in remote.playlists['PL_MIRROR_1']['tracks']] == [
            'cancel-0', 'cancel-1', 'cancel-2']
        assert store.history.listening_window_plays(0, 10**12) == []


def test_on_air_plays_before_delayed_readback_then_keeps_one_growing_queue(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    for index in range(5):
        store.tracks.upsert_track(f'delayed-{index}', f'Song {index}', f'Artist {index}',
                                  duration_s=180, available=True)
    remote = DelayedMirror()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        successors = [rows[f'delayed-{index}'] for index in range(1, 5)]
        monkeypatch.setattr(
            radio.policy,
            'next_track',
            lambda view: next(
                (t for t in successors if t['key'] not in {row['key'] for row in view.selected}),
                None,
            ),
        )
        started = radio.start(recording_key=rows['delayed-0']['key'])
        first = started['entries'][0]
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
            # Playlist-first launch creates the provider playlist immediately
            # without waiting on delayed YouTube readback.
            _, initial = _dispatch(client, extension, first)
            assert initial == {'v': ['delayed-0'], 'list': ['PL_MIRROR_1'], 'index': ['0']}
            assert store.youtube.mirror_state(started['local_id'])['mirror_attempt']
            _wait_prepared(radio)
            remote.stale_reads = 0
            _settle(client, store, started['local_id'], {account: remote})
            assert [track['videoId'] for track in remote.playlists['PL_MIRROR_1']['tracks']] == [
                'delayed-0', 'delayed-1', 'delayed-2']
            writes = remote.writes

            assert radio.rotate_recording(started['episode_id'], first['occurrenceId'])['ok']
            _wait_for_directions(radio)

            second, = radio.recording_transition(started['episode_id'], first['occurrenceId'],
                                                advance=True)['entries']
            # Confirm the earlier appended successor before selecting it.
            # Publication of the newly appended tail may still be pending.
            remote.stale_reads = 0
            radio.playback.sync(radio._delivery(radio.session))
            _, continued = _dispatch(client, extension, second, continuation=True)
            assert continued == {'v': ['delayed-1'], 'list': ['PL_MIRROR_1'], 'index': ['1']}
            assert radio.rotate_recording(started['episode_id'], second['occurrenceId'])['ok']
            _wait_prepared(radio)
            remote.stale_reads = 0
            _settle(client, store, started['local_id'], {account: remote})
            assert remote.writes == writes + 1
            assert [track['videoId'] for track in remote.playlists['PL_MIRROR_1']['tracks']] == [
                'delayed-0', 'delayed-1', 'delayed-2', 'delayed-3']
            # The current occurrence is confirmed in the unchanged prefix.
            # An unindexed append must not discard that playlist context.
            saved = store.playlists.device_playlist(started['local_id'])
            store.playlists.edit_device_playlist(started['local_id'], saved['content_hash'], 'append',
                                                 added=[_video(store, 'delayed-4')])
            assert store.youtube.reconcile_mirror(started['local_id'], {account: remote}) == 'pending_update'
            assert store.youtube.mirror_state(started['local_id'])['mirror_attempt']
            _, retried = _dispatch(client, extension, second, continuation=True)
            assert retried == continued
            assert remote.creations == 1 and remote.writes == writes + 2


def test_generated_queue_without_a_cloud_account_dispatches_each_saved_occurrence(store):
    playlist = store.playlists.create_device_playlist('First sounds',
        [_video(store, 'first'), _video(store, 'second')], generated=True)
    saved = store.playlists.device_playlist(playlist)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
            for index, (row, video) in enumerate(zip(saved['entries'], ('first', 'second'))):
                _, query = _dispatch(client, extension,
                    dict(playlistId=playlist, occurrenceId=row['id'], videoId=video), continuation=bool(index))
                assert query == {'v': [video]}
            assert not store.accounts.get_accounts()
            assert store.playlists.device_playlist(playlist) == saved


@pytest.mark.parametrize('disconnected', [False, True])
def test_mix_tape_plays_before_native_confirmation_and_recovers_one_complete_queue(store, disconnected):
    account = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.create_device_playlist('Chosen Mix Tape',
        [_video(store, 'first'), _video(store, 'second')], account_id=account, generated=True)
    saved = store.playlists.device_playlist(playlist)
    first, second = [dict(playlistId=playlist, occurrenceId=row['id'], videoId=video)
                     for row, video in zip(saved['entries'], ('first', 'second'))]
    remote = DelayedMirror()
    clients = {} if disconnected else {account: remote}
    app = create_app(store, lambda: clients, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
            _, query = _dispatch(client, extension, first)
            assert query == ({'v': ['first']} if disconnected else
                             {'v': ['first'], 'list': ['PL_MIRROR_1'], 'index': ['0']})
            clients[account] = remote
            remote.stale_reads = 0
            _settle(client, store, playlist, clients)
            _, query = _dispatch(client, extension, second, continuation=True)
            assert query == {'v': ['second'], 'list': ['PL_MIRROR_1'], 'index': ['1']}
            assert remote.creations == remote.writes == 1
            assert store.playlists.device_playlist(playlist) == saved


def test_ordinary_on_air_prepares_independently_of_native_output(store, monkeypatch):
    from tests.home_fixture_support import returning_listener

    returning_listener(store, 'radio')
    account = store.accounts.upsert_account('main', None, True)
    for index in range(4):
        _video(store, f'original-{index}')
    remote = SubstitutingMirror()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        successors = [rows[f'original-{index}'] for index in range(1, 4)]
        # Reader calculations can be superseded before publication. A picker
        # must return the same choice for the same queue, without consuming it.
        monkeypatch.setattr(radio.policy, 'next_track', lambda view: next(
            (row for row in successors if row['key'] not in {track['key'] for track in view.selected}), None))
        started = client.post('/radio/start', json={
            'recording_key': rows['original-0']['key'], 'launch_id': 'verified-music-substitute'}).json()
        assert started['ok'], started
        first, = started['entries']
        _wait_prepared(radio)
        assert radio.session.position == -1 and radio.session.heard == []
        assert any(branch['tracks'] for branch in radio.status()['directions'])
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
            frame, query = _dispatch(client, extension, first)
            assert query == {'v': ['original-0'], 'list': ['PL_MIRROR_1'], 'index': ['0']}
            _settle(client, store, started['local_id'], {account: remote})
            extension.send_json(dict(type='play', videoId='original-0', playbackId=frame['playbackId'],
                playlist='PL_MIRROR_1', brandKnown=True, brandId='', paused=False,
                videoVerified=True, metadataVerified=True, outputReady=True,
                queueItem={'videoId': 'original-0', 'playlist': 'PL_MIRROR_1', 'index': 0}))
            # Provider output only presents actual playback. The application
            # slot request separately commits its selected saved occurrence.
            assert radio.session.position == -1 and radio.session.heard == []
            assert radio.rotate_recording(started['episode_id'], first['occurrenceId'])['ok']
            assert radio.session.position == 0
            _wait_prepared(radio)
            assert len(radio.session.heard) == 1
            assert [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']][:3] == [
                'original-0', 'original-1', 'original-2']
            assert remote.creations == 1


def test_on_air_grows_one_youtube_playlist_across_local_songs_retry_and_resume(store, tmp_path, monkeypatch):
    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    account = store.accounts.upsert_account('main', None, True)
    for video in ('cloud-one', 'cloud-two', 'cloud-three'):
        store.tracks.upsert_track(video, video, video, duration_s=180, available=True)
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        rows = store.radio_catalog.starter_library_tracks(600)
        by_video = {row['video_id']: row for row in rows if row['video_id']}
        local = next(row for row in rows if row['local_id'])
        monkeypatch.setattr(radio.policy, 'next_track', _next_from((local, by_video['cloud-two'], by_video['cloud-three'])))
        started = radio.start(recording_key=by_video['cloud-one']['key'])
        assert started['ok'] and started['app_owned'] and _wait_prepared(radio)
        first, = started['entries']
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
            first_frame, query = _dispatch(client, extension, first)
            assert query == {'v': ['cloud-one'], 'list': ['PL_MIRROR_1'], 'index': ['0']}
            scope = store.playlists.get_playlist(started['local_id']).playlist_scope_id
            assert first_frame['playlistContext'] == scope

            def advance(entry):
                # Application rotation, including the local occurrence,
                # drives preparation independently of native observations.
                assert radio.rotate_recording(started['episode_id'], entry['occurrenceId'])['ok']
                _wait_prepared(radio)
                response = radio.recording_transition(started['episode_id'], entry['occurrenceId'], advance=True)
                assert response['ok'] and _wait_prepared(radio), response
                result, = response['entries']
                # A repeated end or lost HTTP response cannot append twice.
                assert radio.recording_transition(started['episode_id'], entry['occurrenceId'], advance=True)['entries'] == [result]
                return result

            local_entry = advance(first)
            assert local_entry['source'] == 'local'
            second = advance(local_entry)
            second_frame, query = _dispatch(client, extension, second, continuation=True)
            assert query == {'v': ['cloud-two'], 'list': ['PL_MIRROR_1'], 'index': ['1']}
            assert second_frame['playlistContext'] == scope
            assert first_frame['playbackId'] != second_frame['playbackId']
            third = advance(second)
            _, query = _dispatch(client, extension, third, continuation=True)
            assert query == {'v': ['cloud-three'], 'list': ['PL_MIRROR_1'], 'index': ['2']}
            saved = store.playlists.device_playlist(started['local_id'])
            assert [entry['recording_id'] for entry in saved['entries']] == [
                by_video['cloud-one']['recording_id'], local['recording_id'],
                by_video['cloud-two']['recording_id'], by_video['cloud-three']['recording_id']]
            assert [track['videoId'] for track in remote.playlists['PL_MIRROR_1']['tracks']] == [
                'cloud-one', 'cloud-two', 'cloud-three']
            assert remote.creations == 1

            # History reuses the same occurrence and provider queue, not a song mix.
            resumed = client.post('/radio/resume', json={'playlist_id': started['local_id'],
                'episode_id': started['episode_id'], 'position': 0}).json()
            assert resumed['ok']
            _, query = _dispatch(client, extension, resumed['entries'][0])
            assert query['list'] == ['PL_MIRROR_1'] and query['index'] == ['0']
            assert store.playlists.device_playlist(started['local_id']) == saved
            assert remote.creations == 1


@pytest.mark.parametrize('lost_reply', ['create', 'add'])
def test_playback_mirror_recovers_uncertain_writes_without_duplicates(store, lost_reply):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one')
    remote = MirrorClient()
    setattr(remote, f'fail_after_{lost_reply}', True)
    app = create_app(store, lambda: {account: remote}, background_work=False)
    saved = store.playlists.device_playlist(playlist)
    entry = {'playlistId': playlist, 'occurrenceId': saved['entries'][0]['id'], 'videoId': 'one'}
    with TestClient(app, base_url='http://localhost') as client:
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
            _, first = _dispatch(client, extension, entry)
            assert first == {'v': ['one']}  # Playback proceeds without waiting for the addition.
            # Let the background mirror write triggered by /play actually hit
            # the injected uncertain failure before recovery runs in _settle.
            deadline = time.monotonic() + 5
            while getattr(remote, f'fail_after_{lost_reply}') and time.monotonic() < deadline:
                time.sleep(.01)
            assert not getattr(remote, f'fail_after_{lost_reply}'), (
                f'background mirror write did not hit injected {lost_reply} failure before _settle')
            # Simulate the recurring mirror observation, independent of the
            # command. The next dispatch retains the same native playlist.
            _settle(client, store, playlist, {account: remote})
            _, confirmed = _dispatch(client, extension, entry)
            assert confirmed == {'v': ['one'], 'list': ['PL_MIRROR_1'], 'index': ['0']}
            assert remote.creations == 1
            assert [track['videoId'] for track in remote.playlists['PL_MIRROR_1']['tracks']] == ['one']
            assert store.playlists.device_playlist(playlist) == saved


def test_disconnected_mirror_does_not_block_playback_or_substitute_a_different_source(store):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one')
    occurrence = store.playlists.device_playlist(playlist)['entries'][0]['id']
    clients = {}
    app = create_app(store, lambda: clients, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
            entry = {'playlistId': playlist, 'occurrenceId': occurrence, 'videoId': 'one'}
            _, query = _dispatch(client, extension, entry)
            assert query == {'v': ['one']}
            remote = MirrorClient()
            clients[account] = remote
            _settle(client, store, playlist, clients)
            _, query = _dispatch(client, extension, entry)
            assert query['list'] == ['PL_MIRROR_1']
            _video(store, 'other-source')
            # A dispatch fallback can resolve a different source. It must not
            # open inside a mirror that contains only the original source.
            _, query = _dispatch(client, extension, {**entry, 'videoId': 'other-source'})
            assert query == {'v': ['other-source']}
            assert remote.creations == 1


def test_create_first_mirror_respects_reconcile_mirror_ownership(store):
    account = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.create_device_playlist(
        'Generated Songs', [_video(store, 'one'), _video(store, 'two')],
        account_id=account, generated=True)
    entered, release = threading.Event(), threading.Event()
    remote = MirrorClient()
    create_playlist = remote.create_playlist

    def slow_create(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return create_playlist(*args, **kwargs)

    remote.create_playlist = slow_create
    results = {}

    def run_reconcile():
        results['reconcile'] = store.youtube.reconcile_mirror(playlist, {account: remote})

    worker = threading.Thread(target=run_reconcile)
    worker.start()
    try:
        assert entered.wait(5)
        assert store.youtube.create_first_mirror(playlist, {account: remote}) is None
        assert playlist in store.youtube._mirroring
    finally:
        release.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert results['reconcile'] in ('pending_update', 'confirmed')
    assert playlist not in store.youtube._mirroring
    assert remote.creations == 1


def test_concurrent_create_first_mirror_waits_and_returns_linked_playlist(store):
    account = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.create_device_playlist(
        'Generated Songs', [_video(store, 'one'), _video(store, 'two')],
        account_id=account, generated=True)
    occurrence = store.playlists.device_playlist(playlist)['entries'][0]['id']
    entered, release = threading.Event(), threading.Event()
    remote = MirrorClient()
    create_playlist = remote.create_playlist

    def slow_create(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return create_playlist(*args, **kwargs)

    remote.create_playlist = slow_create
    first_result = {}

    def run_first():
        first_result['value'] = store.youtube.create_first_mirror(
            playlist, {account: remote}, first=(occurrence, 'one'))

    worker = threading.Thread(target=run_first)
    worker.start()
    try:
        assert entered.wait(5)
        waiter_result = {}

        def run_second():
            waiter_result['value'] = store.youtube.create_first_mirror(
                playlist, {account: remote}, first=(occurrence, 'one'))

        waiter = threading.Thread(target=run_second)
        waiter.start()
        time.sleep(0.05)
        release.set()
        waiter.join(timeout=5)
    finally:
        release.set()
        worker.join(timeout=5)
    assert first_result['value'] == {'provider_id': 'PL_MIRROR_1', 'index': 0}
    assert waiter_result['value'] == {'provider_id': 'PL_MIRROR_1', 'index': 0}
    assert remote.creations == 1
    assert playlist not in store.youtube._mirroring


def test_server_side_observation_rotates_and_replenishes_on_air_without_ui_tab(store, monkeypatch):
    """Confirmed bridge playback advances On Air forward past song 5 with zero /radio/rotate calls (#2412)."""
    account = store.accounts.upsert_account('main', None, True)
    for index in range(10):
        store.tracks.upsert_track(
            f'bg-rotate-{index:02d}', f'Background song {index}', f'Artist {index}',
            duration_s=180, available=True,
        )
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        radio = ctx.radio
        bridge = ctx.bridge
        bridge._send = lambda frame: None  # mark bridge connected without an active WS loop
        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        monkeypatch.setattr(
            radio.policy, 'next_track',
            _next_from(rows[f'bg-rotate-{index:02d}'] for index in range(1, 10)),
        )
        started = radio.start(recording_key=rows['bg-rotate-00']['key'])
        assert _wait_prepared(radio)
        _settle(client, store, started['local_id'], {account: remote})
        s = radio.session
        assert s.position == -1 and len(store.playlists.device_playlist(s.local_id)['entries']) == 3

        # Unverified, disconnected, paused, muted, stale, wrong-account, wrong-playlist snapshots must not rotate.
        base = dict(
            video_id='bg-rotate-00', playback_id='a' * 32, output_ready=True, paused=False,
            ended=False, muted=False, tab_muted=False, brand_known=True, brand_id='',
            playlist_ytm_id='PL_MIRROR_1',
        )
        for bad in (
            {**base, 'paused': True},
            {**base, 'ended': True},
            {**base, 'output_ready': False},
            {**base, 'muted': True},
            {**base, 'tab_muted': True},
            {**base, 'brand_known': False},
            {**base, 'brand_id': 'other-account'},
            {**base, 'playlist_ytm_id': 'OTHER_PLAYLIST'},
            {**base, 'video_id': 'unrelated-vid'},
        ):
            bridge.observe_player(bad, seen_at=time.monotonic())
            assert not radio._observe_recording_progress(s), bad
            assert s.position == -1

        # Stale (>8s) snapshot must not rotate.
        bridge.observe_player(base, seen_at=time.monotonic() - 10)
        assert not radio._observe_recording_progress(s)
        assert s.position == -1

        # Disconnected bridge must not rotate.
        bridge._send = None
        bridge.observe_player(base, seen_at=time.monotonic())
        assert not radio._observe_recording_progress(s)
        bridge._send = lambda frame: None

        # Advance tracks 0..5 purely from server-side bridge observations without any /radio/rotate request.
        for pos in range(6):
            if pos == 1:
                from yt_playlist.controllers.playback_observations import player_snapshot
                wrong = player_snapshot(dict(videoId='bg-rotate-02', videoVerified=True, outputReady=True,
                                             correctingQueue=True, paused=False))
                bridge.observe_player({**base, **wrong}, seen_at=time.monotonic())
                assert bridge.now_playing['video_id'] == 'bg-rotate-02'
                assert not radio._observe_recording_progress(s)
                assert s.position == 0
            bridge.observe_player({**base, 'video_id': f'bg-rotate-{pos:02d}'}, seen_at=time.monotonic())
            deadline = time.monotonic() + 3.0
            while s.position < pos and time.monotonic() < deadline:
                time.sleep(0.01)
            assert _wait_prepared(radio)
            assert s.position == pos
            assert len(store.playlists.device_playlist(s.local_id)['entries']) >= pos + 3
            # Repeated observation of the same slot is a clean no-op.
            assert radio._observe_recording_progress(s) is False

        # Backward observation (earlier song in the session) does not rewind server-side position.
        bridge.observe_player({**base, 'video_id': 'bg-rotate-01'}, seen_at=time.monotonic())
        assert radio._observe_recording_progress(s) is False
        assert s.position == 5

        # History rewind via recording_resume / rotate_recording ignores stale (<8s) pre-rewind heartbeat (#2420).
        pre_rewind_seen = time.monotonic()
        bridge.observe_player({**base, 'video_id': 'bg-rotate-05'}, seen_at=pre_rewind_seen)
        entries = store.playlists.device_playlist(s.local_id)['entries']
        resumed = radio.recording_resume(s.local_id, s.episode_id, 1)
        assert resumed['ok']
        assert radio.rotate_recording(s.episode_id, entries[1]['id'])['changed'] is True
        assert s.position == 1
        assert radio._observe_recording_progress(s) is False
        assert s.position == 1

        # Atomic forward_only=True rejects backward rotation (closing concurrent skip TOCTOU).
        assert radio.rotate_recording(s.episode_id, entries[0]['id'], forward_only=True) == {'ok': True, 'changed': False}
        assert s.position == 1

        # Intervening local-audio occurrence prevents server-side YouTube observation from skipping over it.
        orig_entries = radio.recordings.entries

        def with_local_slot(session, *, position=0, count=None, playlist=None):
            resolved = orig_entries(session, position=position, count=count, playlist=playlist)
            out = []
            for offset, item in enumerate(resolved):
                if position + offset == 2:
                    item = {**item, 'source': 'local'}
                out.append(item)
            return out

        monkeypatch.setattr(radio.recordings, 'entries', with_local_slot)
        bridge.observe_player({**base, 'video_id': 'bg-rotate-03'}, seen_at=time.monotonic() + 1.0)
        assert radio._observe_recording_progress(s) is False
        assert s.position == 1
        monkeypatch.setattr(radio.recordings, 'entries', orig_entries)

        # Superseded playback_intent stops background observation from rotating the old On Air session.
        bridge.begin_playback_intent()
        bridge.observe_player({**base, 'video_id': 'bg-rotate-02'}, seen_at=time.monotonic() + 2.0)
        assert radio._observe_recording_progress(s) is False
        assert s.position == 1


def test_membership_publish_single_flight_and_partial_fill_releases_replacements(store, monkeypatch):
    """#2421: single-flight membership does not block concurrent callers, and partial fill releases Streams 2-4."""
    account = store.accounts.upsert_account('main', None, True)
    for index in range(4):
        store.tracks.upsert_track(
            f'sf-{index:02d}', f'Single Flight {index}', f'Artist {index}',
            duration_s=180, available=True,
        )
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        ctx = app.state.ctx
        radio = ctx.radio
        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        # Partial fill: yield only 1 successor then None (so queue length is 2 < 3).
        monkeypatch.setattr(radio.policy, 'next_track', _next_from([rows['sf-01']]))
        released = []
        orig_release = radio.queue.directions.release_replacements
        monkeypatch.setattr(radio.queue.directions, 'release_replacements',
                            lambda session: (released.append(session), orig_release(session))[1])

        started = radio.start(recording_key=rows['sf-00']['key'])
        assert started['ok']
        assert _wait_prepared(radio)
        s = radio.session
        assert len(s.tracks) == 2
        assert s in released, 'Partial 1-track fill must still release deferred REPLACEMENT lane'

        # Non-blocking single-flight membership: while one publish is blocked in provider I/O,
        # a concurrent caller returns None immediately and marks membership_dirty instead of blocking.
        entered, release = threading.Event(), threading.Event()
        calls = []

        mirror = store.youtube.mirror_state(s.local_id)

        def slow_publish(local_id, clients):
            calls.append(local_id)
            entered.set()
            assert release.wait(5)
            return (mirror['provider_playlist_id'], mirror['local_revision'])

        monkeypatch.setattr(store.youtube, 'publish_membership', slow_publish)
        s.delivery.membership = None
        holder_result = {}

        def run_holder():
            holder_result['mirror'] = radio.playback.publish(s.delivery, mirror)

        thread = threading.Thread(target=run_holder)
        thread.start()
        try:
            assert entered.wait(5)
            t0 = time.monotonic()
            skipped = radio.playback.publish(s.delivery, mirror)
            elapsed = time.monotonic() - t0
            assert skipped is None
            assert elapsed < 0.5, f'Concurrent membership caller blocked for {elapsed:.2f}s'
            assert s.delivery.dirty is True
        finally:
            release.set()
            thread.join(timeout=5)
        assert not thread.is_alive()
        assert len(calls) == 1
        assert s.delivery.publishing is False


def test_upgrade_persist_failure_keeps_live_candidates_open_and_closes_retired(store, monkeypatch):
    """#2421: _persist failure after candidate swap must not close the live upgrade or leak source."""
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('upg-0', 'Upgrade Song', 'Artist 0', duration_s=180, available=True)
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        started = radio.start(recording_key=rows['upg-0']['key'])
        assert started['ok']
        assert _wait_prepared(radio)
        s = radio.session
        source = s.candidates
        closed = []
        source_close = source.close
        monkeypatch.setattr(source, 'close', lambda: (closed.append('source'), source_close()))

        class DummyUpgradeCandidates:
            modes = {'m': []}
            by_key = {}
            by_video = {}

            def close(self):
                closed.append('upgrade')

        dummy = DummyUpgradeCandidates()
        upgrade = type('Upgrade', (), {
            'candidates': dummy,
            'directions': type('Dirs', (), {'slots': [None, None, None, None]})(),
        })()
        s.candidates_checked_at = 0
        s.metadata_checked_at = time.monotonic() + 100
        s.feedback_checked_at = time.monotonic() + 100
        monkeypatch.setattr(type(source), 'model_ready', property(lambda _self: True))
        monkeypatch.setattr(source, 'modes', {}, raising=False)
        monkeypatch.setattr(radio.preparation, 'upgrade', lambda *a, **k: upgrade)
        monkeypatch.setattr(radio, '_persist', lambda _s: (_ for _ in ()).throw(RuntimeError('disk busy')))

        with pytest.raises(RuntimeError, match='disk busy'):
            radio._maintain_recordings(s)
        assert s.candidates is dummy
        assert closed == ['source'], f'Expected only retired source to close, got {closed}'
