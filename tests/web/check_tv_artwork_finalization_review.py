"""Check cold TV artwork admission and normal requested-job publication."""
from contextlib import contextmanager
from threading import Event, get_ident
import traceback

from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import BACKGROUND, require_compute_phase
from yt_playlist.rec import tv_artwork
from yt_playlist.web.app import create_app


@pytest.mark.parametrize(('entry', 'found'), [
    ('artwork-get', True), ('reset', True), ('reset', False),
], ids=['cold-artwork-get', 'pending-provider-hit', 'pending-confirmed-miss'])
def test_normal_tv_artwork_request_saves_provider_result(
        file_backed_store, monkeypatch, record_property, caplog, entry, found):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    store.artists.ensure_artist('Review artist')
    if entry == 'reset':
        assert tv_artwork.request(store, 'Review artist', 999.)
    turns, providers, publications, transactions = [], [], [], []
    active_work = [None]

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                active_work[0].coordinator.current, get_ident())

    class Provider(FakeClient):
        def search(self, name, filter='songs', **kwargs):
            require_compute_phase()
            providers.append((*phase('catalog artwork'), store.conn.in_transaction))
            assert name == 'Review artist' and filter == 'artists'
            return ([{'artist': name, 'resultType': 'artist',
                      'thumbnails': [{'url': 'https://artwork.invalid/catalog.jpg'}]}]
                    if found else [])

    def encyclopedia(name):
        require_compute_phase()
        providers.append((*phase('encyclopedia artwork'), store.conn.in_transaction))
        assert name == 'Review artist'
        return {'url': 'https://artwork.invalid/encyclopedia.jpg'} if found else None

    monkeypatch.setattr(tv_artwork.wikipedia, 'fetch_artwork', encyclopedia)
    app = create_app(store, lambda: {account: Provider()}, now_fn=lambda: 1000., background_work=False)
    worker, work = app.state.ctx.rec_worker, app.state.ctx.work
    active_work[0] = work
    worker.enabled = True
    finished = Event()
    advance, finalize = worker._advance, work.coordinator.finalize

    def observed_advance():
        turns.append(phase('normal requested TV dispatch'))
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
    monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
    transaction = store.tv.repository.transaction

    @contextmanager
    def observed_transaction():
        observed = {'phase': phase('TV state transaction')}
        transactions.append(observed)
        try:
            with transaction():
                yield
        except Exception:
            observed['exception'] = traceback.format_exc()
            raise

    monkeypatch.setattr(store.tv.repository, 'transaction', observed_transaction)
    with TestClient(app, base_url='http://localhost', raise_server_exceptions=False) as http:
        first = (http.get('/home/tv/artwork', params={'artist': 'Review artist'})
                 if entry == 'artwork-get' else http.post('/home/tv/reset'))
        record_property('entry_point', entry)
        record_property('provider_found', found)
        record_property('initial_http_status', first.status_code)
        record_property('initial_http_body', first.text)
        record_property('initial_transactions', transactions.copy())
        record_property('initial_requests', store.rec_proposals.get_proposals(tv_artwork.REQUESTS))
        assert first.status_code == 200, first.text
        assert first.json() == ({'images': [], 'pending': True}
                                if entry == 'artwork-get' else {'ok': True})
        assert finished.wait(15), 'Normal requested TV-artwork job did not finish'
        work.coordinator.call(lambda: None, priority=BACKGROUND)
        photos, cached = tv_artwork.images(store, 'Review artist')
        requests = store.rec_proposals.get_proposals(tv_artwork.REQUESTS)
        followup = http.get('/home/tv/artwork', params={'artist': 'Review artist'})
        errors = [(row.getMessage(), ''.join(traceback.format_exception(*row.exc_info)))
                  for row in caplog.records if row.exc_info and row.levelno >= 30]
        record_property('saved_artwork', cached)
        record_property('saved_requests', requests)
        record_property('served_photos', photos)
        record_property('followup_http', (followup.status_code, followup.text))
        record_property('normal_turns', turns)
        record_property('provider_phases', providers)
        record_property('explicit_publications', publications)
        record_property('worker_exceptions', errors)
        record_property('transactions', transactions)
        assert providers and all(row[1:3] == (1, True) and row[4] is False for row in providers)
        assert turns and all(row[1:3] == (1, True) for row in turns)
        assert publications and all(row[1:3] == (0, True) for row in publications)
        assert cached, {'worker_exceptions': errors, 'requests': requests}
        expected = (['https://artwork.invalid/catalog.jpg',
                     'https://artwork.invalid/encyclopedia.jpg'] if found else [])
        assert photos == expected and cached['images'] == expected
        assert cached['retry_at'] > 1000. and requests == {}
        assert followup.status_code == 200
        assert followup.json() == {'images': expected, 'pending': False}
        assert not errors, errors
    reopened = Store.open_current(store._db_path)
    try:
        assert tv_artwork.images(reopened, 'Review artist') == (expected, cached)
        assert reopened.rec_proposals.get_proposals(tv_artwork.REQUESTS) == {}
    finally:
        reopened.conn.close()


@pytest.mark.parametrize('connected', [True, False], ids=['provider-error', 'disconnected'])
def test_requested_artwork_retains_partial_work_and_recovers_after_reopen(
        file_backed_store, monkeypatch, record_property, connected):
    store, clock = file_backed_store, [1000.]
    account = store.accounts.upsert_account('Main', None, True)
    store.discovery.upsert_discovered_artist('Retry artist', 1, [], [],
                                            'https://artwork.invalid/existing.jpg', 1)
    recovered, phases = [False], []

    def provider_phase(current, kind):
        require_compute_phase()
        phases.append((kind, current.conn.execute('PRAGMA query_only').fetchone()[0],
                       current.conn.in_transaction))

    def application(current, available):
        class Provider(FakeClient):
            def search(self, name, filter='songs', **kwargs):
                provider_phase(current, 'catalog')
                assert name == 'Retry artist' and filter == 'artists'
                if not recovered[0]:
                    raise ConnectionError('temporary catalog failure')
                return [{'artist': name, 'resultType': 'artist',
                         'thumbnails': [{'url': 'https://artwork.invalid/catalog.jpg'}]}]

        def encyclopedia(name):
            provider_phase(current, 'encyclopedia')
            assert name == 'Retry artist'
            return {'url': 'https://artwork.invalid/encyclopedia.jpg'}

        monkeypatch.setattr(tv_artwork.wikipedia, 'fetch_artwork', encyclopedia)
        app = create_app(current, lambda: {account: Provider()} if available else {},
                         now_fn=lambda: clock[0], background_work=False)
        worker, finished = app.state.ctx.rec_worker, Event()
        worker.enabled = True
        advance = worker._advance

        def observed_advance():
            result = advance()
            if result is None:
                finished.set()
            return result

        monkeypatch.setattr(worker, '_advance', observed_advance)
        return TestClient(app, base_url='http://localhost'), finished

    client, finished = application(store, connected)
    with client as http:
        response = http.get('/home/tv/artwork', params={'artist': 'Retry artist'})
        assert response.status_code == 200
        assert response.json() == {'images': ['https://artwork.invalid/existing.jpg'], 'pending': True}
        assert finished.wait(15)
        assert client.app.state.ctx.work.wait(5)
        retained = tv_artwork.images(store, 'Retry artist')
        requests = store.rec_proposals.get_proposals(tv_artwork.REQUESTS)
        assert requests == {'retryartist': 'Retry artist'}
        expected = ['https://artwork.invalid/existing.jpg']
        if connected:
            expected.append('https://artwork.invalid/encyclopedia.jpg')
            assert retained[1]['retry_at'] == 1060.
        else:
            assert retained[1] == {} and phases == []
        assert retained[0] == expected
        record_property('retained_artwork', retained)
        record_property('retained_requests', requests)

    reopened = Store.open_current(store._db_path)
    try:
        assert tv_artwork.images(reopened, 'Retry artist') == retained
        assert reopened.rec_proposals.get_proposals(tv_artwork.REQUESTS) == requests
        clock[0], recovered[0] = 1060., True
        client, finished = application(reopened, True)
        with client as http:
            assert http.post('/home/tv/reset').status_code == 200
            assert finished.wait(15)
            assert client.app.state.ctx.work.wait(5)
            expected = list(dict.fromkeys([*expected, 'https://artwork.invalid/catalog.jpg',
                                          'https://artwork.invalid/encyclopedia.jpg']))
            response = http.get('/home/tv/artwork', params={'artist': 'Retry artist'})
            assert response.status_code == 200
            assert response.json() == {'images': expected, 'pending': False}
            assert reopened.rec_proposals.get_proposals(tv_artwork.REQUESTS) == {}
            assert tv_artwork.images(reopened, 'Retry artist')[1]['retry_at'] == 87460.
            assert phases and all(role == 1 and not transaction for _, role, transaction in phases)
            record_property('recovered_artwork', response.json())
            record_property('provider_phases', phases)
    finally:
        reopened.conn.close()
