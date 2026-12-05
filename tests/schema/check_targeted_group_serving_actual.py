"""Exercise the shared scoped crossings through the actual Library's HTTP readers."""
from contextlib import closing
import json
from time import perf_counter

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.repos import live_group_queries
from yt_playlist.web.app import create_app


def test_home_vibe_and_liked_landscape_use_scoped_current_connections(monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    adjacency = live_group_queries.adjacency_map

    def frontier(conn, *, from_groups=None):
        assert from_groups is not None, 'Serving must not preload the whole graph'
        return adjacency(conn, from_groups=from_groups)

    monkeypatch.setattr(live_group_queries, 'adjacency_map', frontier)
    crossings = live_group_queries._group_crossings
    reads = []

    def scoped(conn, group_id=None, *, group_ids=None, incident_groups=None):
        assert group_id is not None or group_ids is not None or incident_groups is not None
        started = perf_counter()
        rows = crossings(conn, group_id, group_ids=group_ids, incident_groups=incident_groups)
        reads.append({'group': group_id, 'groups': sorted(group_ids) if group_ids is not None else None,
                      'pairs': len(rows), 'milliseconds': 1000 * (perf_counter() - started)})
        return rows

    monkeypatch.setattr(live_group_queries, '_group_crossings', scoped)
    report = []
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        account = store.accounts.get_master_account().id
        app = create_app(store, lambda: {account: FakeClient()}, background_work=False)
        with TestClient(app, base_url='http://127.0.0.1') as client:
            for method, route, data in (
                    ('get', '/home/growth?navigation=true', None),
                    ('post', '/home/refresh-cards', None),
                    ('post', '/home/vibe', {'vibe': 'uplift'}),
                    ('post', '/home/vibe', {'vibe': ''}),
                    ('get', '/taste/panels/profile', None)):
                reads.clear()
                started = perf_counter()
                response = getattr(client, method)(route, **({'data': data} if data is not None else {}))
                entry = {'route': route, 'data': data, 'status': response.status_code,
                         'milliseconds': 1000 * (perf_counter() - started), 'reads': list(reads)}
                report.append(entry)
                report_file('targeted-group-http.json').write_text(json.dumps(report, indent=2) + '\n')
                assert response.status_code == 200
                if route.startswith('/home/growth'):
                    assert response.json()['ready_formats']['mixes']
                elif route.startswith('/home/'):
                    cards = response.context['protos']
                    entry['cards'] = [{'group': card.get('group_id'), 'lane': card['lane'],
                                       'tracks': len(card['tracks'])} for card in cards]
                    assert len(cards) == 4
                    assert all(len(card['tracks']) == 12 for card in cards)
                    assert all(row['group'] is not None for row in reads)
                else:
                    landscape = response.context['liked_landscape']
                    assert landscape['graph']['nodes'] and landscape['graph']['edges']
                    entry['liked_groups'] = len(landscape['graph']['nodes'])
                    assert len(reads) == 1 and reads[0]['groups'] is not None
                report_file('targeted-group-http.json').write_text(json.dumps(report, indent=2) + '\n')
