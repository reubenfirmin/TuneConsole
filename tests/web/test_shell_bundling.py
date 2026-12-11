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
