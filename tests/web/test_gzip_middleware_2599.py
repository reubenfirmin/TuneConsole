"""Verify #2599 _SafeGZipMiddleware preserves reused responses and static Content-Length."""
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from yt_playlist.web.app import _SafeGZipMiddleware


def test_reused_json_response_and_static_assets_keep_valid_framing(tmp_path):
    app = FastAPI()
    app.add_middleware(_SafeGZipMiddleware, minimum_size=1000, compresslevel=5)

    static_dir = tmp_path / 'static'
    static_dir.mkdir()
    css_bytes = (b'body{color:#111;padding:12px;}\n' * 120)
    (static_dir / 'app-styles.css').write_bytes(css_bytes)
    app.mount('/static', StaticFiles(directory=static_dir), name='static')

    payload = {'ok': True, 'entries': [{'videoId': f'vid-{i}', 'title': f'Song title {i}'} for i in range(60)]}
    cached_response = JSONResponse(payload)
    html_body = '<div class="row">Artist Entry</div>' * 120

    @app.get('/reused-json')
    def reused_json():
        return cached_response

    @app.get('/large-html')
    def large_html():
        return HTMLResponse(html_body)

    with TestClient(app, base_url='http://127.0.0.1') as client:
        for _ in range(3):
            res = client.get('/reused-json', headers={'Accept-Encoding': 'gzip'})
            assert res.status_code == 200
            assert res.headers.get('content-encoding') == 'gzip'
            assert res.json() == payload

        # Stored Response instance must never accumulate Content-Encoding on its own headers.
        assert all(name.lower() != b'content-encoding' for name, _ in cached_response.raw_headers)

        css_get = client.get('/static/app-styles.css', headers={'Accept-Encoding': 'gzip'})
        css_head = client.head('/static/app-styles.css', headers={'Accept-Encoding': 'gzip'})
        assert css_get.status_code == 200
        assert css_get.headers.get('content-encoding') == 'gzip'
        assert int(css_get.headers['content-length']) < len(css_bytes)
        assert css_get.content == css_bytes
        assert css_head.status_code == 200
        assert 'content-encoding' not in css_head.headers
        assert int(css_head.headers['content-length']) == len(css_bytes)

        html_res = client.get('/large-html', headers={'Accept-Encoding': 'gzip'})
        assert html_res.status_code == 200
        assert html_res.headers.get('content-encoding') == 'gzip'
        assert html_res.text == html_body
