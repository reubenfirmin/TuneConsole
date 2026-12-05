"""Check cold TV artwork admission and normal requested-job publication."""
from contextlib import contextmanager
from threading import Event, get_ident
import traceback

from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient
from yt_playlist.core.worker_coordinator import require_compute_phase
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
        work.coordinator.call(lambda: None, priority=2)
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
