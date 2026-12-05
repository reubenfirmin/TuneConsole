"""Independently reconcile Taste and Enrichment counts on a private library copy."""

from contextlib import closing
from json import dumps
from socket import socket
from time import monotonic

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def test_actual_library_model_and_genre_counts_share_scope(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        scope = store.enrichment_reports.scope_coverage()
        library, discovery, combined = (scope[name] for name in ('library', 'discovery', 'all'))
        for key in ('total', 'genre', 'modeled'):
            assert combined[key] == library[key] + discovery[key]
        app = create_app(store, lambda: {}, background_work=False)
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                base = f'http://127.0.0.1:{port}'
                page.set_viewport_size({'width': 1440, 'height': 1000})
                started = monotonic()
                response = page.goto(base + '/taste#health', timeout=90000)
                assert response.ok
                lead = page.locator('#taste-health-panel .model-health-fact--lead')
                expect(lead).to_contain_text(f"{library['modeled']:,}", timeout=90000)
                expect(lead).to_contain_text(f"of {library['total']:,} Library recordings")
                missing = library['total'] - library['modeled']
                expect(lead).to_contain_text(
                    f"{missing:,} {'is' if missing == 1 else 'are'} not yet placed in the song similarity map")
                health_seconds = monotonic() - started
                page.screenshot(path=report_file('model-health-counts.png'), full_page=True)

                page.get_by_role('tab', name='Overview', exact=True).click()
                expect(page.locator('.taste-status-line')).to_have_count(0)
                page.screenshot(path=report_file('taste-overview.png'), full_page=True)

                started = monotonic()
                response = page.goto(base + '/enrich', timeout=90000)
                assert response.ok
                coverage = page.locator('.enrich-coverage-card')
                expect(coverage).to_contain_text(f"Library metadata coverage · {library['total']:,} recordings")
                expect(coverage.locator('.cov-row').first).to_contain_text(
                    f"{library['genre']:,}/{library['total']:,}")
                expect(coverage).to_contain_text(f"Discovery-only: {discovery['total']:,} recordings")
                expect(coverage).to_contain_text(f"Library + Discovery: {combined['total']:,} recordings")
                enrichment_seconds = monotonic() - started
                page.screenshot(path=report_file('enrichment-coverage-counts.png'), full_page=True)
                report_file('model-counts.json').write_text(dumps({
                    'library': library, 'discovery': discovery, 'combined': combined,
                    'health_seconds': health_seconds, 'enrichment_seconds': enrichment_seconds,
                }, indent=2) + '\n')
