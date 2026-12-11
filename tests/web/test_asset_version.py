"""Static content versions stay consistent within a render and fresh after edits."""
from pathlib import Path
import os
import re

from fastapi.testclient import TestClient
from jinja2 import FileSystemLoader

from yt_playlist.web import app as webapp
from yt_playlist.web.fao_static import STATIC_BUNDLES


def test_home_scans_assets_once_and_detects_same_size_zero_mtime_edits(store, tmp_path, monkeypatch):
    web = Path(webapp.__file__).parent
    (tmp_path / 'templates').symlink_to(web / 'templates', target_is_directory=True)
    static = tmp_path / 'static'
    static.mkdir()
    replacements = {'app.js': 'window.version = 1;', 'app-styles.css': 'body { color: red; }',
                    'favicon.svg': '<svg xmlns="http://www.w3.org/2000/svg"/>'}
    for names, extension, _, _ in STATIC_BUNDLES.values():
        for name in names:
            filename = name + extension
            path = static / filename
            if filename not in replacements and not path.exists():
                path.parent.mkdir(exist_ok=True)
                path.symlink_to(web / 'static' / filename)
    for name, content in replacements.items():
        path = static / name
        path.write_text(content)
        os.utime(path, ns=(0, 0))
    monkeypatch.setattr(webapp, '__file__', str(tmp_path / 'app.py'))
    app = webapp.create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)
    scans = []
    scandir = os.scandir

    def counted(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and Path(path) == static:
            scans.append(path)
        return scandir(path, *args, **kwargs)

    with TestClient(app, base_url='http://127.0.0.1') as client:
        monkeypatch.setattr(os, 'scandir', counted)
        before = client.get('/')
        assert before.status_code == 200
        tokens = set(re.findall(r'/static/[^" ]+\?v=([0-9a-f]{12})', before.text))
        assert len(tokens) == 1
        assert len(scans) == 1
        bundle = client.get('/static/home-shell.js', params={'v': next(iter(tokens))})
        assert bundle.status_code == 200 and replacements['app.js'] in bundle.text

        (static / 'app.js').write_text('window.version = 2;')
        os.utime(static / 'app.js', ns=(0, 0))
        scans.clear()
        after = client.get('/')
        assert after.status_code == 200
        edited = set(re.findall(r'/static/[^" ]+\?v=([0-9a-f]{12})', after.text))
        assert len(edited) == 1 and edited != tokens
        assert len(scans) == 1
        refreshed = client.get('/static/home-shell.js', params={'v': next(iter(edited))})
        assert refreshed.status_code == 200 and 'window.version = 2;' in refreshed.text
        assert refreshed.headers['etag'] != bundle.headers['etag']

        stylesheet = client.get('/static/app-styles.css')
        (static / 'app-styles.css').write_text('body { color: tan; }')
        os.utime(static / 'app-styles.css', ns=(0, 0))
        styled = client.get('/')
        styled_tokens = set(re.findall(r'/static/[^" ]+\?v=([0-9a-f]{12})', styled.text))
        assert len(styled_tokens) == 1 and styled_tokens != edited
        updated_css = client.get('/static/app-styles.css', headers={'If-None-Match': stylesheet.headers['etag']})
        assert updated_css.status_code == 200
        assert updated_css.text == 'body { color: tan; }'
        assert updated_css.headers['etag'] != stylesheet.headers['etag']
        # Reopening a cached Home tab makes no fragment request. Its existing
        # selection request must still advertise the new asset version.
        chosen = client.post('/home/format', data={'panel': 'notices'})
        assert chosen.status_code == 204
        assert chosen.headers['X-App-Asset-Version'] == next(iter(styled_tokens))


def test_new_template_snapshot_changes_asset_token_and_home_fragment_header(store, monkeypatch):
    first_app = webapp.create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)
    with TestClient(first_app, base_url='http://127.0.0.1') as client:
        first = client.get('/')
        assert first.status_code == 200
        old = re.search(r'<meta name="app-asset-version" content="([0-9a-f]{12})">', first.text).group(1)

    get_source = FileSystemLoader.get_source

    def changed_template(loader, environment, name):
        source, filename, uptodate = get_source(loader, environment, name)
        if name == 'home.html':
            source += '\n<!-- updated Home template -->'
        return source, filename, uptodate

    monkeypatch.setattr(FileSystemLoader, 'get_source', changed_template)
    next_app = webapp.create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)
    with TestClient(next_app, base_url='http://127.0.0.1') as client:
        current = client.get('/')
        assert current.status_code == 200
        new = re.search(r'<meta name="app-asset-version" content="([0-9a-f]{12})">', current.text).group(1)
        assert new != old
        fragment = client.get('/?panel=unlocks&fragment=1')
        assert fragment.status_code == 200
        assert fragment.headers['X-App-Asset-Version'] == new
