"""Local-host TestClient factory shared by focused route tests."""
from yt_playlist.web.app import create_app


def _client(store, provider):
    from fastapi.testclient import TestClient
    # base_url is a local host so POSTs pass the cross-origin guard.
    return TestClient(create_app(store, provider, now_fn=lambda: 1.0), base_url="http://127.0.0.1")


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
