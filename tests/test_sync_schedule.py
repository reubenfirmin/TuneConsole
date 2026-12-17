"""Automatic retries repair failed resources without repeating healthy remote reads."""
import json
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.conftest import FakeClient, _track
from tests.repository_mock_support import no_database, repository_store
from tests.store_fixture_support import bounded_consumer_schema
from yt_playlist.controllers.sync import LibrarySync
from tests import sync_support as sync
from yt_playlist.controllers import library_synchronization as acquisition
from yt_playlist.library import ratings
from yt_playlist.library.sync_outcomes import RETRY_BASE_S, stamp_result, sync_due
from yt_playlist.repos import sync_state
from yt_playlist.repos import playlist_scopes
from yt_playlist.integrations.youtube_music_errors import PlaylistSnapshot
from yt_playlist.composition.store import Store
from yt_playlist.repos.sync import SyncRepo
from yt_playlist.web.background_jobs import BackgroundJobs


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    # Scheduling and connection wakes are the behavior under test here.
    pass


@pytest.fixture(scope='session')
def _pristine_current_schema(_pristine_empty_schema):
    return _pristine_empty_schema


def test_persistent_failures_back_off_to_daily_and_success_resets_deadline():
    previous = {}
    now = 0
    for delay in (300, 600, 1200, 2400, 4800, 9600, 19200, 38400, 76800, 86400, 86400):
        previous = stamp_result({'resources': {'album_tracks': {'status': 'failed'}}}, previous, now)
        now += delay
        assert previous['resources']['album_tracks']['retry_at'] == now
    fixed = stamp_result({'resources': {'album_tracks': {'status': 'complete'}}}, previous, now)
    assert fixed['resources']['album_tracks']['failures'] == 0
    assert 'retry_at' not in fixed['resources']['album_tracks']


class CountedClient(FakeClient):
    def __init__(self, count=1):
        super().__init__(playlists=[{"playlistId": f"PL{i}", "title": f"List {i}"}
                                   for i in range(count)],
                         tracks={f"PL{i}": [{**_track(f"v{i}", f"Song {i}", "Artist"),
                                              "likeStatus": "INDIFFERENT"}] for i in range(count)})
        self.reads = Counter()
        self.partial = set()
        self.library_failed = False

    def get_library_playlists(self, limit=None):
        self.reads["listing"] += 1
        if self.library_failed:
            raise ValueError("playlist-library snapshot has no complete grid")
        return super().get_library_playlists(limit)

    def get_playlist(self, playlistId, limit=None):
        self.reads[playlistId] += 1
        detail = super().get_playlist(playlistId, limit)
        if playlistId in self.partial:
            detail["trackCount"] = 2
        return detail

    def get_history(self):
        self.reads["history"] += 1
        return []

    def get_library_albums(self, limit=None):
        self.reads["albums"] += 1
        return []


@pytest.fixture(autouse=True)
def no_request_retries(monkeypatch):
    monkeypatch.setattr(acquisition, "with_retry", lambda fn, **kw: fn())


def test_two_accounts_retry_only_four_incomplete_playlists_and_failed_listing(no_database, monkeypatch, caplog):
    first, second = 1, 2
    settings = {}
    store = repository_store(
        values={'sync': None},
        accounts={'get_accounts': [SimpleNamespace(id=first, label='First'),
                                   SimpleNamespace(id=second, label='Second')]},
        settings={'get_setting': None, 'set_setting': None, 'publish_values': None},
        tracks={'upsert_track': 1, 'observe_track_entry': None},
        actions={'versions': {}, 'guard': nullcontext(), 'get_pending_deletion': None},
        playlists={'playlist_revisions': {}, 'get_playlists': [], 'get_playlist_groups': {},
                   'playlist_reference': None, 'publish_playlist_snapshot': 1,
                   'get_playlist': None, 'ensure_playlist_thumbnail': None,
                   'reconcile_playlist_provenance': None, 'is_quarantined_playlist': False},
        history={'record_history_plays': None},
        collection={'saved_album_ids': set(), 'saved_album_revision': 0,
                    'replace_saved_album_snapshots': {first, second},
                    'get_saved_albums': [], 'complete_album_tracklist_ids': set()},
    )
    store.settings.get_setting.side_effect = settings.get
    store.settings.set_setting.side_effect = settings.__setitem__
    store.settings.publish_values.side_effect = settings.update
    store.playlists.playlist_reference.side_effect = lambda pid, account_id: (account_id, pid)
    repository = Mock(spec_set=SyncRepo)
    saved = {'attempt': None, 'cursors': []}
    result_file = {}

    def publish_attempt(now, result, *, checkpoint=False, **options):
        result_file.update(result=deepcopy(result))
        saved['attempt'] = {
            'recovery_filename': 'sync-result', 'recovery_digest': 'digest', 'recovery_bytes': 17,
            'finished_at': result['last_attempt_at'] if checkpoint else now,
            'phase': 'running' if checkpoint else result['status'],
        }

    repository.state_facts.side_effect = lambda: deepcopy(saved)
    repository.finish_attempt.side_effect = publish_attempt
    repository.begin_attempt.return_value = 1
    recovery = Mock(spec_set=['retained', 'read', 'describe', 'publish_reserved'])
    recovery.retained.side_effect = nullcontext
    recovery.read.side_effect = lambda *args, **kwargs: deepcopy(result_file['result'])
    store.sync = LibrarySync(repository, recovery)
    # This case owns scheduling across a large mixed result. Membership and
    # rating writes have their own real-storage tests in test_sync and repos.
    monkeypatch.setattr(ratings, 'record_observations', Mock())
    monkeypatch.setattr(ratings, 'reconcile_pending', Mock())
    good, bad = CountedClient(133), CountedClient()
    good.partial = {f"PL{i}" for i in range(129, 133)}
    bad.library_failed = True
    clients = {first: good, second: bad}
    result = sync.sync_all(store, clients, 100, automatic=True)
    assert result["status"] == "partial"
    assert result["accounts"][str(first)]["resources"]["playlists"]["refreshed"] == 129
    assert result["accounts"][str(second)]["resources"]["history"]["status"] == "complete"
    assert "advertised=2, received=1, continuation=False" in caplog.text
    assert "_retained" not in json.dumps(result)
    for now in (101, 160, 250, 399):
        assert not sync_due(store, now, 86400)
    assert sync_due(store, 400, 86400)
    result = sync.sync_all(store, clients, 400, automatic=True)
    resources = result["accounts"][str(first)]["resources"]
    assert resources["playlists"]["refreshed"] == 0
    assert resources["playlists"]["reused"] == 129
    assert resources["playlists"]["incomplete"] == 4
    assert resources["playlists"]["items"]["PL0"]["last_success_at"] == 100
    assert resources["playlists"]["items"]["PL129"]["last_success_at"] is None
    assert resources["history"]["last_attempt_at"] == 100
    assert not sync_due(store, 999, 86400)
    good.partial.clear()
    bad.library_failed = False
    result = sync.sync_all(store, clients, 1000, automatic=True)
    playlists = result["accounts"][str(first)]["resources"]["playlists"]
    assert playlists["status"] == "complete" and playlists["last_success_at"] == 1000
    assert playlists["items"]["PL0"]["last_attempt_at"] == 100
    assert playlists["items"]["PL129"]["last_success_at"] == 1000
    assert good.reads["listing"] == good.reads["history"] == good.reads["albums"] == 1
    assert all(good.reads[f"PL{i}"] == 1 for i in range(129))
    assert all(good.reads[f"PL{i}"] == 3 for i in range(129, 133))
    assert bad.reads["listing"] == 3 and bad.reads["history"] == bad.reads["albums"] == 1
    assert not sync_due(store, 1001, 86400)
    assert sync_due(store, 86500, 86400)
    # Mixed-age reads preserve neutral ratings and their old freshness. The
    # regular daily sweep reads every context together and completes recovery.
    assert result["accounts"][str(first)]["resources"]["ratings"].get("last_success_at") is None
    result = sync.sync_all(store, clients, 86500, automatic=True)
    assert result["status"] == "complete"
    assert result["accounts"][str(first)]["resources"]["ratings"]["last_success_at"] == 86500
    assert all(good.reads[f"PL{i}"] == 2 for i in range(129))


@pytest.mark.parametrize("manual", [True, False], ids=["explicit-retry", "reconnected"])
def test_explicit_sync_and_reconnection_bypass_backoff(store, manual):
    iid = store.accounts.upsert_account("Main", None, True)
    client = CountedClient(2)
    client.partial = {"PL1"}
    sync.sync_all(store, {iid: client}, 100, automatic=True)
    assert not sync_due(store, 101, 86400)
    client.partial.clear()
    assert sync_due(store, 101, 86400, retry_now=True)
    result = sync.sync_all(store, {iid: client}, 101, automatic=not manual, retry_now=not manual)
    assert result["accounts"][str(iid)]["resources"]["playlists"]["status"] == "complete"
    assert client.reads["PL1"] == 2
    assert client.reads["PL0"] == (2 if manual else 1)
    assert client.reads["listing"] == (2 if manual else 1)


def test_retry_deadlines_survive_new_schedule_and_keep_success_timestamps(store):
    iid = store.accounts.upsert_account("Main", None, True)
    client = CountedClient()
    sync.sync_all(store, {iid: client}, 100)
    client.partial = {"PL0"}
    result = sync.sync_all(store, {iid: client}, 200)
    item = result["accounts"][str(iid)]["resources"]["playlists"]["items"]["PL0"]
    assert item["last_success_at"] == 100
    assert item["last_attempt_at"] == 200
    assert item["retry_at"] == 200 + RETRY_BASE_S
    # Persisted state, not process-local timers, determines the next automatic attempt.
    assert not sync_due(store, 499, 86400)
    sync.sync_all(store, {iid: client}, 499, automatic=True)
    assert client.reads["PL0"] == 2
    assert sync_due(store, 500, 86400)
    sync.sync_all(store, {iid: client}, 500, automatic=True)
    assert client.reads["PL0"] == 3
    assert not sync_due(store, 1099, 86400)


def test_retaining_a_failed_listing_keeps_child_deadlines_and_blocks_ineffective_jobs(store):
    iid = store.accounts.upsert_account("Main", None, True)
    client = CountedClient(2)
    client.partial = {"PL1"}
    sync.sync_all(store, {iid: client}, 100)
    client.library_failed = True
    failed = sync.sync_all(store, {iid: client}, 200)
    original = failed["accounts"][str(iid)]["resources"]["playlists"]["items"]
    assert original["PL0"]["last_attempt_at"] == 100
    assert original["PL1"]["retry_at"] == 400
    retained = sync.sync_all(store, {iid: client}, 300, automatic=True)
    assert retained["accounts"][str(iid)]["resources"]["playlists"]["items"] == original
    # The child is due at 400 but cannot run until its listing is available.
    assert not sync_due(store, 400, 86400)
    assert sync_due(store, 500, 86400)
    assert client.reads["listing"] == 2


def test_reused_playlists_keep_progress_files_across_checkpoints_and_retry(file_backed_store):
    store = file_backed_store
    iid = store.accounts.upsert_account("Main", None, True)
    client = CountedClient(3)
    client.partial = {"PL1"}
    sync.sync_all(store, {iid: client}, 100, automatic=True)

    def playlist_progress():
        return {
            row["provider_playlist_id"]: (
                row["revision"],
                sync_state.SYNC.reference(store.conn, f"scope:{row['playlist_scope_id']}")[0],
            )
            for row in sync_state.cursors(store.conn) if row["collection"] == "playlist"
        }

    before = playlist_progress()
    assert set(before) == {"PL0", "PL1", "PL2"}
    sync.sync_all(store, {iid: client}, 101, automatic=True)
    assert playlist_progress() == before

    client.partial.clear()
    sync.sync_all(store, {iid: client}, 100 + RETRY_BASE_S, automatic=True)
    after = playlist_progress()
    assert after["PL0"] == before["PL0"]
    assert after["PL2"] == before["PL2"]
    assert after["PL1"][0] == before["PL1"][0] + 1
    assert after["PL1"][1] != before["PL1"][1]


def test_interrupted_import_reopens_and_resumes_after_committed_playlists(file_backed_store, monkeypatch):
    from yt_playlist.core.activity import WorkClosing

    store = file_backed_store
    iid = store.accounts.upsert_account('Main', None, True)
    client = CountedClient(4)
    client.partial = {'PL1'}
    client._tracks['PL0'][0]['likeStatus'] = 'LIKE'
    read = client.get_playlist

    def interrupted(playlistId, limit=None):
        if playlistId == 'PL2':
            raise WorkClosing('Backend is stopping')
        return read(playlistId, limit)

    monkeypatch.setattr(client, 'get_playlist', interrupted)
    with pytest.raises(WorkClosing):
        sync.sync_all(store, {iid: client}, 100, automatic=True)
    assert store.settings.get_setting('last_sync_at') is None
    reopened = Store(store._db_path)
    reopened._bind_repositories()
    try:
        progress = sync_state.state(reopened)['accounts'][str(iid)]['resources']
        assert progress['playlists']['items']['PL0']['status'] == 'complete'
        assert progress['playlists']['items']['PL1']['status'] == 'partial'
        assert progress['playlists']['items']['PL1']['failures'] == 1
        assert 'PL2' not in progress['playlists']['items']
        assert reopened.tracks.item_rating(iid, 'v0')['status'] == 'LIKE'
        monkeypatch.setattr(client, 'get_playlist', read)
        # Another shutdown immediately after the resume's listing checkpoint
        # must retain the completed playlists and existing retry deadlines too.
        checkpoint = reopened.sync.checkpoint

        def stop_after_checkpoint(*args, **kwargs):
            checkpoint(*args, **kwargs)
            raise WorkClosing('Backend stopped again before reading the next playlist')

        monkeypatch.setattr(reopened.sync, 'checkpoint', stop_after_checkpoint)
        with pytest.raises(WorkClosing):
            sync.sync_all(reopened, {iid: client}, 101, automatic=True)
        progress = sync_state.state(reopened)['accounts'][str(iid)]['resources']
        assert progress['playlists']['items']['PL0']['status'] == 'complete'
        assert progress['playlists']['items']['PL1']['failures'] == 1
        monkeypatch.setattr(reopened.sync, 'checkpoint', checkpoint)
        result = sync.sync_all(reopened, {iid: client}, 102, automatic=True)
        assert client.reads['listing'] == client.reads['PL0'] == client.reads['PL1'] == 1
        assert client.reads['PL2'] == client.reads['PL3'] == client.reads['history'] == 1
        assert result['status'] == 'partial'
        assert store.settings.get_setting('last_sync_at') is None
        client.partial.clear()
        result = sync.sync_all(reopened, {iid: client}, 400, automatic=True)
        assert result['accounts'][str(iid)]['resources']['playlists']['items']['PL1']['status'] == 'complete'
        assert client.reads['PL1'] == 2 and client.reads['PL0'] == client.reads['PL2'] == 1
    finally:
        reopened.conn.close()


@pytest.mark.parametrize('failed', [False, True], ids=['expired-success', 'failed-retry'])
def test_deleted_playlist_history_does_not_reenter_active_sync(file_backed_store, failed):
    store = file_backed_store
    iid = store.accounts.upsert_account('Main', None, True)
    client = CountedClient(2)
    if failed:
        client.partial = {'PL1'}
    sync.sync_all(store, {iid: client}, 100)
    scope = playlist_scopes.resolve(store.conn, 'PL1', iid)
    store.playlist_recipes.set_recipe(scope, {'model': 'keep-curation'}, 100)
    client.deleted.append('PL1')
    client.partial.clear()
    deleted = sync.sync_all(store, {iid: client}, 200)
    assert set(deleted['accounts'][str(iid)]['resources']['playlists']['items']) == {'PL0'}
    assert {p.provider_playlist_id for p in store.playlists.get_playlists()} == (
        {'PL0'} if failed else {'PL0', 'PL1'})
    assert store.playlist_recipes.get_recipe(scope) == {'model': 'keep-curation'}
    assert sum(row['playlist_scope_id'] == scope for row in sync_state.cursors(store.conn)) == 1
    reopened = Store(store._db_path)
    reopened._bind_repositories()
    try:
        state = sync_state.state(reopened)
        assert set(state['accounts'][str(iid)]['resources']['playlists']['items']) == {'PL0'}
        for now in (400, 430, 460, 1000):
            assert not sync_due(reopened, now, 86400)
            sync.sync_all(reopened, {iid: client}, now, automatic=True)
            assert not sync_due(reopened, now + 30, 86400)
        # An incomplete new listing retains the active child's retry history.
        client.library_failed = True
        retained = sync.sync_all(reopened, {iid: client}, 1100)
        assert set(retained['accounts'][str(iid)]['resources']['playlists']['items']) == {'PL0'}
        assert not sync_due(reopened, 1200, 86400)
        client.library_failed = False
        client.deleted.remove('PL1')
        restored = sync.sync_all(reopened, {iid: client}, 1400, automatic=True)
        assert set(restored['accounts'][str(iid)]['resources']['playlists']['items']) == {'PL0', 'PL1'}
        assert playlist_scopes.resolve(reopened.conn, 'PL1', iid) == scope
        assert reopened.playlist_recipes.get_recipe(scope) == {'model': 'keep-curation'}
        assert not sync_due(reopened, 1430, 86400)
    finally:
        reopened.conn.close()


@pytest.mark.parametrize('listing', ['unverified-empty', 'exception', 'verified-empty'])
def test_only_verified_listing_can_retire_active_child_deadlines(file_backed_store, monkeypatch, listing):
    store = file_backed_store
    iid = store.accounts.upsert_account('Main', None, True)
    client = CountedClient(2)
    client.partial = {'PL1'}
    sync.sync_all(store, {iid: client}, 100)
    before = sync_state.state(store)['accounts'][str(iid)]['resources']['playlists']['items']
    actual_listing = client.get_library_playlists

    def unavailable(limit=None):
        if listing == 'exception':
            raise ValueError('Unavailable listing')
        return PlaylistSnapshot() if listing == 'verified-empty' else []

    monkeypatch.setattr(client, 'get_library_playlists', unavailable)
    sync.sync_all(store, {iid: client}, 200)
    reopened = Store(store._db_path)
    reopened._bind_repositories()
    try:
        resources = sync_state.state(reopened)['accounts'][str(iid)]['resources']
        if listing == 'verified-empty':
            assert resources['playlists']['items'] == {}
            assert {p.provider_playlist_id for p in reopened.playlists.get_playlists()} == {'PL0'}
            assert resources['playlist_listing']['status'] == 'complete'
        else:
            assert resources['playlists']['items'] == before
            assert resources['playlist_listing']['status'] == 'failed'
            assert {p.provider_playlist_id for p in reopened.playlists.get_playlists()} == {'PL0'}
        assert not sync_due(reopened, 400, 86400)
        monkeypatch.setattr(client, 'get_library_playlists', actual_listing)
        client.partial.clear()
        sync.sync_all(reopened, {iid: client}, 500, automatic=True, retry_now=listing == 'verified-empty')
        if listing != 'verified-empty':
            assert client.reads['PL0'] == 1
            assert client.reads['PL1'] == 2
        assert not sync_due(reopened, 530, 86400)
    finally:
        reopened.conn.close()


@pytest.mark.parametrize('blocked', ['manual-sync', 'recommendation-retirement'])
def test_reconnect_retry_survives_queued_work_or_retirement(store, monkeypatch, blocked):
    import logging
    import threading
    from types import SimpleNamespace

    from yt_playlist.core.activity import Activity
    from yt_playlist.web.jobs import SyncJobs

    iid = store.accounts.upsert_account("Main", None, True)
    client = CountedClient(2)
    client.partial = {"PL1"}
    sync.sync_all(store, {iid: client}, 100)
    client.partial.clear()
    entered, release = threading.Event(), threading.Event()
    ctx = SimpleNamespace(store=store, work=Activity(), jobs=SyncJobs(), setup=None,
        bridge=SimpleNamespace(connected=True, connection_id=7),
        client_provider=lambda: {iid: client}, now_fn=lambda: 101,
        rec_worker=None, enrich_worker=None, flag_auth_expired=None, clear_auth_expired=None,
        logger=logging.getLogger(__name__))
    background = BackgroundJobs(ctx)
    try:
        if blocked == 'manual-sync':
            def hold_writer():
                entered.set()
                assert release.wait(5)
            held = ctx.work.start_worker(hold_writer)
            assert entered.wait(5)
            retry = ctx.work.start_worker(background._sync)
            assert not retry.done()
            release.set()
            held.result(5)
            retry.result(5)
        else:
            store.activity_paused = True
            background._sync()
            assert not ctx.jobs.get(1)
            store.activity_paused = False
            background._sync()
    finally:
        release.set()
        ctx.work.coordinator.shutdown()
        assert ctx.work.coordinator.join(5)
    assert ctx.jobs.get(1).done
    assert not ctx.jobs.get(2)
    assert client.reads["PL1"] == 2
    assert client.reads["PL0"] == client.reads["listing"] == 1
    assert ctx.work.wait(0)


@pytest.mark.parametrize("initially_connected", [False, True], ids=["new-connection", "already-connected"])
def test_first_sync_starts_without_waiting_for_periodic_poll(store, monkeypatch, initially_connected):
    import logging
    import threading
    from types import SimpleNamespace

    from yt_playlist.core.activity import Activity
    from yt_playlist.web import jobs

    iid = store.accounts.upsert_account("Main", None, True)
    client = CountedClient()
    observed, finished = threading.Event(), threading.Event()

    class Connection:
        connection_id = 1
        is_connected = initially_connected

        @property
        def connected(self):
            value = self.is_connected
            observed.set()
            return value

    bridge = Connection()
    ctx = SimpleNamespace(store=store, work=Activity(), jobs=jobs.SyncJobs(), setup=None, bridge=bridge,
        client_provider=lambda: {iid: client}, now_fn=lambda: 100,
        rec_worker=None, enrich_worker=None, flag_auth_expired=None, clear_auth_expired=None,
        logger=logging.getLogger(__name__))
    from yt_playlist.composition.sync_composition import commands
    command = commands(ctx)
    original = command._run

    def sync_and_signal(*args, **kwargs):
        try:
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(command, '_run', sync_and_signal)
    background = BackgroundJobs(ctx)
    background.register('library sync', background._sync, 60)
    try:
        assert observed.wait(5), "startup did not check the connection immediately"
        if not initially_connected:
            bridge.is_connected = True
            background.wake('library sync')
        assert finished.wait(5), "the first import waited for the periodic poll"
        assert ctx.jobs.get(1).done and not ctx.jobs.get(1).error
        assert client.reads["listing"] == client.reads["PL0"] == 1
    finally:
        ctx.work.coordinator.shutdown()
        assert ctx.work.coordinator.join(5)
    assert ctx.work.wait(0)


def test_slow_update_check_cannot_delay_an_extension_connection(store, monkeypatch):
    from concurrent.futures import Future
    import logging
    import threading
    from types import SimpleNamespace

    from fastapi.testclient import TestClient
    from yt_playlist.providers import genres
    from yt_playlist.web import app as web_app
    from yt_playlist.web.routes import app_update
    from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN

    iid = store.accounts.upsert_account("Main", None, True)
    client = CountedClient()
    checking, finish_update, synced = (threading.Event() for _ in range(3))
    def slow_update(self):
        checking.set()
        assert finish_update.wait(15)

    def start(self, *, full):
        self.register('release check', self._update, 60)
        self.register('library sync', self._sync, 60, delay=60)

    monkeypatch.setattr(BackgroundJobs, '_update', slow_update)
    monkeypatch.setattr(BackgroundJobs, 'start', start)
    # Keep actual startup and socket dispatch. The network wait remains held;
    # connecting the extension itself must not require the coordinator writer.
    # Genre matching and unrelated page registration are completed inputs.
    monkeypatch.setattr(genres, 'configure', Mock())
    monkeypatch.setattr(web_app, 'build_all', lambda ctx: [app_update.build(ctx)])
    app = web_app.create_app(store, lambda: {iid: client}, now_fn=lambda: 100, background_work=True)
    ctx = app.state.ctx
    ctx.setup = None
    worker = SimpleNamespace(start_ticker=lambda: None,
        trigger=synced.set, shutdown=lambda: None, finish_shutdown=lambda: None)
    ctx.rec_worker = ctx.enrich_worker = worker
    monkeypatch.setattr(ctx.radio, "prepare", lambda: None)
    ctx.logger = logging.getLogger(__name__)
    try:
        with TestClient(app) as browser:
            try:
                assert checking.wait(5)
                with browser.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as socket:
                    # A pending transport response is independent of the writer
                    # turn, including pairing persistence queued on connection.
                    reply = Future()
                    with ctx.bridge._lock:
                        ctx.bridge._pending[12345] = reply
                    socket.send_json({'id': 12345, 'status': 200, 'body': 'ready'})
                    assert reply.result(2) == (200, 'ready')
                    assert not finish_update.is_set()
                    finish_update.set()
                    assert synced.wait(5)
                    assert client.reads["listing"] == client.reads["PL0"] == 1
            finally:
                finish_update.set()
    finally:
        finish_update.set()
    assert ctx.work.wait(0)


def test_2263_deleted_gc_playlist_shell_is_dropped_without_skipping_or_retrying(file_backed_store):
    import json
    from yt_playlist.integrations.youtube_music_errors import PlaylistBrowseShell
    from yt_playlist.util.action_kinds import GC_GENERATED

    store = file_backed_store
    iid = store.accounts.upsert_account('Main', None, True)
    client = CountedClient(2)
    client.partial = {'PL1'}
    sync.sync_all(store, {iid: client}, 100)

    # Simulate GC deletion: local playlist removed and executed gc_generated deletion action recorded,
    # while stale playlist_listing.entries (or a ghost YTM tile) still lists PL1 whose browse returns a shell.
    pl1 = next((p for p in store.playlists.get_playlists() if p.provider_playlist_id == 'PL1'), None)
    if pl1 is not None:
        store.playlists.remove_playlist(pl1.id)
    action_id = store.actions.record_action(
        GC_GENERATED,
        json.dumps({'ytm': 'PL1', 'title': 'Playlist 1'}),
        '{}',
        'executed',
        json.dumps({'deletions': [{'identity': iid, 'ytm': 'PL1', 'title': 'Playlist 1', 'phase': 'complete'}]}),
        150.0,
    )
    assert action_id
    assert store.actions.has_completed_deletion(iid, 'PL1')

    def browse_shell(pid, limit=None):
        client.reads[pid] = client.reads.get(pid, 0) + 1
        if pid == 'PL1':
            raise PlaylistBrowseShell('playlist', 'playlist snapshot browse returned only page metadata', {}, 1)
        return CountedClient.get_playlist(client, pid, limit=limit)

    client.get_playlist = browse_shell
    before_reads = client.reads['PL1']
    result = sync.sync_all(store, {iid: client}, 500, automatic=True)
    resources = result['accounts'][str(iid)]['resources']
    # Known-deleted playlist is tried at most once (no 3x retry), then dropped cleanly.
    assert client.reads['PL1'] == before_reads + 1
    assert resources['playlists']['skipped'] == 0
    assert resources['playlists']['status'] == 'complete'
    assert 'PL1' not in resources['playlists']['items']
    assert all(e['playlistId'] != 'PL1' for e in resources['playlist_listing']['entries'])
    assert not sync_due(store, 530, 86400)


def test_2263_active_playlist_browse_shell_still_skips_and_preserves_cache(file_backed_store):
    from yt_playlist.integrations.youtube_music_errors import PlaylistBrowseShell

    store = file_backed_store
    iid = store.accounts.upsert_account('Main', None, True)
    client = CountedClient(2)
    sync.sync_all(store, {iid: client}, 100)

    def browse_shell(pid, limit=None):
        if pid == 'PL1':
            raise PlaylistBrowseShell('playlist', 'playlist snapshot browse returned only page metadata', {}, 1)
        return CountedClient.get_playlist(client, pid, limit=limit)

    client.get_playlist = browse_shell
    # PL1 is still present in certified listing and has no completed deletion -> must be skipped conservatively.
    result = sync.sync_all(store, {iid: client}, 90000, automatic=True)
    resources = result['accounts'][str(iid)]['resources']
    assert resources['playlists']['skipped'] == 1
    assert resources['playlists']['items']['PL1']['status'] == 'failed'
    assert any(p.provider_playlist_id == 'PL1' for p in store.playlists.get_playlists())
