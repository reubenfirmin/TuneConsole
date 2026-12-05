"""Independent scheduled mirror recovery under the reader/finalizer contract."""
from threading import Event, get_ident

import pytest
from fastapi.testclient import TestClient

from tests.test_playlist_mirroring import MirrorClient, _video
from yt_playlist.controllers import playlists as playlist_commands
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('lost_acknowledgement', ['create', 'append'])
def test_scheduled_mirror_recovers_accepted_write_without_repeating_it_after_worker_restart(
        file_backed_store, monkeypatch, record_property, lost_acknowledgement):
    store = file_backed_store
    account = store.accounts.upsert_account('Review', None, True)
    one, two = _video(store, 'one'), _video(store, 'two')
    playlist = store.playlists.create_device_playlist('Review Songs', [one, two, one], account_id=account)
    original = store.playlists.device_playlist(playlist)
    provider = MirrorClient()
    read_available = [True]
    monkeypatch.setattr(playlist_commands, 'with_retry', lambda fn, **_kwargs: fn())
    acquired, publications = [], []
    current = [None]

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                current[0].coordinator.current, get_ident())

    for method in ('get_library_playlists', 'get_playlist', 'create_playlist',
                   'add_playlist_items', 'remove_playlist_items', 'edit_playlist', 'delete_playlist'):
        actual = getattr(provider, method)

        def remote(*args, _actual=actual, _method=method, **kwargs):
            acquired.append(phase(_method))
            if _method == 'get_playlist' and not read_available[0]:
                raise OSError('Controlled unavailable readback')
            try:
                return _actual(*args, **kwargs)
            except OSError:
                if _method == 'add_playlist_items' and lost_acknowledgement == 'append':
                    read_available[0] = False
                raise

        monkeypatch.setattr(provider, method, remote)

    def app():
        application = create_app(store, lambda: {account: provider},
                                 now_fn=lambda: 1000., background_work=False)
        ctx = application.state.ctx
        current[0] = ctx.work
        finalize = ctx.work.coordinator.finalize

        def observed_finalize(target, *args, **kwargs):
            def publish(*values, **options):
                publications.append(phase(getattr(target, '__qualname__', type(target).__name__)))
                return target(*values, **options)
            return finalize(publish, *args, **kwargs)

        monkeypatch.setattr(ctx.work.coordinator, 'finalize', observed_finalize)
        drained, processed = Event(), Event()
        errors = []

        def turn():
            try:
                result = ctx.background_jobs._mirror()
                if ctx.background_jobs._mirror_cursor == 0:
                    drained.set()
                return result
            except Exception as exc:
                errors.append((type(exc).__name__, str(exc)))
                raise
            finally:
                if ctx.background_jobs._mirror_cursor == playlist:
                    processed.set()

        def run(*, uncertain_create=False):
            drained.clear()
            processed.clear()
            ctx.background_jobs.register('playlist mirror', turn, 30)
            assert processed.wait(10), 'The actual mirror batch did not visit the saved playlist'
            if not uncertain_create:
                assert drained.wait(10), 'The actual mirror batch did not drain'
            assert ctx.work.wait(5)
            assert errors == ([('OSError', 'create acknowledgement lost')] if uncertain_create else [])

        return application, run

    first, run = app()
    with TestClient(first, base_url='http://localhost'):
        if lost_acknowledgement == 'append':
            run()
            state = store.playlists.repository.mirror_state(playlist)
            assert state['provider_playlist_id'] and provider.creations == 1
            before = store.playlists.device_playlist(playlist)
            store.playlists.edit_device_playlist(playlist, before['content_hash'], 'append', added=[two])
            provider.fail_after_add = True
        else:
            provider.fail_after_create = True
        run(uncertain_create=lost_acknowledgement == 'create')
        saved = store.playlists.device_playlist(playlist)
        state = store.playlists.repository.mirror_state(playlist)
        record_property('interrupted_mirror_state', state)
        record_property('interrupted_remote_sequences', {key: [row['videoId'] for row in value['tracks']]
                                                         for key, value in provider.playlists.items()})
        record_property('interrupted_remote_writes', (provider.creations, provider.writes))
        assert saved['entries'][:3] == original['entries']
        assert provider.creations == 1
        assert state['mirror_attempt'], 'An uncertain accepted write lost its recovery receipt'
        accepted_writes = provider.creations, provider.writes

    read_available[0] = True
    restarted, run = app()
    with TestClient(restarted, base_url='http://localhost'):
        run()
        final = store.playlists.device_playlist(playlist)
        state = store.playlists.repository.mirror_state(playlist)
        record_property('recovered_mirror_state', state)
        record_property('provider_phases', acquired)
        record_property('publication_phases', publications)
        assert final == saved
        assert state['mirror_attempt'] is None and state['provider_playlist_id']
        assert provider.creations == accepted_writes[0]
        if lost_acknowledgement == 'append':
            assert provider.writes == accepted_writes[1]
        expected = ['one', 'two', 'one'] + (['two'] if lost_acknowledgement == 'append' else [])
        assert [row['videoId'] for row in provider.playlists[state['provider_playlist_id']]['tracks']] == expected
        assert store.playlists.playback_plan(playlist)['kind'] == 'provider'
        assert acquired and all(row[1:3] == (1, True) for row in acquired)
        assert publications and all(row[1:3] == (0, True) for row in publications)
        record_property('entry_point', 'BackgroundJobs.register playlist mirror -> _mirror -> actual reconcile_mirror')
        record_property('accepted_remote_writes', accepted_writes)
        record_property('recovered_remote_sequence', expected)
        record_property('saved_occurrence_ids', [row['id'] for row in final['entries']])
