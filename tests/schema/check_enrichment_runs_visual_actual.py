"""Render the enrichment chart over a private snapshot of the installed library."""
import socket
from contextlib import closing

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.repos import recording_library
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def test_actual_library_enrichment_chart(page, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        rows = store.conn.execute(
            f'WITH scope AS ({recording_library.ENRICHMENT_SQL}) '
            'SELECT r.id FROM scope JOIN recordings r ON r.id=scope.recording_id '
            "WHERE r.enrichment_run_history<>'[]' LIMIT 21").fetchall()
        assert len(rows) == 21
        ids = [row[0] for row in rows]
        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                # Keep the rendered snapshot stable while inspecting chart
                # focus. Periodic stats swaps otherwise detach the chart.
                page.route('**/enrich/stats', lambda route: route.abort())
                page.set_viewport_size({'width': 1440, 'height': 900})
                page.goto(f'http://127.0.0.1:{port}/enrich')
                expect(page.locator('.enrich-support-ring')).to_be_visible(timeout=30_000)
                expected_support = store.enrichment_reports.conflict_support_breakdown()
                evidence = page.get_by_role('region', name='Song details awaiting review')
                expect(evidence.locator('.enrich-support-item .section-note')).to_have_text(
                    [f'{expected_support[key]:,}' for key in ('corroborated', 'single', 'no_value', 'no_support')])
                expect(evidence.locator('.enrich-support-note')).to_have_count(0)
                chart = page.get_by_role('region', name='Enrichment run chart')
                details = chart.locator('.enrich-repeat-series title').all_text_contents()
                assert any('Earlier checks:' in title for title in details)
                expect(chart.locator('.enrich-history-gap, .enrich-run-label')).to_have_count(0)
                expect(chart.locator('svg')).to_have_count(1)
                expect(chart.locator('.enrich-first-line')).to_have_count(1)
                expect(chart.locator('.enrich-run-readout:visible')).to_contain_text('Latest run')
                expect(chart.locator('.enrich-run-readout:visible .enrich-run-dates')).to_be_visible()
                initial_runs = chart.locator('.enrich-repeat-series').count()
                page.screenshot(path=report_file('enrichment-runs-installed-history.png'), full_page=True)
                page.set_viewport_size({'width': 1024, 'height': 900})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                page.screenshot(path=report_file('enrichment-history-1024.png'), full_page=True)
                page.set_viewport_size({'width': 1440, 'height': 900})
                earlier = chart.locator('.enrich-repeat-series').first
                earlier.focus()
                expect(chart.locator('.enrich-run-readout:visible')).to_contain_text('Earlier checks')
                chart.scroll_into_view_if_needed()
                dot = chart.locator('.enrich-repeat-series .enrich-run-dot').last.bounding_box()
                page.mouse.move(dot['x'] + dot['width'] / 2 + 8, dot['y'] + dot['height'] / 2)
                expect(chart.locator('.enrich-run-readout:visible')).to_contain_text('Latest run')
                page.screenshot(path=report_file('enrichment-runs-installed-hover.png'), full_page=True)

                store.enrichment_queue.repository.finish_run()
                for index, size in enumerate((11, 7, 3)):
                    started = 1_800_000_000. + index * 3600
                    chosen = ids[index:index + size]
                    halfway = size // 2
                    store.enrichment_queue.mark_recordings_enriched(chosen[:halfway], now=started)
                    store.enrichment_queue.mark_recordings_enriched(chosen[halfway:], now=started + 1320)
                    store.enrichment_queue.repository.finish_run()
                page.reload()
                chart = page.get_by_role('region', name='Enrichment run chart')
                expect(chart.get_by_text('Latest run · 3 tracks', exact=False)).to_be_visible()
                expect(chart.locator('svg')).to_have_count(1)
                expect(chart.locator('.enrich-repeat-series .enrich-run-line')).to_have_count(initial_runs + 3)
                expect(chart.locator('.enrich-run-readout:visible')).to_contain_text('Latest run · 3 tracks')
                # Small runs close together in a months-long history can share
                # a screen pixel; keyboard focus must still identify each one.
                for index, size in enumerate((11, 7, 3)):
                    chart.locator('.enrich-repeat-series').nth(initial_runs + index).focus()
                    expect(chart.locator('.enrich-run-readout:visible')).to_contain_text(f'{size} tracks')
                page.screenshot(path=report_file('enrichment-runs-actual.png'), full_page=True)
