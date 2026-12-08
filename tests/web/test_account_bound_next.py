"""One-way rating advancement retains the exact requested account guard."""
from contextlib import nullcontext
import asyncio
import json
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.playback_feedback_support import paused_recording
from tests.test_rating_capture import eventually
from yt_playlist.composition import playback_feedback
from yt_playlist.web.app import create_app
from yt_playlist.web.routes.bridge import _now_playing_snapshot


@pytest.mark.parametrize('maintenance', ['available', 'cleanup', 'retirement'])
def test_dislike_dispatches_account_bound_next_without_a_capability_report(file_backed_store, monkeypatch,
                                                                        maintenance):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', 'main-brand', True)
    store.tracks.upsert_track('song', 'Song', 'Artist', None, 180)
    remote = FakeClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    ctx, commands, radio_calls = app.state.ctx, [], []
    ctx.bridge._send = lambda _: None
    ctx.bridge.now_playing = _now_playing_snapshot({'videoId': 'song', 'position': 20,
        'duration': 180, 'brandKnown': True, 'brandId': 'main-brand'})
    store._evidence_recovery_pending = maintenance == 'cleanup'

    control = Mock(side_effect=AssertionError('Ratings cannot request native completion'))

    def radio_prepare(*args, **kwargs):
        radio_calls.append((args, kwargs))
        raise AssertionError('A native skip must not wait for Radio preparation')

    monkeypatch.setattr(ctx.bridge, 'request_control', control)
    monkeypatch.setattr(ctx.radio, 'prepare', radio_prepare)
    monkeypatch.setattr(ctx.bridge, '_queue_control', commands.append)
    paused = maintenance == 'retirement'
    with TestClient(app, base_url='http://127.0.0.1') as client:
        ctx.bridge._loop = client.portal.call(asyncio.get_running_loop)
        with paused_recording(store) if paused else nullcontext():
            status = ctx.storage_maintenance.status()
            assert store.activity_paused is paused and status['active'] is paused
            assert status['recording'] is not paused
            assert status['evidence_maintenance']['pending'] is (maintenance == 'cleanup')
            result = client.post('/now-playing/rate', json={
                'videoId': 'song', 'action': 'dislike', 'likeStatus': 'DISLIKE'}).json()
            assert result == {'ok': True, 'recording_id': 1, 'status': 'DISLIKE'}
            assert store.tracks.item_rating(account, 'song')['status'] == 'DISLIKE'
            if paused:
                assert commands == [] and remote.rated == []
        ctx._schedule_journal('rating delivery', ctx._deliver_ratings)
        eventually(lambda: playback_feedback.inbox(store).pending() == 0)
        assert remote.rated == [('song', 'DISLIKE')]
        assert commands == [{'type': 'rate', 'action': 'dislike', 'videoId': 'song',
                             'likeStatus': 'DISLIKE', 'brandId': 'main-brand', 'skip': True}]
        assert ctx.bridge._pending == {}
        control.assert_not_called()
        assert radio_calls == [], 'An unbound Radio fallback would bypass the account fence'
    assert store.tracks.item_rating(account, 'song')['status'] == 'DISLIKE'


@pytest.mark.parametrize('advance_path', ['native-thumb', 'explicit-next'])
def test_native_dislike_can_advance_without_teaching_a_skip(file_backed_store, monkeypatch, advance_path):
    from tests.player_event_support import handle_player_event

    store = file_backed_store
    account = store.accounts.upsert_account('Main', 'main-brand', True)
    store.tracks.upsert_track('song', 'Song', 'Artist', None, 180)
    remote = FakeClient()
    app = create_app(store, lambda: {account: remote}, now_fn=lambda: 1000, background_work=False)
    ctx = app.state.ctx
    playing = {'videoId': 'song', 'position': 20, 'duration': 180, 'playlist': 'PL',
               'brandKnown': True, 'brandId': 'main-brand'}
    ctx.bridge.now_playing = _now_playing_snapshot(playing)
    commands = []
    control = Mock(side_effect=AssertionError('Ratings cannot request native completion'))
    monkeypatch.setattr(ctx.bridge, 'request_control', control)

    async def send(frame):
        commands.append(frame)

    with TestClient(app, base_url='http://127.0.0.1') as client:
        connection = ctx.bridge.connect(send, client.portal.call(asyncio.get_running_loop))
        try:
            result = client.post('/now-playing/rate', json={
                'videoId': 'song', 'action': 'dislike', 'likeStatus': 'DISLIKE'}).json()
            assert result == {'ok': True, 'recording_id': 1, 'status': 'DISLIKE'}
            eventually(lambda: len(commands) == 1)
            assert commands == [{'type': 'rate', 'action': 'dislike', 'videoId': 'song',
                                 'likeStatus': 'DISLIKE', 'brandId': 'main-brand', 'playlist': 'PL', 'skip': True}]
            # These independent history frames cannot complete a command or
            # dispatch a fallback Next. A native thumb may advance by itself.
            if advance_path == 'explicit-next':
                assert handle_player_event(ctx, {**playing, 'kind': 'next', 'ratingAdvance': True,
                                                 'position': 21}, 1001)
            assert handle_player_event(ctx, {**playing, 'kind': 'track_exit', 'position': 22}, 1002)
            assert handle_player_event(ctx, {**playing, 'kind': 'bye', 'position': 23}, 1003)
            eventually(lambda: playback_feedback.inbox(store).pending() == 0)
            markers = [row for row in store.player_events.player_events_since(0, kind='next')
                       if row['at'] == 1000 and json.loads(row['payload'])['rating_advance']]
            assert len(markers) == 1 and markers[0]['account_id'] == account
            assert markers[0]['video_id'] == 'song' and markers[0]['playlist_ytm_id'] == 'PL'
            assert store.player_events.recent_skips_with_ts(0) == []
            assert store.player_events.skip_blackouts(1003) == {}
            assert len(commands) == 1 and ctx.bridge._pending == {}
            control.assert_not_called()
            # A separate later playback retains its ordinary skip policy.
            assert handle_player_event(ctx, {**playing, 'kind': 'track_exit', 'position': 20}, 1040)
            eventually(lambda: playback_feedback.inbox(store).pending() == 0)
            assert store.player_events.skip_blackouts(1040) == {'song|artist': 1040 + 86400}
        finally:
            ctx.bridge.disconnect(connection)
    assert store.rec_model.disliked_identity_keys(now=1000) == {'song|artist'}


@pytest.mark.parametrize('mismatch', ['account', 'recording', 'no-advance'])
def test_dislike_advance_marker_requires_matching_playback_and_intent(file_backed_store, monkeypatch, mismatch):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', 'main-brand', True)
    other = store.accounts.upsert_account('Other', 'other-brand', False)
    store.tracks.upsert_track('song', 'Song', 'Artist', duration_s=180)
    store.tracks.upsert_track('other-song', 'Other song', 'Artist', duration_s=180)
    app = create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: 1000, background_work=False)
    ctx = app.state.ctx
    playing_video = 'other-song' if mismatch == 'recording' else 'song'
    playing_account = other if mismatch == 'account' else account
    ctx.bridge.now_playing = _now_playing_snapshot({'videoId': playing_video, 'position': 20,
        'brandKnown': True, 'brandId': 'other-brand' if mismatch == 'account' else 'main-brand'})
    monkeypatch.setattr(ctx.bridge, '_queue_control', lambda frame: None)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        ctx.bridge._send = lambda frame: None
        ctx.bridge._loop = client.portal.call(asyncio.get_running_loop)
        assert client.post('/now-playing/rate', json={
            'videoId': 'song', 'action': 'dislike', 'likeStatus': 'DISLIKE',
            'advance': mismatch != 'no-advance'}).json()['ok']
        eventually(lambda: playback_feedback.inbox(store).pending() == 0)
        assert store.player_events.player_events_since(0, kind='next') == []
        store.player_events.record_player_event(playing_account, 'track_exit', playing_video, 22, 180, None, None, 1002)
        assert store.player_events.skip_blackouts(1002) == {
            'other song|artist' if mismatch == 'recording' else 'song|artist': 1002 + 86400}


@pytest.mark.parametrize('failure', ['disconnected', 'rejected'])
def test_dislike_intent_and_skip_exemption_survive_provider_failure(file_backed_store, failure):
    from tests.player_event_support import handle_player_event
    from yt_playlist.library.rating_actions import attribute

    store = file_backed_store
    account = store.accounts.upsert_account('Main', 'main-brand', True)
    store.tracks.upsert_track('song', 'Song', 'Artist', duration_s=180)
    rejected = [failure == 'rejected']

    class Provider(FakeClient):
        def rate_song(self, video, status):
            if rejected[0]:
                return {'status': 'STATUS_FAILED'}
            return super().rate_song(video, status)

    provider = Provider()
    providers = {account: provider} if failure == 'rejected' else {}
    app = create_app(store, lambda: providers, now_fn=lambda: 1000, background_work=False)
    frames = []

    async def send(frame):
        frames.append(frame)

    with TestClient(app, base_url='http://127.0.0.1') as client:
        ctx = app.state.ctx
        connection = ctx.bridge.connect(send, client.portal.call(asyncio.get_running_loop))
        playing = {'videoId': 'song', 'brandKnown': True, 'brandId': 'main-brand',
                   'position': 20, 'duration': 180, 'playlist': 'PL'}
        ctx.bridge.now_playing = _now_playing_snapshot(playing)
        try:
            assert client.post('/now-playing/rate', json={
                'videoId': 'song', 'action': 'dislike', 'likeStatus': 'DISLIKE'}).json()['ok']
            eventually(lambda: any(row.get('projected') for row in
                store.choice_capture.file.rows(kind='recording_rating')))
            row, = list(store.choice_capture.file.rows(kind='recording_rating'))
            assert store.tracks.item_rating(account, 'song')['status'] == 'DISLIKE'
            assert store.player_events.player_events_since(0, kind='next')[0]['at'] == 1000
            # Replaying the click's attribution cannot duplicate its intent,
            # even when provider delivery remains unavailable or rejected.
            ctx.work.start_worker(attribute, args=(store, row)).result(3)
            assert len(store.player_events.player_events_since(0, kind='next')) == 1
            assert frames == []
            assert handle_player_event(ctx, {**playing, 'kind': 'track_exit', 'position': 22}, 1002)
            eventually(lambda: len(store.player_events.player_events_since(0, kind='track_exit')) == 1)
            assert not store.player_events.skip_blackouts(1002)
            assert store.player_events.recent_skips_with_ts(0) == []
            rejected[0] = False
            providers[account] = provider
            ctx._schedule_journal('rating delivery', ctx._deliver_ratings)
            eventually(lambda: not list(store.choice_capture.file.rows(kind='recording_rating')))
            eventually(lambda: len(frames) == 1)
            assert frames[0] == {'type': 'rate', 'action': 'dislike', 'videoId': 'song',
                                 'likeStatus': 'DISLIKE', 'brandId': 'main-brand', 'playlist': 'PL', 'skip': True}
            assert provider.rated == [('song', 'DISLIKE')]
            assert len(store.player_events.player_events_since(0, kind='next')) == 1
            assert ctx.bridge._pending == {}
        finally:
            ctx.bridge.disconnect(connection)
