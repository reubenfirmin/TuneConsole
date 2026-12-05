"""Normal organizer navigation must retain its asynchronously published summary."""
from threading import Event, get_ident

from fastapi.testclient import TestClient

from yt_playlist.library import cleanup_analysis
from yt_playlist.web.app import create_app


def test_normal_cleanup_page_publishes_its_empty_playlist_summary_on_worker_finalizer(
        file_backed_store, monkeypatch, record_property):
    store = file_backed_store
    account = store.accounts.upsert_account('Review', None, True)
    playlist = store.playlists.upsert_playlist(account, 'EMPTY', 'Review empty playlist', 0, '', 1)
    app = create_app(store, lambda: {}, now_fn=lambda: 1000., background_work=False)
    ctx = app.state.ctx
    phases, publications, errors = [], [], []
    completed = Event()

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                ctx.work.coordinator.current, get_ident())

    analyze = cleanup_analysis.analyze_cleanup

    def observed_analysis(*args, **kwargs):
        phases.append(phase('normal-page-analysis'))
        return analyze(*args, **kwargs)

    monkeypatch.setattr(cleanup_analysis, 'analyze_cleanup', observed_analysis)
    schedule = ctx.work.schedule

    def observed_schedule(name, target, **options):
        if name != 'cleanup summary':
            return schedule(name, target, **options)

        def turn():
            phases.append(phase('scheduled-summary'))
            try:
                return target()
            except Exception as exc:
                errors.append((type(exc).__name__, str(exc)))
                raise
            finally:
                completed.set()

        return schedule(name, turn, **options)

    monkeypatch.setattr(ctx.work, 'schedule', observed_schedule)
    finalize = ctx.work.coordinator.finalize

    def observed_finalize(target, *args, **kwargs):
        def publish(*values, **options):
            publications.append(phase(getattr(target, '__qualname__', type(target).__name__)))
            return target(*values, **options)
        return finalize(publish, *args, **kwargs)

    monkeypatch.setattr(ctx.work.coordinator, 'finalize', observed_finalize)
    with TestClient(app, base_url='http://localhost') as http:
        response = http.get('/cleanup')
        assert response.status_code == 200 and 'Review empty playlist' in response.text
        assert completed.wait(10), 'Normal organizer navigation did not schedule its summary'
        assert ctx.work.wait(5)
        summary = store.rec_proposals.get_proposals('cleanup')
        record_property('entry_point', 'GET /cleanup -> Ctx.cleanup.page -> actual scheduled cleanup summary')
        record_property('saved_summary', summary)
        record_property('analysis_and_worker_phases', phases)
        record_property('publication_phases', publications)
        record_property('worker_errors', errors)
        record_property('source_playlist', store.playlists.get_playlist(playlist))
        assert not errors, errors
        assert summary == {'count': 1, 'thumbnails': []}
        assert phases[0][1:3] == (1, False) and phases[1][1:3] == (1, True)
        assert publications and all(row[1:3] == (0, True) for row in publications)
