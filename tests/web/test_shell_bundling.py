"""Verify unified app-shell.js / home-shell.js bundling and extracted page scripts."""
from pathlib import Path

from fastapi.testclient import TestClient

from yt_playlist.web.app import create_app
from yt_playlist.web.fao_static import APP_SHELL_SCRIPTS, HOME_SHELL_SCRIPTS

TEMPLATES = Path(__file__).resolve().parents[2] / 'src/yt_playlist/web/templates'


def test_app_shell_bundle_serves_and_non_home_pages_use_it(store):
    app = create_app(store, lambda: {}, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        unversioned = client.get('/static/app-shell.js')
        assert unversioned.status_code == 200
        assert unversioned.headers['cache-control'] == 'no-cache'
        versioned = client.get('/static/app-shell.js', params={'v': 'abcdef123456'})
        assert versioned.status_code == 200
        assert 'immutable' in versioned.headers['cache-control']
        assert set(APP_SHELL_SCRIPTS).issubset(set(HOME_SHELL_SCRIPTS))

        for path, expected_script in (
            ('/setup', '/static/setup.js?v='),
            ('/taste', '/static/taste-page.js?v='),
            ('/road_trip', '/static/playlist-generation.js?v='),
        ):
            response = client.get(path)
            assert response.status_code == 200
            assert '/static/app-shell.js?v=' in response.text
            assert expected_script in response.text
            if path != '/road_trip':
                assert '/static/playlist-generation.js' not in response.text


def test_large_inline_template_scripts_are_extracted():
    for name in ('taste.html', 'setup.html', 'story_reel.html'):
        content = (TEMPLATES / name).read_text()
        assert '<script>' not in content, f'{name} should not contain large inline <script> blocks'
    reel = (TEMPLATES / 'story_reel.html').read_text()
    assert '<script defer src="/static/theme.js?v={{ asset_v }}">' in reel
    assert '<script defer src="/static/story-reel.js?v={{ asset_v }}">' in reel
    assert '<script defer src="/static/vendor/alpine.min.js?v={{ asset_v }}">' in reel


def test_static_compression_caching_tight_guards_and_spa_nav_fragment(store):
    app = create_app(store, lambda: {}, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        for url in (
            '/static/app-shell.js?v=testver',
            '/static/app-styles.css?v=testver',
            '/static/vendor/alpine.min.js?v=testver',
        ):
            r = client.get(url, headers={'Accept-Encoding': 'gzip'})
            assert r.status_code == 200
            assert r.headers.get('content-encoding') == 'gzip'
            assert 'accept-encoding' in (r.headers.get('vary') or '').lower()
            assert 'immutable' in r.headers.get('cache-control', '')

        # Vendor scripts use ?v=, and index/taste pages skip detail/graph/command bloat.
        playlists = client.get('/playlists')
        assert playlists.status_code == 200
        assert '/static/vendor/alpine.min.js?v=' in playlists.text
        for unused in ('sortable.min.js', 'track-detail.js', 'enrichment-panel.js', 'custom-commands.js'):
            assert unused not in playlists.text

        taste = client.get('/taste')
        assert taste.status_code == 200
        assert 'chart-canvas.js' in taste.text
        assert 'd3-force.min.js' not in taste.text

        commands = client.get('/commands')
        assert commands.status_code == 200
        assert '/static/custom-commands.js?v=' in commands.text

        # X-App-Nav fragment omits repeated global chrome while keeping #app-page and nav links.
        full = client.get('/playlists')
        spa = client.get('/playlists', headers={'X-App-Nav': '1'})
        assert spa.status_code == 200
        assert 'x-app-nav' in (spa.headers.get('vary') or '').lower()
        assert '<main id="app-page"' in spa.text
        assert 'id="song-action-menu"' in full.text and 'id="song-action-menu"' not in spa.text
        assert 'id="music-search"' not in spa.text
        assert 'audio-vibe-collection.js' not in spa.text
