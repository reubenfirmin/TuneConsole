"""Local-host TestClient factory shared by focused route tests."""
from yt_playlist.web.app import create_app

_created_clients = []


def drain_created_clients(*, timeout=5.0):
    """Stop coordinator workers for TestClients created without an active lifespan."""
    remaining = []
    works = []
    for client, work in _created_clients:
        if getattr(client, '_lifespan_active', False):
            remaining.append((client, work))
        else:
            works.append(work)
    _created_clients[:] = remaining
    for work in works:
        work.close_admission('shutdown')
        work.coordinator.shutdown()
    for work in works:
        work.wait(timeout)
        work.coordinator.join(timeout)


def make_client(store, provider, *, now=1.0, backend_options=None, **app_kwargs):
    from fastapi.testclient import TestClient

    class _TrackedTestClient(TestClient):
        def __init__(self, app, **kwargs):
            self._lifespan_active = False
            super().__init__(app, **kwargs)

        def __enter__(self):
            result = super().__enter__()
            self._lifespan_active = True
            return result

        def __exit__(self, *args):
            try:
                return super().__exit__(*args)
            finally:
                self._lifespan_active = False

    # base_url is a local host so POSTs pass the cross-origin guard.
    now_fn = app_kwargs.pop('now_fn', now if callable(now) else (lambda: now))
    client_kwargs = {'base_url': 'http://127.0.0.1'}
    if backend_options is not None:
        client_kwargs['backend_options'] = backend_options
    app = create_app(store, provider, now_fn=now_fn, **app_kwargs)
    client = _TrackedTestClient(app, **client_kwargs)
    _created_clients.append((client, app.state.ctx.work))
    return client


def account_client(store, fake=None, *, now=1.0, account='main', backend_options=None, **app_kwargs):
    from tests.conftest import FakeClient

    iid = store.accounts.upsert_account(account, None, True)
    fc = FakeClient() if fake is None else fake
    client = make_client(store, lambda: {iid: fc}, now=now, backend_options=backend_options, **app_kwargs)
    return client, iid, fc


def _client(store, provider):
    return make_client(store, provider)


def complete_merge_update(client, url, **kwargs):
    """Follow a draft-edit receipt through its saved editor response."""
    import time

    receipt = client.post(url, **kwargs)
    assert receipt.status_code == 202, receipt.text
    deadline = time.monotonic() + 5
    while True:
        response = client.get(receipt.json()['status_url'])
        if response.status_code != 202:
            assert response.status_code == 200, response.text
            assert 'text/html' in response.headers['content-type'], response.text
            return response
        assert time.monotonic() < deadline, 'Merge draft job did not complete'
        time.sleep(.01)
