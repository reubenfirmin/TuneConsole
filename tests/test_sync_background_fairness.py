"""Saved plays, async ratings, and background maintenance advance during library sync."""
import asyncio
from pathlib import Path
import shutil
import subprocess
import threading
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient
from tests.core.test_bridge import loop
from tests.test_rating_capture import eventually
from yt_playlist.core.bridge import Bridge
from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
from yt_playlist.composition.sync_composition import commands as sync_commands
from yt_playlist.web.app import create_app


def test_extension_owns_async_song_ratings():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required for the extension harness')
    result = subprocess.run([node, '--test', 'tests/extension_song_ratings.cjs'],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True,
                            text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_sdk_rate_song_dispatches_one_way_control_without_waiting(loop):
    bridge, frames = Bridge(), []
    sent = threading.Event()
    release = asyncio.Event()

    async def send(frame):
        frames.append(frame)
        sent.set()
        await release.wait()  # Never supply a YouTube reply.

    bridge.connect(send, loop)
    try:
        client = YouTubeMusicAccess.for_bridge('brand-id', bridge)
        assert client.rate_song('vid-1', 'LIKE') is None
        assert sent.wait(2)
        frame, = frames
        assert frame['type'] == 'rate-song' and 'id' not in frame
        assert frame['videoId'] == 'vid-1' and frame['rating'] == 'LIKE'
        assert frame['context']['user'] == {'onBehalfOfUser': 'brand-id'}
        assert not bridge._pending
    finally:
        loop.call_soon_threadsafe(release.set)
        bridge.disconnect()


def test_observation_journal_and_rating_delivery_advance_during_held_background_work(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('played-song', 'Played', 'Artist', duration_s=180)
    store.tracks.upsert_track('rated-song', 'Rated', 'Artist', duration_s=180)
    recording = store.tracks.recording_for_source('rated-song')
    remote = FakeClient()
    app = create_app(store, lambda: {account: remote}, now_fn=lambda: 100., background_work=False)
    entered, release = threading.Event(), threading.Event()

    def long_background():
        entered.set()
        assert release.wait(10)

    with TestClient(app, base_url='http://localhost') as client:
        held = app.state.ctx.work.start_worker(long_background, name='long background')
        try:
            assert entered.wait(5)
            store.playback_feedback.capture('live', account, {
                'videoId': 'played-song', 'title': 'Played', 'artist': 'Artist',
                'videoVerified': True, 'metadataVerified': True, 'brandKnown': True,
            }, 100.)
            response = client.post(f'/track/recording/{recording}/rating', data={'status': 'LIKE'})
            assert response.json() == {'ok': True, 'recording_id': recording, 'status': 'LIKE'}
            key = store.tracks.identity_key_for_video('played-song')
            eventually(lambda: store.history.last_plays_for([key]).get(key) == 100.)
            eventually(lambda: remote.rated == [('rated-song', 'LIKE')])
            eventually(lambda: store.playback_feedback.pending() == 0)
            assert not held.done()
        finally:
            release.set()
        held.result(5)


@pytest.mark.parametrize('automatic', [True, False])
def test_library_sync_yields_between_steps_for_background_maintenance(file_backed_store, automatic):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    order = []
    first_fetched = threading.Event()
    second_started = threading.Event()
    maintenance_ran = threading.Event()

    class MultiPlaylistClient(FakeClient):
        def get_library_playlists(self, limit=None):
            return [{'playlistId': 'PL1', 'title': 'First', 'count': 1},
                    {'playlistId': 'PL2', 'title': 'Second', 'count': 1}]

        def get_playlist(self, pid, limit=None):
            order.append(f'playlist:{pid}')
            if pid == 'PL1':
                first_fetched.set()
            elif pid == 'PL2':
                second_started.set()
            return {'id': pid, 'title': pid, 'trackCount': 1, 'tracks': [
                {'videoId': f'v-{pid}', 'title': f'Song {pid}', 'artists': [{'name': 'Artist'}],
                 'duration_seconds': 180, 'likeStatus': 'INDIFFERENT'}]}

        def get_history(self):
            return []

        def get_library_songs(self, limit=None):
            return []

        def get_library_albums(self, limit=None, order=None):
            return []

    app = create_app(store, lambda: {account: MultiPlaylistClient()}, now_fn=lambda: 1000., background_work=False)
    ctx = app.state.ctx
    ctx.setup = None
    ctx.bridge = SimpleNamespace(connected=True, connection_id=1)

    def maintenance():
        order.append('maintenance')
        maintenance_ran.set()

    with TestClient(app, base_url='http://localhost'):
        # Queue maintenance after PL1 starts; it must interleave before PL2 finishes.
        if automatic:
            ctx.work.schedule('library sync', lambda: sync_commands(ctx).tick(
                configured=True, connected=True, connection=1, max_age_s=86400), interval=30)
        else:
            job = sync_commands(ctx).start()
        assert first_fetched.wait(5)
        ctx.work.schedule('recurring maintenance', maintenance)
        assert maintenance_ran.wait(5)
        assert second_started.wait(5)
        eventually(lambda: sync_commands(ctx).current() is None)
        if not automatic:
            assert job.done and job.outcome == 'complete'
        else:
            recent = sync_commands(ctx).recent()
            assert recent['outcome'] == 'complete'
        assert 'maintenance' in order
        # Maintenance ran before sync finished all its steps (not starved to the end).
        assert order.index('playlist:PL1') < order.index('maintenance')
        playlists = {p.provider_playlist_id for p in store.playlists.get_playlists()}
        assert {'PL1', 'PL2'} <= playlists


def test_manual_sync_waits_for_yielding_automatic_sync_without_overlap(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    entered, release = threading.Event(), threading.Event()
    calls = []

    class SteppingClient(FakeClient):
        def get_library_playlists(self, limit=None):
            return [{'playlistId': 'PL1', 'title': 'First', 'count': 1},
                    {'playlistId': 'PL2', 'title': 'Second', 'count': 1}]

        def get_playlist(self, pid, limit=None):
            calls.append(pid)
            if pid == 'PL1' and len(calls) == 1:
                entered.set()
                assert release.wait(5)
            return {'id': pid, 'title': pid, 'trackCount': 1, 'tracks': [
                {'videoId': f'v-{pid}', 'title': f'Song {pid}', 'artists': [{'name': 'Artist'}],
                 'duration_seconds': 180, 'likeStatus': 'INDIFFERENT'}]}

        def get_history(self):
            return []

        def get_library_songs(self, limit=None):
            return []

        def get_library_albums(self, limit=None, order=None):
            return []

    app = create_app(store, lambda: {account: SteppingClient()}, now_fn=lambda: 1000., background_work=False)
    ctx = app.state.ctx
    ctx.setup = None
    ctx.bridge = SimpleNamespace(connected=True, connection_id=1)

    with TestClient(app, base_url='http://localhost'):
        ctx.work.schedule('library sync', lambda: sync_commands(ctx).tick(
            configured=True, connected=True, connection=1, max_age_s=86400), interval=30)
        assert entered.wait(5)
        manual = sync_commands(ctx).start()
        release.set()
        eventually(lambda: manual.done)
        assert manual.outcome == 'complete'
        assert calls == ['PL1', 'PL2', 'PL1', 'PL2']


def test_shutdown_between_sync_steps_cancels_active_job(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    entered, release = threading.Event(), threading.Event()

    class TwoPlaylistClient(FakeClient):
        def get_library_playlists(self, limit=None):
            return [{'playlistId': 'PL1', 'title': 'First', 'count': 1},
                    {'playlistId': 'PL2', 'title': 'Second', 'count': 1}]

        def get_playlist(self, pid, limit=None):
            if pid == 'PL1':
                entered.set()
                assert release.wait(5)
            return {'id': pid, 'title': pid, 'trackCount': 1, 'tracks': [
                {'videoId': f'v-{pid}', 'title': f'Song {pid}', 'artists': [{'name': 'Artist'}],
                 'duration_seconds': 180, 'likeStatus': 'INDIFFERENT'}]}

        def get_history(self):
            return []

        def get_library_songs(self, limit=None):
            return []

        def get_library_albums(self, limit=None, order=None):
            return []

    app = create_app(store, lambda: {account: TwoPlaylistClient()}, now_fn=lambda: 1000., background_work=False)
    ctx = app.state.ctx
    ctx.setup = None
    ctx.bridge = SimpleNamespace(connected=True, connection_id=1)

    with TestClient(app, base_url='http://localhost'):
        job = sync_commands(ctx).start()
        assert entered.wait(5)
        ctx.work.close_admission('shutdown')
        release.set()
        eventually(lambda: job.done)
        assert job.outcome == 'cancelled'
        # PL1 checkpoint was persisted before shutdown stopped PL2.
        assert 'PL1' in {p.provider_playlist_id for p in store.playlists.get_playlists()}


def _two_playlist_client(pl1_started, pl2_started, calls=None):
    class Client(FakeClient):
        def get_library_playlists(self, limit=None):
            return [{'playlistId': 'PL1', 'title': 'First', 'count': 1},
                    {'playlistId': 'PL2', 'title': 'Second', 'count': 1}]

        def get_playlist(self, pid, limit=None):
            if calls is not None:
                calls.append(pid)
            if pid == 'PL1':
                pl1_started.set()
            elif pid == 'PL2':
                pl2_started.set()
            return {'id': pid, 'title': pid, 'trackCount': 1, 'tracks': [
                {'videoId': f'v-{pid}', 'title': f'Song {pid}', 'artists': [{'name': 'Artist'}],
                 'duration_seconds': 180, 'likeStatus': 'INDIFFERENT'}]}

        def get_history(self):
            return []

        def get_library_songs(self, limit=None):
            return []

        def get_library_albums(self, limit=None, order=None):
            return []

    return Client()


def _pause_between_pl1_and_pl2(ctx, *, automatic):
    pl1_started = threading.Event()
    pl2_started = threading.Event()
    blocker_entered = threading.Event()
    blocker_release = threading.Event()
    calls = []
    client = _two_playlist_client(pl1_started, pl2_started, calls)
    ctx.client_provider = lambda: {ctx.store.accounts.get_accounts()[0].id: client}

    def blocker():
        blocker_entered.set()
        assert blocker_release.wait(10)

    if automatic:
        ctx.work.schedule('library sync', lambda: sync_commands(ctx).tick(
            configured=True, connected=True, connection=1, max_age_s=86400), interval=30)
        job = None
    else:
        job = sync_commands(ctx).start()
    assert pl1_started.wait(5)
    ctx.work.schedule('between-steps blocker', blocker)
    assert blocker_entered.wait(5)
    assert not pl2_started.is_set()
    if job is None:
        job = sync_commands(ctx).current()
        assert job is not None
    return job, blocker_release, pl2_started, calls


@pytest.mark.parametrize('automatic', [True, False])
def test_shutdown_truly_between_sync_steps_cancels_active_and_queued_jobs(file_backed_store, automatic):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    app = create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: 1000., background_work=False)
    ctx = app.state.ctx
    ctx.setup = None
    ctx.bridge = SimpleNamespace(connected=True, connection_id=1)

    with TestClient(app, base_url='http://localhost'):
        active_job, release_blocker, pl2_started, _ = _pause_between_pl1_and_pl2(ctx, automatic=automatic)
        queued_manual = sync_commands(ctx).start()
        assert not active_job.done and not queued_manual.done
        ctx.work.close_admission('shutdown')
        release_blocker.set()
        assert ctx.work.wait(5)
        assert active_job.done and active_job.outcome == 'cancelled'
        assert queued_manual.done and queued_manual.outcome == 'cancelled'
        assert not ctx.jobs.has_active()
        assert not pl2_started.is_set()
        assert 'PL1' in {p.provider_playlist_id for p in store.playlists.get_playlists()}


@pytest.mark.parametrize('automatic', [True, False])
@pytest.mark.parametrize('reason', ['restart', 'idle'])
def test_restart_or_idle_between_sync_steps_drains_cleanly_for_acquire_restart_locks(
        file_backed_store, automatic, reason):
    from yt_playlist.core.update_lifecycle import acquire_restart_locks

    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    app = create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: 1000., background_work=False)
    ctx = app.state.ctx
    ctx.setup = None
    ctx.bridge = SimpleNamespace(connected=True, connection_id=1)

    with TestClient(app, base_url='http://localhost'):
        job, release_blocker, _, _ = _pause_between_pl1_and_pl2(ctx, automatic=automatic)
        locks, message = acquire_restart_locks(ctx.work, (), ctx.jobs, reason=reason)
        assert locks is None and 'background work' in message.lower()
        release_blocker.set()
        assert ctx.work.wait(5)
        assert job.done and job.outcome == 'complete'
        assert not ctx.jobs.has_active()
        assert {'PL1', 'PL2'} <= {p.provider_playlist_id for p in store.playlists.get_playlists()}
        locks, message = acquire_restart_locks(ctx.work, (), ctx.jobs, reason=reason)
        assert locks == [] and message == ''


def test_cancelled_restart_between_manual_sync_steps_does_not_strand_automatic_sync(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    app = create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: 1000., background_work=False)
    ctx = app.state.ctx
    ctx.setup = None
    ctx.bridge = SimpleNamespace(connected=True, connection_id=1)

    with TestClient(app, base_url='http://localhost'):
        manual, release_blocker, _, calls = _pause_between_pl1_and_pl2(ctx, automatic=False)
        ctx.work.close_admission('restart')
        release_blocker.set()
        ctx.work.resume_restart()
        assert ctx.work.wait(5)
        assert manual.done and manual.outcome == 'complete'
        assert not ctx.jobs.has_active()
        assert calls == ['PL1', 'PL2']

        # Automatic sync is not blocked after the cancelled restart.
        ctx.now_fn = lambda: 1000. + 90000.
        ctx.work.schedule('library sync', lambda: sync_commands(ctx).tick(
            configured=True, connected=True, connection=2, max_age_s=86400), interval=30)
        eventually(lambda: len(calls) == 4)
        eventually(lambda: not ctx.jobs.has_active())
        assert calls == ['PL1', 'PL2', 'PL1', 'PL2']
        assert sync_commands(ctx).recent()['outcome'] == 'complete'
