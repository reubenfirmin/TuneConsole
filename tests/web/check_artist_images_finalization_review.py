"""Request real artist-artwork worker turns through both ordinary Home endpoints."""
from threading import Event, get_ident

from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from yt_playlist.core.bridge import Bridge
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import BACKGROUND, require_compute_phase
from yt_playlist.rec import home_prepared
from yt_playlist.web.app import create_app


def test_home_artwork_dispatch_preserves_partial_work_and_recovers_after_reopen(
        file_backed_store, monkeypatch, record_property, caplog):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    for name in ('Early unavailable', 'Confirmed miss', 'Later available'):
        store.discovery.upsert_discovered_artist(name, 1., ['Saved artist'], ['Favorites'], None, 1.)
    assert home_prepared.prepare_discovery(store, 2.) is not None
    store.onboarding_progress.record(2., used=('discover',), setup_complete=True)
    original_pool = store.rec_proposals.get_proposals(home_prepared.DISCOVERY_SURFACE)
    originals = {row['artist']: row for row in store.discovery.get_discovered_artists()}
    ids = [row['artist_id'] for row in originals.values()]
    clock, connected, recovered = [1000.], [False], [False]
    database, active_work = [store], [None]
    providers, turns, publications = [], [], []

    def phase(operation):
        return (operation, database[0].conn.execute('PRAGMA query_only').fetchone()[0],
                active_work[0].coordinator.current, get_ident())

    class ControlledBridge(Bridge):
        @property
        def connected(self):
            return connected[0]

    class Provider(FakeClient):
        def search(self, name, filter='songs', **kwargs):
            require_compute_phase()
            providers.append((*phase(name), database[0].conn.in_transaction))
            assert filter == 'artists'
            if not recovered[0]:
                if name == 'Early unavailable':
                    raise ConnectionError('Controlled temporary artwork failure')
                if name == 'Confirmed miss':
                    return []
            return [{'thumbnails': [{'url': 'https://artwork.invalid/' + name.replace(' ', '-') + '.jpg'}]}]

    provider = Provider()

    def application(target):
        app = create_app(target, lambda: {account: provider}, now_fn=lambda: clock[0],
                         bridge=ControlledBridge(), background_work=False)
        worker, work = app.state.ctx.rec_worker, app.state.ctx.work
        active_work[0] = work
        worker.enabled = True
        finished = Event()
        advance, finalize = worker._advance, work.coordinator.finalize

        def observed_advance():
            turns.append(phase('normal requested artwork dispatch'))
            result = advance()
            if result is None:
                finished.set()
            return result

        def observed_finalize(callback, *args, **kwargs):
            def publish(*values, **options):
                publications.append(phase(getattr(callback, '__qualname__', type(callback).__name__)))
                return callback(*values, **options)
            return finalize(publish, *args, **kwargs)

        monkeypatch.setattr(worker, '_advance', observed_advance)
        monkeypatch.setattr(worker, '_poll_tv', lambda: False)
        monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
        return app, finished

    def request(http, finished, path):
        finished.clear()
        reply = http.get(path)
        assert reply.status_code == 200, reply.text
        assert finished.wait(15), 'Normal Home request did not finish the scheduled artwork turn'
        active_work[0].coordinator.call(lambda: None, priority=BACKGROUND)
        return reply

    app, finished = application(store)
    with TestClient(app, base_url='http://localhost') as http:
        # Home now serves its shell before loading the selected panel. Follow
        # the fragment request a browser makes to obtain the discovery cards.
        assert http.get('/?panel=discover').status_code == 200
        disconnected_page = request(http, finished, '/?panel=discover&fragment=true')
        assert all(name in disconnected_page.text for name in originals)
        disconnected_due = store.discovery.artist_images_due(ids, clock[0])
        assert len(disconnected_due) == 3 and providers == []
        assert store.discovery.get_discovered_artists() == list(originals.values())
        connected[0] = True
        clock[0] += 1.
        request(http, finished, '/home/discovery')
        partial = {row['artist']: row for row in store.discovery.get_discovered_artists()}
        retry_dates = dict(store.conn.execute(
            'SELECT id,discovery_image_retry_at FROM artists WHERE id IN (?,?,?)', ids))
        partial_page = http.get('/home/discovery')
        assert partial_page.status_code == 200
        assert partial['Early unavailable']['thumbnail'] is None
        assert partial['Confirmed miss']['thumbnail'] is None
        assert partial['Later available']['thumbnail'] in partial_page.text
        assert all(retry_dates[artist_id] > clock[0] for artist_id in ids)
        record_property('partial_rows', partial)
        record_property('persisted_retry_dates', retry_dates)

    store.conn.close()
    reopened = Store(store._db_path)
    try:
        reopened.init_schema()
        database[0] = reopened
        assert {row['artist']: row for row in reopened.discovery.get_discovered_artists()} == partial
        assert reopened.rec_proposals.get_proposals(home_prepared.DISCOVERY_SURFACE) == original_pool
        recovered[0] = True
        clock[0] = max(retry_dates.values()) + 1.
        next_app, next_finished = application(reopened)
        with TestClient(next_app, base_url='http://localhost') as http:
            request(http, next_finished, '/home/discovery')
            final_page = http.get('/home/discovery')
            assert final_page.status_code == 200
            final = {row['artist']: row for row in reopened.discovery.get_discovered_artists()}
            for name, row in final.items():
                expected = 'https://artwork.invalid/' + name.replace(' ', '-') + '.jpg'
                assert row['thumbnail'] == expected and expected in final_page.text
                assert {key: value for key, value in row.items() if key != 'thumbnail'} == {
                    key: value for key, value in originals[name].items() if key != 'thumbnail'}
            assert reopened.rec_proposals.get_proposals(home_prepared.DISCOVERY_SURFACE) == original_pool
            assert reopened.discovery.artist_images_due(ids, clock[0]) == []
        failures = [row.getMessage() for row in caplog.records if row.exc_info and row.levelno >= 30]
        record_property('entry_points', 'GET /?panel=discover followed by its fragment, and GET /home/discovery -> real HomeBoard artist-images request -> actual scheduled PendingDispatch -> real provider access and SQL publication')
        record_property('disconnected_due', disconnected_due)
        record_property('final_rows', final)
        record_property('scheduled_turns', turns)
        record_property('provider_phases', providers)
        record_property('explicit_publication_phases', publications)
        record_property('worker_failures', failures)
        assert turns and all(row[1:3] == (1, True) for row in turns)
        assert providers and all(row[1:3] == (1, True) and row[4] is False for row in providers)
        assert publications and all(row[1:3] == (0, True) for row in publications)
        assert [row[0] for row in providers] == [
            'Early unavailable', 'Confirmed miss', 'Later available',
            'Early unavailable', 'Confirmed miss']
        assert not failures, failures
    finally:
        reopened.conn.close()
