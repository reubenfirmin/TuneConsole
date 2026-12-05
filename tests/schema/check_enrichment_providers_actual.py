"""Provider chart over retained answers in a private installed-library snapshot."""
import json
import socket
from contextlib import closing
from time import perf_counter

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.providers import enrichment
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def test_actual_library_provider_chart(page, monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        timings = {'sql_ms': 0., 'answer_reads': 0, 'answer_ms': 0.}
        acquire = store.enrichment_reports.repository.provider_outcome_facts
        read = store.enrichment_reports.read_document

        def timed_facts(*args, **kwargs):
            started = perf_counter()
            result = acquire(*args, **kwargs)
            timings['sql_ms'] += (perf_counter() - started) * 1000
            return result

        def timed_answer(*args, **kwargs):
            started = perf_counter()
            result = read(*args, **kwargs)
            timings['answer_reads'] += 1
            timings['answer_ms'] += (perf_counter() - started) * 1000
            return result

        monkeypatch.setattr(store.enrichment_reports.repository, 'provider_outcome_facts', timed_facts)
        monkeypatch.setattr(store.enrichment_reports, 'read_document', timed_answer)
        measurements = []
        for _ in range(2):
            started = perf_counter()
            ledger = store.enrichment_reports.provider_outcomes()
            measurements.append(round((perf_counter() - started) * 1000, 2))
        rows = ledger['providers']
        assert rows and sum(row['checked'] for row in rows) > 0
        assert all(0 <= row['offered'] <= row['checked'] for row in rows)
        library_coverage = store.enrichment_reports.scope_coverage()['library']
        library_total = library_coverage['total']
        assert all(row['checked'] <= library_total for row in rows)
        assert sum(row['used'] for row in rows) == ledger['wins']
        assert sum(ledger['accounting'].values()) == ledger['total'] == library_coverage['genre']
        if ledger['run_id']:
            run = store.enrichment_reports.current_run_coverage(ledger['run_id'])
            assert sum(row['run_used'] for row in rows) == ledger['run_wins']
            assert sum(ledger['run_accounting'].values()) == ledger['run_total'] == run['genre']
            assert ledger['run_wins'] < run['genre']  # Retained old genres are coverage, not fresh wins.
            assert sum(round(row['run_win_pct'] * 10) for row in rows) == 1000
        assert ledger['wins'] > 0
        assert sum(round(row['win_pct'] * 10) for row in rows) == 1000
        report.update(provider_outcomes=ledger, coverage=library_coverage,
                      calculation_ms=measurements, profile=timings)
        report_file('enrichment-provider-rates-actual.json').write_text(json.dumps(report, indent=2))

        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1100})
                    page.goto(f'http://127.0.0.1:{port}/enrich')
                    card = page.get_by_role('region', name='Genre suggestions and selections', exact=True)
                    expect(card.locator('.enrich-provider-legend')).to_contain_text('All', timeout=30000)
                    expect(card.locator('.enrich-provider-legend')).to_contain_text('Current run')
                    expect(card.locator('table')).to_have_count(0)
                    expect(card.locator('.enrich-provider-note')).to_have_count(0)
                    configured = {provider['name'] for provider in enrichment.PROVIDERS}
                    expect(card.locator('.enrich-provider-row')).to_have_count(len(configured))
                    for row in rows:
                        provider = card.locator(f'[data-provider="{row["provider"]}"]')
                        if row['provider'] not in configured:
                            expect(provider).to_have_count(0)
                            continue
                        expect(provider.locator('.enrich-provider-bar')).to_have_count(4)
                        expect(provider.locator('.enrich-provider-metric-name')).to_have_text([
                            'Genre suggestions', 'Selected genres'])
                        expect(provider.locator('.provider-icon svg')).to_have_count(1)
                        expect(provider.locator('small')).to_have_count(0)
                        assert provider.evaluate("node => getComputedStyle(node).borderTopStyle") == 'solid'
                        for pair in provider.locator('.enrich-provider-pair').all():
                            bars = pair.locator('.enrich-provider-bar')
                            first, second = (bar.bounding_box() for bar in bars.all())
                            assert 0 < second['y'] - first['y'] < 30
                            assert abs(first['x'] - second['x']) < 1
                            assert first['width'] > 100
                        for current in (False, True):
                            prefix, label = ('run_', 'Current run') if current else ('', 'All')
                            for metric, numerator, denominator in (
                                    ('Genre suggestions', row[prefix + 'offered'], row[prefix + 'checked']),
                                    ('Selected genres', row[prefix + 'used'], ledger['run_wins' if current else 'wins'])):
                                group = provider.get_by_role('group', name=f'{metric} · {label}', exact=True)
                                expect(group.locator('.enrich-provider-count')).to_have_text(f'{numerator:,} / {denominator:,}')
                    line_color = page.locator('.enrich-repeat-series').last.evaluate("node => getComputedStyle(node).getPropertyValue('--run-color').trim()")
                    current_color = card.get_by_role('group', name='Selected genres · Current run', exact=True).first.evaluate(
                        "node => getComputedStyle(node).getPropertyValue('--provider-color').trim()")
                    assert current_color == line_color
                    card.scroll_into_view_if_needed()
                    card.screenshot(path=report_file(f'enrichment-providers-{width}.png'))
                    page.screenshot(path=report_file(f'enrichment-page-providers-{width}.png'), full_page=True)
                    musicbrainz = card.locator('[data-provider="musicbrainz"]')
                    offer = musicbrainz.get_by_role('group', name='Genre suggestions · All', exact=True)
                    offer.scroll_into_view_if_needed()
                    page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
                    offer.locator('.enrich-provider-count').hover()
                    tip = page.get_by_role('tooltip')
                    expect(tip).to_be_visible()
                    expect(tip).to_have_text('All: Checks where MusicBrainz suggested a genre / completed checks for MusicBrainz.')
                    expect(tip).to_have_css('opacity', '1')
                    page.screenshot(path=report_file(f'enrichment-provider-checks-help-{width}.png'))
                    win = musicbrainz.get_by_role('group', name='Selected genres · Current run', exact=True)
                    win.focus()
                    expect(tip).to_have_text('Current run: Genres selected from MusicBrainz / genres selected from all providers. '
                                             'Manual choices and older genres without a matching provider result are excluded.')
                    expect(tip).to_have_css('opacity', '1')
                    page.screenshot(path=report_file(f'enrichment-provider-genres-help-{width}.png'))
