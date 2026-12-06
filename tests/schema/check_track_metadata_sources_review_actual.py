"""Independent saved Phoenix evidence and ordinary navigation, with request timings."""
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
def test_saved_phoenix_sources_through_search_with_navigation_diagnostics(page, monkeypatch):
    report = {}
    database = managed_database(report=report)
    if database is None:
        pytest.skip('Requires a managed actual-library snapshot')
    store = Store(database)
    with closing(store.conn):
        store.init_schema()
        store.conn.execute('PRAGMA query_only=ON')
        before = store.conn.total_changes
        track = store.tracks.recording_detail(1444)
        facts = store.enrichment_reports.repository.track_metadata_facts(1444)
        selection = next(event for event in facts['selections'] if event[0] == 1000890)
        assert selection[1:4] == [1444, 'mb_year', 'musicbrainz']
        assert track['year'] == '2001' and track['video_id'] == 'ADdaooPZG50'
        rows = store.enrichment_reports.track_metadata_provenance(track)
        by_field = {row['field']: row for row in rows}
        assert by_field['mb_year']['selected']['identity'] == 'Selection 1000890'
        assert by_field['mb_year']['selected']['provider'] == 'MusicBrainz'
        assert {(offer['text'], offer['provider']) for offer in by_field['mb_year']['alternatives']} >= {
            ('1997', 'Deezer'), ('2001', 'MusicBrainz')}
        assert any(offer['provider'] == 'Deezer' and offer['text'] == '126.8 BPM'
                   for offer in by_field['bpm']['alternatives'])
        assert by_field['bpm']['text'] == '136.823 BPM'
        assert any(offer['provider'] == 'iTunes' and offer['text'] == 'Dance'
                   for offer in by_field['genre']['alternatives'])
        assert by_field['title']['selected']['provider'] == 'Unknown'
        assert by_field['artist']['selected']['provider'] == 'Unknown'
        assert store.conn.total_changes == before
        report.update(selected_year_event=selection, rows=rows, query_only_changes=0)
        store.conn.execute('PRAGMA query_only=OFF')
        monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
        app = create_app(store, dict, background_work=False)
        events = []
        errors = []
        started = perf_counter()

        def trace_request(request):
            if any(part in request.url for part in ('/track/', '/music-search', '/search')):
                events.append({'kind': 'request', 'url': request.url,
                               'seconds': perf_counter() - started})

        def trace_response(response):
            if any(part in response.url for part in ('/track/', '/music-search', '/search')):
                events.append({'kind': 'response', 'url': response.url, 'status': response.status,
                               'seconds': perf_counter() - started})

        page.on('request', trace_request)
        page.on('response', trace_response)
        page.on('requestfailed', lambda request: events.append({'kind': 'failed',
            'url': request.url, 'failure': request.failure, 'seconds': perf_counter() - started}))
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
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
                    page.screenshot(path=report_file('phoenix-search-result.png'))
                    clicked = perf_counter()
                    link.click()
                    # Observe completion separately from its duration. The first
                    # unchanged author check exceeded its five-second wait.
                    expect(page.get_by_role('heading', name='Phoenix', exact=True)).to_be_visible(timeout=60000)
                    report['click_to_visible_seconds'] = perf_counter() - clicked
                    section = page.locator('#track-metadata-sources')
                    expect(section).to_be_visible()
                    year = section.locator('[data-metadata-field="mb_year"]')
                    expect(year.locator('td').nth(0)).to_have_text('2001')
                    expect(year.locator('td').nth(1)).to_contain_text('MusicBrainz')
                    expect(year.locator('td').nth(1)).to_contain_text('Selection 1000890')
                    expect(year.locator('td').nth(2)).to_contain_text('1997')
                    expect(year.locator('td').nth(2)).to_contain_text('Deezer')
                    expect(year.get_by_role('link', name='Release', exact=True)).to_have_attribute(
                        'href', 'https://musicbrainz.org/release/3d0661a5-b8a4-4045-9aa9-566812b8bc78')
                    for width, height in ((1440, 1000), (1920, 1080)):
                        page.set_viewport_size({'width': width, 'height': height})
                        year.scroll_into_view_if_needed()
                        page.screenshot(path=report_file(f'phoenix-comparison-{width}.png'))
                        page.screenshot(path=report_file(f'phoenix-page-{width}.png'), full_page=True)
                    report['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
                    report['final_url'] = page.url
                    assert errors == []
        finally:
            report.update(request_events=events, browser_errors=errors,
                entry_point='Artists > Search music > visible Phoenix library result > Track details',
                limits='Private actual-library copy; no providers or audible playback. Navigation duration retained, not accepted as instant.',
                source_hashes={name: hashlib.sha256(Path('src/yt_playlist', name).read_bytes()).hexdigest()
                    for name in ('enrich/track_provenance.py', 'repos/enrichment_reports.py', 'web/routes/track.py')})
            report_file('phoenix-independent-review.json').write_text(json.dumps(report, indent=2, default=str))
