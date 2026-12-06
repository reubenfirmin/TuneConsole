"""Inspect the approved metadata source table using Phoenix's actual saved evidence."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
from socket import socket
from time import perf_counter

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_phoenix_metadata_sources_render_from_saved_evidence(page, monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        before = store.conn.total_changes
        store.conn.execute('PRAGMA query_only=ON')
        track = store.tracks.recording_detail(1444)
        start = perf_counter()
        rows = store.enrichment_reports.track_metadata_provenance(track)
        report['provenance_seconds'] = perf_counter() - start
        by_field = {row['field']: row for row in rows}
        year = by_field['mb_year']
        assert year['text'] == '2001' and year['selected']['provider'] == 'MusicBrainz'
        assert {('1997', 'Deezer'), ('2001', 'MusicBrainz')} <= {
            (offer['text'], offer['provider']) for offer in year['alternatives']}
        assert by_field['title']['selected']['provider'] == 'Unknown'
        assert by_field['artist']['selected']['provider'] == 'Unknown'
        assert by_field['bpm']['selected']['provider'] == 'AcousticBrainz'
        assert any(offer['text'] == '126.8 BPM' and offer['provider'] == 'Deezer'
                   for offer in by_field['bpm']['alternatives'])
        assert any(offer['text'] == 'Dance' and offer['provider'] == 'iTunes'
                   for offer in by_field['genre']['alternatives'])
        assert store.conn.total_changes == before
        # App admission may perform its own housekeeping in this private copy.
        # The provenance path above is independently exercised query-only.
        store.conn.execute('PRAGMA query_only=OFF')
        monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
        app = create_app(store, dict, background_work=False)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            base = f'http://127.0.0.1:{port}'
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(base + '/artists', timeout=90000)
                page.get_by_role('button', name='Search music…', exact=True).click()
                dialog = page.locator('#music-search')
                dialog.get_by_role('searchbox', name='Search music', exact=True).fill('Phoenix')
                link = dialog.locator('#music-library-results a[href="/track/recording/1444"]').first
                expect(link).to_be_visible(timeout=30000)
                link.click()
                expect(page.get_by_role('heading', name='Phoenix', exact=True)).to_be_visible()
                section = page.locator('#track-metadata-sources')
                section.scroll_into_view_if_needed()
                expect(section.get_by_role('heading', name='Metadata sources', exact=True)).to_be_visible()
                year_row = section.locator('[data-metadata-field="mb_year"]')
                expect(year_row.locator('td').nth(0)).to_have_text('2001')
                expect(year_row.locator('td').nth(1)).to_contain_text('MusicBrainz')
                expect(year_row.locator('td').nth(2)).to_contain_text('1997')
                expect(year_row.locator('td').nth(2)).to_contain_text('Deezer')
                expect(year_row.get_by_role('link', name='Release', exact=True)).to_have_attribute('href',
                    'https://musicbrainz.org/release/3d0661a5-b8a4-4045-9aa9-566812b8bc78')
                for width, height in ((1440, 1000), (1920, 1080)):
                    page.set_viewport_size({'width': width, 'height': height})
                    section.scroll_into_view_if_needed()
                    assert section.evaluate('(node) => node.scrollWidth <= node.clientWidth')
                    page.screenshot(path=report_file(f'2168-phoenix-metadata-{width}.png'), full_page=True)
                    year_row.scroll_into_view_if_needed()
                    page.screenshot(path=report_file(f'2168-phoenix-year-{width}.png'))
                report['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
        report.update(rows=rows, browser_errors=errors, query_only_provenance=True,
            entry_point='Artists > Search music > My library > Phoenix > Metadata sources',
            limits='Private actual-library snapshot. Saved provider evidence only; no installed writes, provider requests or audio actions.',
            source_hashes={name: hashlib.sha256(Path('src/yt_playlist', name).read_bytes()).hexdigest()
                for name in ('enrich/track_provenance.py', 'repos/enrichment_reports.py', 'web/templates/_partials/track_metadata_sources.html')})
        report_file('2168-phoenix-metadata-sources.json').write_text(json.dumps(report, indent=2, default=str))
        assert errors == []
