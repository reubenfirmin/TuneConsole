"""Current HTTP output paths and read-only status on a private actual Library."""
from contextlib import closing
import json
from time import perf_counter

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import updatecheck
from yt_playlist.core.onboarding_progress import MAIN_PATH
from yt_playlist.core.store import Store
from yt_playlist.rec import account_growth, onboarding


def test_actual_status_and_each_on_demand_http_path(monkeypatch):
    from yt_playlist.web.app import create_app

    report = {'scope': 'Actual captured music; only earned access supplied privately for #2138'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library workspace')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    destination = report_file('on-demand-http-review.json')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        report['captured_completion'] = store.onboarding_progress.read()['complete_at']
        store.onboarding_progress.record(1000, usable=MAIN_PATH + ('rediscover',), setup_complete=True)
        saved = store.onboarding_progress.path.read_bytes()

        def forbidden(*args, **kwargs):
            pytest.fail('Saved status opened a SQL read view')

        with monkeypatch.context() as patch:
            patch.setattr(store, 'read_view', forbidden)
            store.conn.set_authorizer(lambda *args: 1)
            try:
                started = perf_counter()
                assert account_growth.view(store, 10000000000)['complete']
                assert onboarding.arrival_status(store)['setup']['complete']
                report['direct_status_seconds'] = perf_counter() - started
            finally:
                store.conn.set_authorizer(None)
        assert store.onboarding_progress.path.read_bytes() == saved
        account = store.accounts.get_master_account().id
        app = create_app(store, lambda: {account: FakeClient()}, background_work=False)
        report['construction_updated_progress'] = store.onboarding_progress.path.read_bytes() != saved
        report['requests'] = []
        with TestClient(app, base_url='http://127.0.0.1') as client:
            from yt_playlist.core.worker_coordinator import BACKGROUND

            # Construction configures providers and startup reconciles local
            # sources. Those publications are separate from the read endpoints.
            app.state.ctx.work.coordinator.call(lambda: None, priority=BACKGROUND)
            saved = store.onboarding_progress.path.read_bytes()
            report['status_baseline'] = store.onboarding_progress.read()
            destination.write_text(json.dumps(report, indent=2) + '\n')
            for method, route, data in (
                    ('get', '/home/growth', None),
                    ('get', '/home/vibes-access', None),
                    ('post', '/home/refresh-cards', None),
                    ('get', '/home/album-choices', None),
                    ('get', '/home/discovery', None),
                    ('get', '/home/revisit', None),
                    ('get', '/home/into-recently', None),
                    ('post', '/home/vibe', {'vibe': 'relax'})):
                started = perf_counter()
                response = getattr(client, method)(route, **({'data': data} if data else {}))
                row = {'route': route, 'seconds': perf_counter() - started,
                       'status': response.status_code}
                report['requests'].append(row)
                assert response.status_code == 200, (route, response.text[:300])
                if route in ('/home/growth', '/home/vibes-access'):
                    row['result'] = response.json()
                    assert (row['result']['complete'] if route == '/home/growth'
                            else row['result']['allowed'])
                    assert store.onboarding_progress.path.read_bytes() == saved
                elif route in ('/home/refresh-cards', '/home/vibe'):
                    cards = response.context['protos']
                    row['cards'] = [{'label': card['label'], 'lane': card['lane'],
                        'tracks': [{key: track.get(key) for key in (
                            'key', 'recording_id', 'video_id', 'title', 'artist')}
                                   for track in card['tracks']]} for card in cards]
                    assert len(cards) == 4
                    assert all(card['tracks'] for card in cards)
                    assert all(track.get('key') and track.get('title')
                               for card in cards for track in card['tracks'])
                else:
                    fields = {
                        '/home/album-choices': ('albums',),
                        '/home/discovery': ('discovery_tracks', 'discovery_albums', 'discovery_artists'),
                        '/home/revisit': ('rediscover', 'rediscover_albums', 'rediscover_tracks'),
                        '/home/into-recently': ('cards',),
                    }[route]
                    row['outputs'] = {field: [{key: entry.get(key) for key in (
                        'key', 'recording_id', 'video_id', 'title', 'name', 'artist', 'browse_id', 'id', 'subject')
                        if entry.get(key) is not None} for entry in response.context[field]] for field in fields}
                    assert all(row['outputs'][field] for field in fields), route
                destination.write_text(json.dumps(report, indent=2) + '\n')
        report['retired_menus'] = {surface: store.rec_proposals.get_proposals(surface)
                                  for surface in ('home_prepared', 'home_tuned', 'home_choice')}
        assert not any(report['retired_menus'].values())
        report['completion_after'] = store.onboarding_progress.read()['complete_at']
        assert report['completion_after'] == 1000
        destination.write_text(json.dumps(report, indent=2) + '\n')
