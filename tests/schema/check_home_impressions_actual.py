"""Replay a failed Home exposure on real prepared content in a private library."""
from contextlib import closing
import json
import socket

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.browser
@pytest.mark.parametrize('surface', ('discover', 'recent'))
def test_actual_visible_home_content_recovers_a_failed_impression(page, monkeypatch, surface):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, dict, background_work=False)
        endpoint = ('/discovery/impressions' if surface == 'discover'
                    else '/home/into-recently/impressions')
        attempts = []
        recover = False

        def respond(route):
            attempts.append(route.request.post_data_json)
            if recover:
                route.continue_()
            else:
                route.fulfill(status=503)

        page.route('**' + endpoint, respond)
        page.route('https://**', lambda route: route.abort())
        page.route('**/bridge/status', lambda route: route.fulfill(json={'connected': True}))
        page.set_viewport_size({'width': 1440, 'height': 1000})
        page.clock.install()
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            server = uvicorn.Server(uvicorn.Config(app, port=sock.getsockname()[1], log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                base = f'http://127.0.0.1:{sock.getsockname()[1]}'
                page.goto(base + f'/?panel={surface}#{surface}')
                selector = '[data-discovery-kind="track"]' if surface == 'discover' else '[data-story-subject]'
                tile = page.locator(selector).first
                expect(tile).to_be_attached()
                tile.scroll_into_view_if_needed()
                subject = tile.get_attribute('data-discovery-id' if surface == 'discover' else 'data-story-subject')

                def count():
                    if surface == 'recent':
                        return store.rec_ledger.story_views().get(subject, {}).get('views', 0)
                    return next(row['offered_count'] for row in store.discovery.get_discovered_tracks()
                                if row['identity_key'] == subject)

                before = count()
                page.wait_for_function('tile => discoveryExposure?.timers.has(tile)',
                                       arg=tile.element_handle(), polling=20)
                with page.expect_response(lambda response: response.url.endswith(endpoint) and response.status == 503):
                    page.clock.run_for(1000)
                assert count() == before
                recover = True
                with page.expect_response(lambda response: response.url.endswith(endpoint) and response.ok):
                    page.clock.run_for(3000)
                assert count() == before + 1
                requests = lambda: [item for item in attempts if subject in item.get('ids', item.get('subjects', []))]
                sent = len(requests())
                assert sent >= 2
                assert all(item == requests()[0] for item in requests())
                page.clock.run_for(35000)
                assert len(requests()) == sent
                assert count() == before + 1
                report_file(f'home-{surface}-impression-retry.json').write_text(json.dumps({
                    'surface': surface, 'subject': subject, 'before': before, 'after': count(),
                    'requests': requests(), 'failed_write_recovered': True,
                }, indent=2) + '\n')
