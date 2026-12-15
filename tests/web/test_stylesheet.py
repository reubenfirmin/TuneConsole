"""The application serves all CSS through one complete, cacheable asset."""
from pathlib import Path

from fastapi.testclient import TestClient

from yt_playlist.web.app import create_app


STATIC = Path(__file__).resolve().parents[2] / 'src/yt_playlist/web/static'


def test_application_has_one_source_stylesheet_without_imports():
    assert list(STATIC.rglob('*.css')) == [STATIC / 'app-styles.css']
    content = (STATIC / 'app-styles.css').read_bytes()
    assert b'@import' not in content


def test_stylesheet_supports_conditional_and_head_requests(store):
    app = create_app(store, lambda: {}, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        result = client.get('/static/app-styles.css', headers={'Accept-Encoding': 'identity'})
        assert result.status_code == 200
        assert result.headers['cache-control'] == 'no-cache'
        assert result.headers['content-type'].startswith('text/css')
        assert 'content-encoding' not in result.headers
        assert len(result.content) == int(result.headers['content-length'])
        assert result.content == (STATIC / 'app-styles.css').read_bytes()
        gzipped = client.get('/static/app-styles.css', headers={'Accept-Encoding': 'gzip'})
        assert gzipped.status_code == 200
        assert gzipped.headers.get('content-encoding') == 'gzip'
        assert int(gzipped.headers['content-length']) < len(result.content)
        assert gzipped.content == result.content
        versioned = client.get('/static/app-styles.css', params={'v': 'abcdef123456'})
        assert versioned.status_code == 200
        assert 'immutable' in versioned.headers['cache-control']
        cached = client.get('/static/app-styles.css', headers={'If-None-Match': result.headers['etag'], 'Accept-Encoding': 'identity'})
        assert cached.status_code == 304 and not cached.content
        cached_gzip = client.get('/static/app-styles.css', headers={'If-None-Match': gzipped.headers['etag'], 'Accept-Encoding': 'gzip'})
        assert cached_gzip.status_code == 304 and not cached_gzip.content
        head = client.head('/static/app-styles.css')
        assert head.status_code == 200 and not head.content
        assert head.headers['content-length'] == result.headers['content-length']
        assert client.get('/static/home-shell.css').status_code == 404
        assert client.get('/static/tokens.css').status_code == 404
        assert client.get('/static/app.css').status_code == 404


