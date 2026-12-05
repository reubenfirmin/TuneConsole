"""Actual-library cutover, file-only status, and independent on-demand outputs."""
from contextlib import closing
import json
from time import perf_counter

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.core import updatecheck
from yt_playlist.rec import account_growth, onboarding
from yt_playlist.web.app import create_app


def test_installed_progress_cutover_and_on_demand_music(monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    report = {}
    destination = report_file('onboarding-progress.json')
    store = Store(path)
    with closing(store.conn):
        previous = dict(store.conn.execute("SELECT key,value FROM settings WHERE key IN "
            "('onboard_setup_complete','home_main_unlocks_complete_at','home_main_unlocks_reset_at')"))
        started = perf_counter()
        store.init_schema()
        report['upgrade_seconds'] = perf_counter() - started
        report['previous'] = previous
        saved = store.onboarding_progress.read()
        report['saved'] = saved
        report['file_bytes'] = store.onboarding_progress.path.stat().st_size
        assert saved['setup_complete']
        if previous.get('home_main_unlocks_complete_at'):
            assert saved['complete_at'] == float(previous['home_main_unlocks_complete_at'])
        assert not store.conn.execute("SELECT key FROM settings WHERE key IN "
            "('onboard_setup_complete','home_main_unlocks_complete_at','home_main_unlocks_reset_at')").fetchall()
        def forbidden(*args, **kwargs):
            raise AssertionError('Status opened the library or selected feature outputs')
        before = store.onboarding_progress.path.read_bytes()
        with monkeypatch.context() as patch:
            patch.setattr(store, 'read_view', forbidden)
            store.conn.set_authorizer(lambda *args: 1)
            try:
                started = perf_counter()
                state = account_growth.view(store, 10000000000)
                report['direct_status_seconds'] = perf_counter() - started
                assert onboarding.arrival_status(store)['setup']['complete']
            finally:
                store.conn.set_authorizer(None)
        assert store.onboarding_progress.path.read_bytes() == before
        report['complete'] = state['complete']
        destination.write_text(json.dumps(report, indent=2) + '\n')
        account = store.accounts.get_master_account().id
        app = create_app(store, lambda: {account: FakeClient()}, background_work=False)
        with TestClient(app, base_url='http://127.0.0.1') as client:
            before = store.onboarding_progress.path.read_bytes()
            report['requests'] = []
            for method, route, data in (
                    ('get', '/home/growth', None),
                    ('post', '/home/refresh-cards', None),
                    ('get', '/home/album-choices', None),
                    ('get', '/home/discovery', None),
                    ('get', '/home/revisit', None),
                    ('get', '/home/into-recently', None),
                    ('post', '/home/vibe', {'vibe': 'relax'})):
                started = perf_counter()
                response = getattr(client, method)(route, **({'data': data} if data is not None else {}))
                item = {'route': route, 'seconds': perf_counter() - started, 'status': response.status_code}
                report['requests'].append(item)
                if route == '/home/growth':
                    assert response.json()['complete'] == state['complete']
                    assert store.onboarding_progress.path.read_bytes() == before
                elif route in ('/home/refresh-cards', '/home/vibe') and response.status_code == 200:
                    cards = response.context['protos']
                    item['cards'] = [{'label': card['label'], 'lane': card['lane'],
                        'tracks': [{key: track.get(key) for key in ('key', 'title', 'artist', 'video_id')}
                                   for track in card['tracks']]} for card in cards]
                    assert len(cards) == 4 and all(len(card['tracks']) >= 4 for card in cards)
                    assert all(track.get('key') and track.get('title') for card in cards for track in card['tracks'])
                else:
                    item['rendered_bytes'] = len(response.content)
                    fields = {
                        '/home/album-choices': ('albums',),
                        '/home/discovery': ('discovery_tracks', 'discovery_albums', 'discovery_artists'),
                        '/home/revisit': ('rediscover', 'rediscover_albums', 'rediscover_tracks'),
                        '/home/into-recently': ('cards',),
                    }[route]
                    item['outputs'] = {}
                    for field in fields:
                        rows = response.context[field]
                        item['outputs'][field] = {'count': len(rows), 'sample': [
                            {key: row.get(key) for key in (
                                'key', 'video_id', 'title', 'name', 'artist', 'browse_id', 'id', 'subject')
                             if row.get(key) is not None} for row in rows[:3]]}
                    assert any(output['count'] for output in item['outputs'].values()), route
                destination.write_text(json.dumps(report, indent=2) + '\n')
                assert response.status_code == 200, (route, response.text[:300])
    restarted = Store(path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert restarted.onboarding_progress.read()['complete_at'] == saved['complete_at']
        assert onboarding.setup_completed(restarted)
