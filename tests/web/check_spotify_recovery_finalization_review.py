"""HTTP import recovery after accepted writes or failed report finalization."""
import re
from threading import get_ident

import pytest
from fastapi.testclient import TestClient

from tests.test_spotify_library_import import SongClient, _playlists_zip
from yt_playlist.controllers import spotify_library
from yt_playlist.core.worker_coordinator import BACKGROUND
from yt_playlist.library.spotify_transfer_composition import commands
from yt_playlist.repos import spotify_job_state
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('interruption', ['lost-create-reply', 'report-publication'])
def test_http_retry_after_app_restart_preserves_completed_transfer_occurrences(
        file_backed_store, monkeypatch, record_property, interruption):
    store = file_backed_store
    account = store.accounts.upsert_account('Review', None, True)
    stage, current = ['first'], [None]
    acquisitions, publications, rejected, recovered = [], [], [], []
    raw = _playlists_zip(('Early songs', ['One', 'Two', 'One']), ('Later songs', ['Three']))

    def phase(operation):
        return (stage[0], operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                current[0].coordinator.current, get_ident())

    class Provider(SongClient):
        def create_playlist(self, title, description, **kwargs):
            remote = super().create_playlist(title, description, **kwargs)
            if interruption == 'lost-create-reply' and stage[0] == 'first' and title == 'Early songs':
                raise OSError('controlled lost create acknowledgement')
            return remote

    provider = Provider()
    for method in ('search', 'get_song', 'get_library_playlists', 'get_playlist',
                   'create_playlist', 'add_playlist_items', 'remove_playlist_items',
                   'edit_playlist', 'delete_playlist'):
        actual = getattr(provider, method)

        def observed(*args, _actual=actual, _method=method, **kwargs):
            acquisitions.append(phase(_method))
            return _actual(*args, **kwargs)

        monkeypatch.setattr(provider, method, observed)
    monkeypatch.setattr(spotify_library, 'with_retry', lambda fn, **_kwargs: fn())
    monkeypatch.setattr('yt_playlist.providers.spotify.track_metadata', lambda _uri: None)
    register = spotify_job_state.register

    def register_report(conn, prepared, reference):
        status = prepared['value']['status']
        if stage[0] == 'first' and interruption == 'report-publication' and status in ('done', 'error'):
            rejected.append(phase('report-register:' + status))
            raise OSError('controlled report publication failure')
        result = register(conn, prepared, reference)
        if stage[0] == 'restart' and status == 'error':
            recovered.append(phase('startup-recovered-report'))
        return result

    monkeypatch.setattr(spotify_job_state, 'register', register_report)

    def application():
        app = create_app(store, lambda: {account: provider}, now_fn=lambda: 1000., background_work=False)
        ctx = app.state.ctx
        current[0] = ctx.work
        finalize = ctx.work.coordinator.finalize

        def observed_finalize(target, *args, **kwargs):
            def publish(*values, **options):
                publications.append(phase(getattr(target, '__qualname__', type(target).__name__)))
                return target(*values, **options)
            return finalize(publish, *args, **kwargs)

        monkeypatch.setattr(ctx.work.coordinator, 'finalize', observed_finalize)
        return app

    def start(http, app):
        response = http.post('/import/spotify-library', files={
            'file': ('library.zip', raw, 'application/zip')})
        assert response.status_code == 200, response.text
        token = re.search(r'name="selection_token" value="([^"]+)"', response.text)[1]
        response = http.post('/import/spotify-library/start', data={
            'selection_token': token, 'identity_id': str(account), 'playlist_index': ['0', '1']})
        assert response.status_code == 200, response.text
        assert app.state.ctx.work.wait(10)
        return store.settings.spotify_import_job()

    first = application()
    with TestClient(first, base_url='http://localhost') as http:
        first_job = start(http, first)
        record_property('first_job', first_job)
        if interruption == 'report-publication':
            assert first_job['status'] == 'running'
            assert [row[1] for row in rejected] == ['report-register:done', 'report-register:error']
        else:
            assert first_job['status'] == 'done'
            assert first_job['report']['playlists_failed'] == 1
            assert first_job['report']['playlists_imported'] == 1
        saved = {row.title: store.playlists.device_playlist(row.id) for row in store.playlists.get_playlists()}
        assert set(saved) == {'Early songs', 'Later songs'}
        assert [row['primary_video_id'] for row in saved['Early songs']['entries']] == ['yt-One', 'yt-Two', 'yt-One']
        assert [row['primary_video_id'] for row in saved['Later songs']['entries']] == ['yt-Three']
        assert len({row['id'] for playlist in saved.values() for row in playlist['entries']}) == 4
        initial_receipts = store.settings.spotify_transfer_receipts(account)
        record_property('initial_transfer_receipts', initial_receipts)
        assert len(initial_receipts) == 2
        assert len(provider.created) == 2
        before_restart = {'created': list(provider.created), 'added': list(provider.added)}
    stage[0] = 'restart'
    second = application()
    with TestClient(second, base_url='http://localhost') as http:
        # Activity.wait covers admitted executions, not an as-yet pending
        # scheduled startup callback. Drain the existing background queue first.
        second.state.ctx.work.coordinator.call(lambda: None, priority=BACKGROUND)
        assert second.state.ctx.work.wait(10)
        before_poll = store.settings.spotify_import_job()
        record_property('startup_saved_job', before_poll)
        record_property('startup_recovery_before_poll', recovered)
        if interruption == 'report-publication':
            assert before_poll['status'] == 'error' and recovered
            assert before_poll['account_id'] == account
            assert before_poll['started_at'] == first_job['started_at']
            assert before_poll['source'] == first_job['source']
        else:
            assert before_poll == first_job
        assert http.get('/import/spotify-library/status').status_code == 200
        assert store.settings.spotify_import_job() == before_poll
        assert {'created': list(provider.created), 'added': list(provider.added)} == before_restart
        stage[0] = 'retry'
        retried = start(http, second)
        record_property('retried_job', retried)
        assert retried['status'] == 'done'
        assert retried['report']['playlists_failed'] == 0
        assert retried['report']['playlists_skipped'] == (1 if interruption == 'lost-create-reply' else 2)
        assert len(provider.created) == 2
        assert {row.title: store.playlists.device_playlist(row.id) for row in store.playlists.get_playlists()} == saved
        assert [row['videoId'] for row in provider._tracks[provider.created[0][0]]] == ['yt-One', 'yt-Two', 'yt-One']
        assert [row['videoId'] for row in provider._tracks[provider.created[1][0]]] == ['yt-Three']
        final_receipts = store.settings.spotify_transfer_receipts(account)
        assert all(row['complete'] and row['order_verified'] for row in final_receipts.values())
        assert not provider.removed and not provider.deleted
        record_property('final_transfer_receipts', final_receipts)
        record_property('provider_creations', provider.created)
        record_property('provider_appends', provider.added)
        record_property('saved_occurrences', {name: [row['id'] for row in playlist['entries']]
                                            for name, playlist in saved.items()})
        record_property('provider_phases', acquisitions)
        record_property('publication_phases', publications)
        record_property('failed_report_phases', rejected)
        record_property('startup_recovery_phases', recovered)
        assert acquisitions and all(row[2:4] == (1, True) for row in acquisitions)
        assert publications and all(row[2:4] == (0, True) for row in publications + rejected + recovered)
        record_property('entry_point', 'HTTP ZIP/select/start -> app restart/BackgroundJobs recovery -> HTTP same-ZIP retry')
