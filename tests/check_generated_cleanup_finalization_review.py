"""Independent acceptance of the real scheduled generated-collection path."""
import json
import logging
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from tests.test_undo_recovery import RecoveryClient
from yt_playlist.core import fao
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import BACKGROUND
from yt_playlist.library import playlist_backups, playlist_deletion, playlist_gc_retry, playlist_generated
from yt_playlist.rec.rec_worker import RecWorker


@pytest.mark.parametrize(('mirrored', 'lost_reply'), [
    pytest.param(False, False, id='without-mirror'),
    pytest.param(True, False, id='mirrored'),
    pytest.param(True, True, id='mirrored-lost-delete-reply'),
])
def test_scheduled_collection_preserves_protected_playlists_and_independent_progress(
        file_backed_store, tmp_path, monkeypatch, caplog, record_property, request, mirrored, lost_reply):
    store = file_backed_store
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    account = store.accounts.upsert_account('Review', None, True)
    clock, connected, current = [100 * 86400.], [False], [None]
    acquired, publications, turns, results = [], [], [], []
    sources = [store.tracks.upsert_track(video, video, 'Artist', None, 200, True)
               for video in ('a', 'b')]
    entries = [(source, store.tracks.catalog_subject(source)['recording_id'], None)
               for source in sources]
    ids = {}
    for title in ('EARLY', 'LATER', 'PROTECTED', 'RECENT'):
        created = clock[0] - 1 if title == 'RECENT' else 1
        if mirrored:
            pid = store.playlists.upsert_playlist(account, title, title, 2, '', created)
            store.playlists.set_playlist_tracks(pid, sources)
            store.playlists.mark_generated_playlist(title)
        else:
            pid = store.playlists.create_device_playlist(title, entries, generated=True,
                                                        account_id=account, now=created)
        ids[title] = pid

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                current[0].coordinator.current, get_ident())

    class Provider(RecoveryClient):
        def get_playlist(self, playlistId, limit=None):
            acquired.append(phase('get:' + playlistId))
            if playlistId == 'EARLY' and not connected[0] and not lost_reply:
                raise OSError('Controlled unavailable early playlist')
            return super().get_playlist(playlistId, limit)

        def get_library_playlists(self, limit=None):
            acquired.append(phase('listing'))
            return super().get_library_playlists(limit)

        def delete_playlist(self, playlistId):
            acquired.append(phase('delete:' + playlistId))
            action = store.actions.get_pending_deletion(account, playlistId)
            assert action is not None
            entry, = json.loads(action.undo_json)['deletions']
            assert entry['backup'] and entry['phase'] == 'uncertain'
            saved = json.loads(fao.read(entry['backup']).bytes)
            assert saved['identity_id'] == account and saved['ytm_playlist_id'] == playlistId
            assert [row['video_id'] for row in saved['tracks']] == ['a', 'b']
            receipt, = store.conn.execute(
                "SELECT file_status FROM collection_file_writes WHERE kind='playlist-backup' "
                'AND playlist_provider_id=?', (playlistId,)).fetchall()
            assert receipt['file_status'] == 'ready'
            result = super().delete_playlist(playlistId)
            if playlistId == 'EARLY' and not connected[0] and lost_reply:
                raise OSError('Controlled accepted deletion with a lost reply')
            return result

    provider = Provider({title: ['a', 'b'] for title in ids})
    for module in (playlist_backups, playlist_deletion):
        monkeypatch.setattr(module, 'with_retry', lambda fn, **_kwargs: fn())
    collect = playlist_generated.gc_generated_playlists
    drained = [None]

    def observed_collection(*args, **kwargs):
        turns.append(phase('scheduled-generated-collection'))
        try:
            value = collect(*args, **kwargs)
            results.append(value)
            return value
        finally:
            drained[0].set()

    monkeypatch.setattr(playlist_generated, 'gc_generated_playlists', observed_collection)

    def start():
        protected = {'PROTECTED' if mirrored else ids['PROTECTED']}
        ctx = SimpleNamespace(store=store, client_provider=lambda: {account: provider},
                              now_fn=lambda: clock[0], logger=logging.getLogger(__name__),
                              music_player=SimpleNamespace(protected_playlists=lambda: protected))
        worker = RecWorker(ctx, gc_initial_s=0)
        work = worker.work
        current[0] = work
        drained[0] = Event()
        finalize = work.coordinator.finalize

        def observed_finalize(target, *args, **kwargs):
            def publish(*values, **options):
                publications.append(phase(getattr(target, '__qualname__', type(target).__name__)))
                return target(*values, **options)
            return finalize(publish, *args, **kwargs)

        monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
        periodic = worker._periodic

        def selected_periodic(name, target, interval, delay):
            if name == 'generated collection':
                periodic(name, target, interval, delay)

        monkeypatch.setattr(worker, '_periodic', selected_periodic)
        worker.start_ticker()
        assert drained[0].wait(10), 'The normal scheduled collection turn did not finish'
        work.coordinator.call(lambda: None, priority=BACKGROUND)
        return worker, work

    def stop(worker, work):
        worker.shutdown()
        worker.join(5)
        work.close_admission()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)

    worker, work = start()
    try:
        retained = {title: store.playlists.get_playlist(pid) is not None for title, pid in ids.items()}
        retries = playlist_gc_retry.states(store)
        record_property('entry_point', 'RecWorker.start_ticker -> generated collection -> CollectionCommands.generated -> real collector')
        record_property('mirrored', mirrored)
        record_property('lost_delete_reply', lost_reply)
        record_property('first_retained_playlists', retained)
        record_property('first_saved_retries', retries)
        record_property('first_actions', [(row.kind, row.status, row.undo_json)
                                         for row in store.actions.get_actions()])
        record_property('first_remote_deletions', list(provider.deleted))
        record_property('first_results', results)
        record_property('first_provider_phases', acquired)
        record_property('first_publication_phases', publications)
        record_property('first_scheduled_phases', turns)
        record_property('worker_messages', [row.getMessage() for row in caplog.records])
        assert retained['PROTECTED'] and retained['RECENT']
        assert not retained['LATER'], 'The later available eligible playlist was not collected'
        assert retained['EARLY'] == mirrored
        first_deletions = ['EARLY', 'LATER'] if lost_reply else ['LATER'] if mirrored else []
        assert provider.deleted == first_deletions
        assert bool(retries) == mirrored
        completed = [action for action in store.actions.get_actions() if action.status == 'executed']
        assert len(completed) == (1 if mirrored else 2)
        for action in completed:
            undo = json.loads(action.undo_json)
            saved = json.loads(fao.read(undo['backup']).bytes)
            assert saved['identity_id'] == account
            if mirrored:
                assert saved['ytm_playlist_id'] == 'LATER'
                assert all(entry['phase'] == 'complete' for entry in undo['deletions'])
            else:
                assert len(saved['local_playlist']['entries']) == len(entries)
    finally:
        stop(worker, work)

    if mirrored:
        saved_retries = playlist_gc_retry.states(store)
        saved_actions = [(row.id, row.status, row.undo_json) for row in store.actions.get_actions()]
        path = store._db_path
        store.conn.close()
        store = Store.open_current(path)
        request.addfinalizer(store.conn.close)
        assert playlist_gc_retry.states(store) == saved_retries
        assert [(row.id, row.status, row.undo_json) for row in store.actions.get_actions()] == saved_actions
        record_property('exact_retry_and_actions_after_database_reopen', True)
        clock[0] = playlist_gc_retry.next_retry_at(store) + 1
        connected[0] = True
        worker, work = start()
        try:
            assert store.playlists.get_playlist(ids['EARLY']) is None
            assert provider.deleted == (['EARLY', 'LATER'] if lost_reply else ['LATER', 'EARLY'])
            assert playlist_gc_retry.states(store) == {}
            assert len(store.actions.get_actions()) == 2
            assert all(action.status == 'executed' for action in store.actions.get_actions())
            assert all(store.playlists.get_playlist(ids[title]) is not None
                       for title in ('PROTECTED', 'RECENT'))
        finally:
            stop(worker, work)

    record_property('final_provider_phases', acquired)
    record_property('final_publication_phases', publications)
    assert all(row[1:3] == (1, True) for row in acquired + turns)
    assert publications and all(row[1:3] == (0, True) for row in publications)
