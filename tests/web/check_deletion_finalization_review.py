"""Independent normal deletion admission and recurring recovery checks."""
import json
from pathlib import Path
from threading import Event, get_ident

import pytest
from fastapi.testclient import TestClient

from tests.test_undo_recovery import RecoveryClient
from yt_playlist.core.store import Store
from yt_playlist.library import playlist_backups, playlist_deletion
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('early_failure', ['unavailable-before-backup', 'accepted-delete-lost-reply'])
def test_http_deletion_queue_preserves_later_progress_and_recovers_without_duplicate_delete(
        file_backed_store, tmp_path, monkeypatch, record_property, request, early_failure):
    store = file_backed_store
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    account = store.accounts.upsert_account('Review', None, True)
    early = store.playlists.upsert_playlist(account, 'EARLY', 'Early', 2, '', 1)
    later = store.playlists.upsert_playlist(account, 'LATER', 'Later', 2, '', 1)
    acquired, publications = [], []
    current, connected = [None], [False]

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                current[0].coordinator.current, get_ident())

    class Provider(RecoveryClient):
        def get_playlist(self, playlistId, limit=None):
            acquired.append(phase('get:' + playlistId))
            if playlistId == 'EARLY' and not connected[0] and (
                    early_failure == 'unavailable-before-backup' or playlistId in self.deleted):
                raise OSError('Controlled unavailable early playlist')
            return super().get_playlist(playlistId, limit)

        def get_library_playlists(self, limit=None):
            acquired.append(phase('listing'))
            return super().get_library_playlists(limit)

        def delete_playlist(self, playlistId):
            acquired.append(phase('delete:' + playlistId))
            result = super().delete_playlist(playlistId)
            if playlistId == 'EARLY' and early_failure == 'accepted-delete-lost-reply':
                raise TimeoutError('Controlled lost accepted-delete reply')
            return result

    provider = Provider({'EARLY': ['a', 'b'], 'LATER': ['b', 'a']})
    for module in (playlist_backups, playlist_deletion):
        monkeypatch.setattr(module, 'with_retry', lambda fn, **_kwargs: fn())

    def application():
        app = create_app(store, lambda: {account: provider}, now_fn=lambda: 1000.,
                         background_work=False)
        ctx = app.state.ctx
        current[0] = ctx.work
        finalize = ctx.work.coordinator.finalize

        def observed_finalize(target, *args, **kwargs):
            def publish(*values, **options):
                publications.append(phase(getattr(target, '__qualname__', type(target).__name__)))
                return target(*values, **options)
            return finalize(publish, *args, **kwargs)

        monkeypatch.setattr(ctx.work.coordinator, 'finalize', observed_finalize)

        drained = [Event(), Event()]
        for index, method, pending in ((0, '_delete', '_deletions'), (1, '_recheck', '_rechecks')):
            target = getattr(ctx.background_jobs, method)

            def turn(_target=target, _pending=pending, _index=index):
                result = _target()
                if getattr(ctx.background_jobs, _pending) is None:
                    drained[_index].set()
                return result

            monkeypatch.setattr(ctx.background_jobs, method, turn)

        def run():
            assert all(event.wait(10) for event in drained), 'The actual deletion batches did not drain'
            assert ctx.work.wait(5)

        return app, run, drained

    first, run, drained = application()
    with TestClient(first, base_url='http://localhost') as http:
        run()
        for event in drained:
            event.clear()
        response = http.post('/playlists/delete', data={'ids': f'{early},{later}'})
        assert response.status_code == 200, response.text
        actions = {json.loads(row.params_json)['ytm']: row.id for row in store.actions.get_actions()}
        assert set(actions) == {'EARLY', 'LATER'}
        run()
        pending = store.actions.get_action(actions['EARLY'])
        pending_entry, = json.loads(pending.undo_json)['deletions']
        record_property('first_early_journal', json.loads(pending.undo_json))
        record_property('first_later_journal', json.loads(store.actions.get_action(actions['LATER']).undo_json))
        record_property('first_remote_deletions', list(provider.deleted))
        record_property('first_provider_phases', list(acquired))
        record_property('first_publication_phases', list(publications))
        assert store.actions.get_action(actions['LATER']).status == 'executed'
        assert store.playlists.get_playlist(later) is None
        assert pending.status == 'delete_pending'
        assert pending_entry['phase'] == (
            'prepared' if early_failure == 'unavailable-before-backup' else 'uncertain')
        assert store.playlists.get_playlist(early) is not None
        assert provider.deleted == (['LATER'] if early_failure == 'unavailable-before-backup'
                                    else ['EARLY', 'LATER'])
        if early_failure == 'accepted-delete-lost-reply':
            assert Path(pending_entry['backup']).is_file()

    # Reconstruct the Store as well as the application: retained in-memory
    # repositories must not conceal an unfinished or uncommitted deletion.
    saved_actions = [(row.id, row.status, row.undo_json) for row in store.actions.get_actions()]
    path = store._db_path
    store.conn.close()
    store = Store.open_current(path)
    request.addfinalizer(store.conn.close)
    assert [(row.id, row.status, row.undo_json) for row in store.actions.get_actions()] == saved_actions
    record_property('exact_actions_after_database_reopen', True)
    connected[0] = True
    restarted, run, _drained = application()
    with TestClient(restarted, base_url='http://localhost'):
        run()
        for remote, playlist in (('EARLY', early), ('LATER', later)):
            action = store.actions.get_action(actions[remote])
            entry, = json.loads(action.undo_json)['deletions']
            record_property('final_' + remote.lower() + '_journal', json.loads(action.undo_json))
            assert action.status == 'executed' and entry['phase'] == 'complete'
            assert Path(entry['backup']).is_file()
            assert store.playlists.get_playlist(playlist) is None
            assert provider.deleted.count(remote) == 1
        assert acquired and all(row[1:3] == (1, True) for row in acquired)
        assert publications and all(row[1:3] == (0, True) for row in publications)
        record_property('provider_phases', acquired)
        record_property('publication_phases', publications)
        record_property('entry_point', 'POST /playlists/delete -> actual BackgroundJobs.start / wake / _delete / _recheck')
        record_property('final_remote_deletions', provider.deleted)
