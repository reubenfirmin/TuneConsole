"""Forward deletion keeps a discoverable recovery journal across uncertain writes and restarts."""
import json
import os
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from ytmusicapi.exceptions import YTMusicServerError

from tests.test_undo_recovery import RecoveryClient
from tests.store_fixture_support import _file_consumer_store, bounded_consumer_schema, without_query_timing
from yt_playlist.core import fao
from yt_playlist.composition.store import Store
from yt_playlist.library import executor, playlist_backups, playlist_commands, playlist_undo
from yt_playlist.controllers.youtube import playlist_deletion
from yt_playlist.library import generated_acquisition as playlist_generated
from yt_playlist.controllers.youtube.playlist_snapshot import PlaylistAbsenceUncertain
from yt_playlist.rec.actions import take_action
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.usefixtures('without_query_timing')


@pytest.fixture(scope='session')
def _pristine_current_schema(_pristine_empty_schema):
    return _pristine_empty_schema


@pytest.fixture
def file_backed_store(tmp_path, _pristine_current_schema):
    with _file_consumer_store(tmp_path, _pristine_current_schema) as store:
        yield store


@pytest.fixture
def deletion(file_backed_store, tmp_path, monkeypatch):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    store = file_backed_store
    database = store._db_path
    identity = store.accounts.upsert_account("Main", None, True)
    source = store.playlists.upsert_playlist(identity, "SOURCE", "Source", 2, "", 1)
    keeper = store.playlists.upsert_playlist(identity, "KEEP", "Keeper", 2, "", 1)
    client = RecoveryClient({"SOURCE": ["a", "b"], "KEEP": ["a", "b"]})
    return store, database, identity, source, keeper, client


def _reopen(database):
    store = Store(database)
    store.conn.execute('PRAGMA synchronous=OFF')
    store.init_schema()
    return store


@pytest.mark.parametrize('listing,second_present,confirmed,reads', [
    (['SOURCE'], False, False, 1),
    ([], True, False, 2),
    ([], False, True, 2),
])
def test_deletion_requires_listing_and_second_detail_to_agree_on_absence(
        listing, second_present, confirmed, reads):
    class Provider:
        detail_reads = 0

        def get_playlist(self, playlist_id, limit=None):
            self.detail_reads += 1
            if self.detail_reads == 2 and second_present:
                return {'tracks': [{'videoId': 'song'}], 'trackCount': 1}
            raise YTMusicServerError('Server returned HTTP 404: Not Found.')

        def get_library_playlists(self, limit=None):
            assert limit is None
            return [{'playlistId': value} for value in listing]

    provider = Provider()
    if confirmed:
        assert playlist_deletion._deletion_confirmed(provider, 'SOURCE')
    else:
        with pytest.raises(PlaylistAbsenceUncertain):
            playlist_deletion._deletion_confirmed(provider, 'SOURCE')
    assert provider.detail_reads == reads


def test_accepted_delete_with_temporary_404_keeps_backup_and_pending_journal(deletion, monkeypatch):
    store, _, identity, source, _, client = deletion
    accepted = []
    original_get = client.get_playlist

    def delayed_delete(playlist_id):
        accepted.append(playlist_id)
        return 'STATUS_SUCCEEDED'

    def temporary_404(playlist_id, limit=None):
        if accepted and playlist_id == 'SOURCE':
            raise YTMusicServerError('Server returned HTTP 404: Not Found.')
        return original_get(playlist_id, limit=limit)

    monkeypatch.setattr(client, 'delete_playlist', delayed_delete)
    monkeypatch.setattr(client, 'get_playlist', temporary_404)
    action_id = playlist_deletion.queue_playlist_delete(store, source, 3)
    with pytest.raises(ValueError, match='Deletion was not confirmed'):
        playlist_deletion.run_playlist_delete(store, action_id, {identity: client}, 4)
    action = store.actions.get_action(action_id)
    entry, = json.loads(action.undo_json)['deletions']
    assert accepted == ['SOURCE']
    assert action.status == 'delete_pending' and entry['phase'] == 'uncertain'
    assert Path(entry['backup']).is_file()
    assert store.playlists.get_playlist(source) is not None

    with pytest.raises(ValueError, match='still unconfirmed'):
        playlist_deletion.reconcile_deletion(store, action_id, {identity: client}, 5)
    assert accepted == ['SOURCE']
    assert store.actions.get_action(action_id).status == 'delete_pending'
    assert store.playlists.get_playlist(source) is not None

    del client._tracks['SOURCE']
    completed = playlist_deletion.reconcile_deletion(store, action_id, {identity: client}, 6)
    assert completed.status == 'executed'
    assert store.playlists.get_playlist(source) is None
    assert Path(entry['backup']).is_file()
    assert accepted == ['SOURCE']


def test_queued_delete_survives_restart_and_removes_local_row_before_youtube(deletion):
    store, database, identity, source, _, client = deletion
    action_id = playlist_deletion.queue_playlist_delete(store, source, 3)
    assert client.deleted == []
    assert store.playlists.get_playlist(source).playlist_scope_id in store.playlists.get_hidden_playlists()
    assert playlist_deletion.queued_playlist_deletions(store) == [action_id]
    reopened = _reopen(database)
    try:
        assert playlist_deletion.queued_playlist_deletions(reopened) == [action_id]
        playlist_deletion.run_playlist_delete(reopened, action_id, {identity: client}, 4)
        assert client.deleted == ['SOURCE']
        assert reopened.playlists.get_playlist(source) is None
        assert reopened.actions.get_action(action_id).status == 'executed'
    finally:
        reopened.conn.close()


@pytest.mark.parametrize('lost_reply', [False, True])
def test_failed_background_delete_needs_confirmed_presence_for_retry_card(deletion, lost_reply):
    store, _, identity, source, _, client = deletion
    action_id = playlist_deletion.queue_playlist_delete(store, source, 3)
    client.reject_delete = not lost_reply
    client.lose_delete = lost_reply
    with pytest.raises((ValueError, TimeoutError)):
        playlist_deletion.run_playlist_delete(store, action_id, {identity: client}, 4)
    cards = [item for item in take_action(store, 5, {}) if item.kind == 'playlist_delete']
    if lost_reply:
        assert store.actions.get_action(action_id).status == 'executed'
        assert cards == []
        assert playlist_deletion.queued_playlist_deletions(store) == []
    else:
        assert store.actions.get_action(action_id).status == 'delete_failed'
        assert len(cards) == 1 and cards[0].cta_href == f'/actions/{action_id}/retry-deletion'
        client.reject_delete = False
        app = create_app(store, lambda: {identity: client}, now_fn=lambda: 6,
                         background_work=False)
        response = TestClient(app, base_url='http://127.0.0.1').post(f'/actions/{action_id}/retry-deletion',
                                        follow_redirects=False)
        assert response.status_code == 303
        retry_id, = playlist_deletion.queued_playlist_deletions(store)
        assert retry_id != action_id
        playlist_deletion.run_playlist_delete(store, retry_id, {identity: client}, 7)
        assert client.deleted == ['SOURCE']
        assert [item for item in take_action(store, 8, {}) if item.kind == 'playlist_delete'] == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory durability")
def test_first_backup_syncs_directory_ancestors_and_file_before_intent_and_delete(deletion, monkeypatch, tmp_path):
    store, _, _, source, _, client = deletion
    home = tmp_path / 'new-parent' / 'data'
    backups = home / 'backups'
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(home))
    synced = set()
    fsync = fao.os.fsync

    def observe(fd):
        info = os.fstat(fd)
        fsync(fd)
        if stat.S_ISDIR(info.st_mode):
            for directory in (home.parent, home, backups):
                if directory.exists() and os.path.samestat(info, directory.stat()):
                    synced.add(directory)
        else:
            synced.add('file')

    monkeypatch.setattr(fao.os, 'fsync', observe)
    record_action = store.actions.record_action

    def record(*args, **kwargs):
        assert synced == {home.parent, home, backups, 'file'}
        return record_action(*args, **kwargs)

    monkeypatch.setattr(store.actions, 'record_action', record)
    delete = client.delete_playlist

    def delete_after_publication(playlist_id):
        assert synced == {home.parent, home, backups, 'file'}
        return delete(playlist_id)

    client.delete_playlist = delete_after_publication
    playlist_commands.delete_playlist(store, source, client, 3)
    assert client.deleted == ['SOURCE']


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory durability")
@pytest.mark.parametrize('ancestor', ['data', 'parent'])
def test_parent_sync_failure_prevents_delete_and_retry_resyncs_existing_directory(
        deletion, monkeypatch, tmp_path, ancestor):
    store, _, _, source, _, client = deletion
    home = tmp_path / 'new-parent' / 'data'
    backups = home / 'backups'
    target = home if ancestor == 'data' else home.parent
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(home))
    fsync = fao.os.fsync
    attempt = 'initial'
    events = []

    def fail_once(fd):
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode) and os.path.samestat(info, target.stat()):
            if not events:
                events.append((attempt, 'sync_failed'))
                raise OSError('parent sync failed')
            fsync(fd)
            events.append((attempt, 'synced'))
            return
        return fsync(fd)

    monkeypatch.setattr(fao.os, 'fsync', fail_once)
    record_action = store.actions.record_action

    def record_after_resync(*args, **kwargs):
        assert attempt == 'retry' and (attempt, 'synced') in events
        result = record_action(*args, **kwargs)
        events.append((attempt, 'intent'))
        return result

    monkeypatch.setattr(store.actions, 'record_action', record_after_resync)
    delete = client.delete_playlist

    def delete_after_intent(playlist_id):
        assert events[-1] == ('retry', 'intent')
        events.append((attempt, 'delete'))
        return delete(playlist_id)

    monkeypatch.setattr(client, 'delete_playlist', delete_after_intent)
    with pytest.raises(OSError, match='parent sync failed'):
        playlist_commands.delete_playlist(store, source, client, 3)
    assert events == [('initial', 'sync_failed')]
    assert backups.is_dir()
    assert client.deleted == []
    assert store.actions.get_actions() == []
    assert store.playlists.get_playlist(source) is not None

    attempt = 'retry'
    playlist_commands.delete_playlist(store, source, client, 4)
    retry_stages = [stage for run, stage in events if run == 'retry']
    assert retry_stages[-2:] == ['intent', 'delete']
    assert retry_stages[:-2] and set(retry_stages[:-2]) == {'synced'}
    assert client.deleted == ['SOURCE']
    action, = store.actions.get_actions()
    assert action.status == 'executed'


@pytest.mark.parametrize("hold_at", ["backup", "delete"])
def test_repeated_frontend_deletion_reuses_saved_intent_while_worker_waits(
        deletion, monkeypatch, tmp_path, hold_at):
    store, _, identity, source, _, client = deletion
    entered, release = threading.Event(), threading.Event()
    original = client.get_playlist if hold_at == "backup" else client.delete_playlist

    def blocked_provider(*args, **kwargs):
        if args[0] == "SOURCE" and not release.is_set():
            entered.set()
            assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(client, "get_playlist" if hold_at == "backup" else "delete_playlist",
                        blocked_provider)
    app = create_app(store, lambda: {identity: client}, now_fn=lambda: 3,
                     background_work=False)
    with TestClient(app, base_url="http://localhost") as http:
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                assert http.post('/playlists/delete', data={'ids': str(source)}).status_code == 200
                assert entered.wait(5)
                owner, = store.actions.get_actions()
                repeated = pool.submit(http.post, '/playlists/delete', data={'ids': str(source)})
                assert repeated.result(timeout=3).status_code == 200
                assert [action.id for action in store.actions.get_actions()] == [owner.id]
                assert store.actions.get_pending_deletion(identity, 'SOURCE').id == owner.id
                assert store.playlists.get_playlist(source) is not None
                assert client.deleted == []
            finally:
                release.set()
        deadline = time.monotonic() + 10
        while store.actions.get_action(owner.id).status != 'executed' and time.monotonic() < deadline:
            threading.Event().wait(.01)
        assert store.actions.get_action(owner.id).status == 'executed'
        assert client.deleted == ["SOURCE"]
        entry, = json.loads(store.actions.get_action(owner.id).undo_json)['deletions']
        assert Path(entry['backup']).is_file()
        assert not (tmp_path / 'undo-locks').exists()
        assert http.post(f'/undo/{owner.id}', follow_redirects=False).status_code == 303
        assert len(client.created) == 1
        assert [track['videoId'] for track in client._tracks['PL_NEW_0']] == ['a', 'b']
        assert store.actions.get_action(owner.id).status == 'undone'


@pytest.mark.parametrize("operation", ["manual", "empty", "planned", "generated"])
@pytest.mark.usefixtures('native_sql_calls')
def test_backup_and_intent_are_committed_before_transport_and_survive_lost_reply(deletion, operation):
    store, database, identity, source, keeper, client = deletion
    if operation == "empty":
        client._tracks["SOURCE"] = []
    elif operation == "generated":
        store.playlists.set_playlist_group("SOURCE", "Generated")
        store.playlists.set_playlist_provenance("SOURCE", origin="tuneconsole", adopted=False)
    original = client.delete_playlist

    def lose_reply(playlist_id):
        reader = _reopen(database)  # another process can discover the intent before the write
        try:
            action, = reader.actions.get_actions()
            assert action.status == "delete_pending"
            undo = json.loads(action.undo_json)
            entry, = undo["deletions"]
            assert entry["phase"] == "uncertain" and entry["ytm"] == playlist_id
            step = reader.conn.execute(
                "SELECT s.phase,s.outcome,s.backup_status,t.claim_token FROM action_steps s "
                "JOIN action_targets t ON t.id=s.target_id AND t.action_id=s.action_id "
                "WHERE s.action_id=? AND s.operation='delete_playlist'", (action.id,)).fetchone()
            assert tuple(step[:3])==('uncertain','unknown','verified') and step['claim_token']
            backup = json.loads(fao.read(entry['backup']).bytes)
            assert backup["ytm_playlist_id"] == playlist_id
            assert [t["video_id"] for t in backup["tracks"]] == ([] if operation == "empty" else ["a", "b"])
        finally:
            reader.conn.close()
        original(playlist_id)
        raise TimeoutError("Deletion reply lost")

    client.delete_playlist = lose_reply
    if operation == "planned":
        aid = executor.store_plan(store, executor.MergePlan(source, keeper, [], []), "delete", "SOURCE", 2)
        run = lambda: executor.execute_planned(store, aid, {identity: client}, 3)
    elif operation == "empty":
        run = lambda: playlist_commands.delete_empty_playlist(store, source, client, 3)
    elif operation == "generated":
        run = lambda: playlist_generated.gc_generated_playlists(store, {identity: client}, 10 * 86400, grace_days=1)
    else:
        run = lambda: playlist_commands.delete_playlist(store, source, client, 3)
    if operation == "generated":
        assert run() == []
    else:
        with pytest.raises(TimeoutError, match="reply lost"):
            run()
    action, = store.actions.get_actions()
    assert action.status == "delete_pending"
    reopened = _reopen(database)
    try:
        playlist_deletion.reconcile_deletion(reopened, action.id, {identity: client}, 4)
        assert reopened.actions.get_action(action.id).status == "executed"
        assert reopened.playlists.get_playlist(source) is None
        playlist_undo.undo_action(reopened, action.id, {identity: client}, 5)
        assert reopened.actions.get_action(action.id).status == "undone"
        assert len(client.created) == 1
        assert client.deleted == ["SOURCE"]
    finally:
        reopened.conn.close()


@pytest.mark.parametrize("failure", ["local_database", "completion_record"])
def test_restart_after_remote_delete_recovers_local_or_completion_failure(deletion, monkeypatch, failure):
    store, database, identity, source, _, client = deletion
    with monkeypatch.context() as patch:
        if failure == "local_database":
            def fail(*args, **kwargs):
                raise OSError("Local database unavailable")
            patch.setattr(store.playlists, "remove_playlist", fail)
        else:
            update = store.actions.save_deletion_progress

            def fail(action_id, undo, *args, **kwargs):
                if playlist_deletion.deletion_status(undo) == "executed":
                    raise SystemExit("Process interrupted before completion recording")
                return update(action_id, undo, *args, **kwargs)
            patch.setattr(store.actions, "save_deletion_progress", fail)
        with pytest.raises((OSError, SystemExit)):
            playlist_commands.delete_playlist(store, source, client, 2)
    action, = store.actions.get_actions()
    assert action.status == "delete_pending"
    assert json.loads(action.undo_json)["deletions"][0]["phase"] == "remote_complete"
    reopened = _reopen(database)
    try:
        playlist_deletion.reconcile_deletion(reopened, action.id, {identity: client}, 3)
        assert reopened.actions.get_action(action.id).status == "executed"
        assert reopened.playlists.get_playlist(source) is None
        assert client.deleted == ["SOURCE"]
    finally:
        reopened.conn.close()


def test_repeated_manual_request_reconciles_lost_reply_without_deleting_again(deletion):
    store, _, _, source, _, client = deletion
    client.lose_delete = True
    with pytest.raises(TimeoutError):
        playlist_commands.delete_playlist(store, source, client, 2)
    backup = playlist_commands.delete_playlist(store, source, client, 3)
    assert Path(backup).is_file()
    assert len(store.actions.get_actions()) == 1 and client.deleted == ["SOURCE"]


def test_collection_sees_intent_created_mid_sweep_without_loading_history(deletion, monkeypatch):
    store, _, identity, source, keeper, client = deletion
    for ytm in ("SOURCE", "KEEP"):
        store.playlists.set_playlist_group(ytm, "Generated")
        store.playlists.set_playlist_provenance(ytm, origin="tuneconsole", adopted=False)
    original = client.delete_playlist

    def delete(ytm):
        result = original(ytm)
        if ytm == "KEEP":
            raise TimeoutError("Deletion reply lost")
        # A different request starts deleting the next playlist during this sweep.
        with pytest.raises(TimeoutError, match="reply lost"):
            playlist_commands.delete_playlist(store, keeper, client, 2)
        return result

    def no_history():
        pytest.fail("Deletion admission must not load the full action log")

    # SOURCE's deletion creates the pending KEEP deletion before the sweep reaches KEEP.
    playlists = {playlist.id: playlist for playlist in store.playlists.get_playlists()}
    monkeypatch.setattr(store.playlists, "get_quarantined_playlists", lambda: [playlists[source], playlists[keeper]])
    monkeypatch.setattr(client, "delete_playlist", delete)
    monkeypatch.setattr(store.actions, "get_actions", no_history)

    collected = playlist_generated.gc_generated_playlists(
        store, {identity: client}, 10 * 86400, grace_days=1)

    assert {item["ytm"] for item in collected} == {"SOURCE", "KEEP"}
    assert all(Path(item["backup"]).is_file() for item in collected)
    assert client.deleted == ["SOURCE", "KEEP"]
    assert store.playlists.get_playlist(source) is None
    assert store.playlists.get_playlist(keeper) is None
    assert store.actions.get_pending_deletion(identity, "KEEP") is None


def test_unreadable_outcome_blocks_undo_then_preserves_surviving_original(deletion, monkeypatch):
    store, _, identity, source, _, client = deletion

    def lose_request(playlist_id):
        raise TimeoutError("No reply; request may not have reached YouTube")

    monkeypatch.setattr(client, "delete_playlist", lose_request)
    with pytest.raises(TimeoutError):
        playlist_commands.delete_playlist(store, source, client, 2)
    action, = store.actions.get_actions()
    with monkeypatch.context() as patch:
        def unreadable(*args, **kwargs):
            raise ConnectionError("Disconnected")
        patch.setattr(client, "get_playlist", unreadable)
        with pytest.raises(ValueError, match="still unconfirmed"):
            playlist_undo.undo_action(store, action.id, {identity: client}, 3)
        assert store.actions.get_action(action.id).status == "delete_pending"
    result = playlist_deletion.reconcile_deletion(store, action.id, {identity: client}, 4)
    assert result.status == "delete_failed"
    assert store.playlists.get_playlist(source) is not None
    playlist_undo.undo_action(store, action.id, {identity: client}, 5)
    assert client.created == [] and client.deleted == []
    assert store.actions.get_action(action.id).status == "undone"


def test_failed_intent_commit_never_authorizes_transport(deletion, monkeypatch):
    store, _, _, source, _, client = deletion

    def unavailable(*args, **kwargs):
        raise OSError("Intent commit failed")

    monkeypatch.setattr(store.actions, "record_action", unavailable)
    with pytest.raises(OSError):
        playlist_commands.delete_playlist(store, source, client, 2)
    assert client.deleted == [] and store.playlists.get_playlist(source) is not None


def test_merge_interruption_keeps_one_owner_with_keeper_and_source_recovery(deletion, monkeypatch):
    from yt_playlist.controllers.youtube.playlist_deletion import run_playlist_delete

    store, database, identity, source, keeper, client = deletion
    for pid, vids in ((keeper, ["a", "b"]), (source, ["a", "b"])):
        tids = [store.tracks.upsert_track(v, v.upper(), "Artist", None, 200) for v in vids]
        store.playlists.set_playlist_tracks(pid, tids)

    def interrupted(playlist_id):
        raise SystemExit("Process died in transport")

    monkeypatch.setattr(client, "delete_playlist", interrupted)
    executor.apply_result(store, {identity: client}, [keeper, source], ["a", "b"], keeper, 2)
    action, = store.actions.get_actions()
    with pytest.raises(SystemExit):
        run_playlist_delete(store, action.id, {identity: client}, 2)
    reopened = _reopen(database)
    try:
        action, = reopened.actions.get_actions()
        assert action.kind == "apply_merge" and action.status == "delete_pending"
        undo = json.loads(action.undo_json)
        assert undo["restored"][0]["prev"] == ["a", "b"]
        assert len(undo["backups"]) == len(undo["deletions"]) == 1
    finally:
        reopened.conn.close()


def test_action_log_recovers_pending_deletion_on_startup(deletion):
    store, _, identity, source, _, client = deletion
    client.lose_delete = True
    with pytest.raises(TimeoutError):
        playlist_commands.delete_playlist(store, source, client, 2)
    action, = store.actions.get_actions()
    with TestClient(create_app(store, lambda: {identity: client}, now_fn=lambda: 3),
                    base_url="http://127.0.0.1") as web:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and store.actions.get_action(action.id).status != 'executed':
            time.sleep(0.05)
        assert store.actions.get_action(action.id).status == 'executed'
        html = web.get("/actions").text
        assert 'delete playlist “Source”' in html
        assert f'/undo/{action.id}' in html
        assert f'/actions/{action.id}/recheck-deletion' not in html
        assert client.deleted == ["SOURCE"]
