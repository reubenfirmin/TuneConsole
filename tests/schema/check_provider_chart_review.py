"""Independent cold-page acceptance of the provider chart on a private library."""
import json
import socket
from collections import Counter, defaultdict
from contextlib import closing
from time import perf_counter

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.provider_queries import recording_mbid
from yt_playlist.core.store import Store
from yt_playlist.repos import catalog_query
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def _saved_genre_counts(store):
    """Reconcile the rendered counts with saved genre results, not generic hits."""
    run = store.conn.execute("SELECT value FROM settings WHERE key='enrich_active_run_id'").fetchone()[0]
    counts = defaultdict(Counter)
    rows = store.conn.execute(
        f'WITH scope AS ({catalog_query.LIBRARY_RECORDINGS_SQL}) '
        'SELECT s.provider,s.outcomes,r.effective_mb_recording_id mbid,r.enrichment_run_history history '
        'FROM scope JOIN enrichment_provider_state s USING(recording_id) '
        "JOIN recordings r ON r.id=scope.recording_id WHERE s.outcomes<>'[]'")
    for row in rows:
        if row['provider'] == 'wikidata' and not recording_mbid(row['mbid']):
            continue
        outcomes = json.loads(row['outcomes'])
        history = json.loads(row['history'])
        periods = {'All': outcomes[-1]}
        if history and history[-1][0] == run and history[-1][2] == 1:
            first = next(index for index, event in enumerate(history) if event[0] == run and event[2] == 1)
            start = history[first - 1][1] if first else float('-inf')
            current = [outcome for outcome in outcomes if start < outcome[0] <= history[-1][1]]
            if current:
                periods['Current run'] = current[-1]
        for period, (_, matched, genre) in periods.items():
            expected = counts[row['provider'], period]
            expected['checked'] += 1
            expected['genre_suggestions'] += bool(genre and genre.strip())
            expected['metadata_matches'] += bool(matched)
    return counts


def test_provider_chart_cold_page_and_common_win_denominator(page, monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, log_level='warning'))
            with LiveServer(server, sockets=[listener]):
                started = perf_counter()
                responses = []
                page.on('response', lambda response: responses.append({
                    'status': response.status, 'seconds': perf_counter() - started,
                }) if response.url.endswith('/enrich/providers') else None)
                page.set_viewport_size({'width': 1440, 'height': 1000})

                def open_tool(name):
                    page.get_by_role('button', name='Tools', exact=True).click()
                    menu = page.locator('.tools-pop')
                    expect(menu).to_have_css('opacity', '1')
                    destination = menu.get_by_role('link', name=name, exact=True)
                    expect(destination).to_be_visible()
                    page.screenshot(path=report_file(f'provider-tools-{name.lower()}.png'), full_page=True)
                    destination.click()

                response = page.goto(f'http://127.0.0.1:{port}/', wait_until='domcontentloaded')
                report['home_status'] = response.status
                expect(page.get_by_role('button', name='Tools', exact=True)).to_be_visible(timeout=90000)
                report['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
                open_tool('Enrichment')
                card = page.get_by_role('region', name='Genre suggestions and selections', exact=True)
                expect(card.get_by_role('heading', name='Genre suggestions and selections', exact=True)).to_be_visible(
                    timeout=90000)
                report['main_page_seconds'] = perf_counter() - started
                page.screenshot(path=report_file('providers-cold-loading.png'), full_page=True)
                expect(card.locator('.enrich-provider-row').first).to_be_visible(timeout=90000)
                expect(card.locator('table')).to_have_count(0)
                report['chart_seconds'] = perf_counter() - started
                assert responses and all(row['status'] == 200 for row in responses)
                report['responses'] = responses
                saved = _saved_genre_counts(store)
                counts = []
                for row in card.locator('.enrich-provider-row').all():
                    expect(row.locator('.enrich-provider-bar')).to_have_count(4)
                    for period in ('All', 'Current run'):
                        offer = row.get_by_role('group', name=f'Genre suggestions · {period}', exact=True)
                        raw = offer.locator('.enrich-provider-count').inner_text().split()
                        offered, checked = int(raw[0].replace(',', '')), int(raw[2].replace(',', ''))
                        expected = saved[row.get_attribute('data-provider'), period]
                        assert (checked, offered) == (expected['checked'], expected['genre_suggestions'])
                        win = row.get_by_role('group', name=f'Selected genres · {period}', exact=True)
                        raw_wins = win.locator('.enrich-provider-count').inner_text().split()
                        won, denominator = int(raw_wins[0].replace(',', '')), int(raw_wins[2].replace(',', ''))
                        counts.append({'provider': row.get_attribute('data-provider'), 'period': period,
                                       'offered': offered, 'checked': checked,
                                       'metadata_matches': expected['metadata_matches'],
                                       'won': won, 'denominator': denominator,
                                       'share': win.locator('.enrich-provider-pct').inner_text()})
                for row in counts:
                    total_wins = sum(item['won'] for item in counts if item['period'] == row['period'])
                    assert total_wins > 0 and row['denominator'] == total_wins
                    displayed = row['share']
                    if not total_wins:
                        assert displayed == '—'
                        continue
                    true_share = 100 * row['won'] / total_wins
                    if displayed.startswith('<'):
                        assert 0 < true_share < float(displayed[1:-1])
                    else:
                        assert abs(float(displayed[:-1]) - true_share) <= .1
                report['providers'] = counts
                for period in ('All', 'Current run'):
                    assert sum(float(row['share'].removesuffix('%').removeprefix('<')) for row in counts
                               if row['period'] == period) == pytest.approx(100., abs=.1)
                assert {row['provider'] for row in counts} == {
                    'musicbrainz', 'lastfm', 'deezer', 'itunes', 'wikidata', 'discogs', 'acousticbrainz'}
                for width in (1920, 1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1100})
                    card.scroll_into_view_if_needed()
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    card.screenshot(path=report_file(f'providers-cold-complete-{width}.png'))
                    page.screenshot(path=report_file(f'provider-complete-page-{width}.png'), full_page=True)
                page.set_viewport_size({'width': 1440, 'height': 1100})
                open_tool('Setup')
                page.get_by_role('tab', name='Enrichment', exact=True).click()
                for provider, description in (
                    ('wikidata', 'Genres from a matching recording, with a verified song match as a fallback.'),
                    ('discogs', 'Genres from verified song or single matches, plus release years.'),
                ):
                    provider_card = page.locator(f'#setup-{provider}')
                    expect(provider_card).to_contain_text(description)
                    provider_card.scroll_into_view_if_needed()
                    provider_card.screenshot(path=report_file(f'provider-description-{provider}.png'))
                page.screenshot(path=report_file('provider-setup-complete-page.png'), full_page=True)
                open_tool('Audit')
                page.locator('.audit-tabs').get_by_role('link', name='Model map', exact=True).click()
                expect(page.locator('#mm-canvas')).to_have_attribute('data-settled', 'true', timeout=30000)
                page.get_by_role('combobox', name='Find a model or feature').fill('Metadata reconciliation')
                page.locator('#mm-results').get_by_role('button', name='Metadata reconciliation', exact=False).click()
                panel = page.get_by_role('dialog', name='Metadata reconciliation', exact=True)
                expect(panel).to_be_visible()
                expect(panel).to_contain_text('Work claims retain work scope')
                expect(panel).to_contain_text('Deferred priority songs yield to due ordinary work')
                page.screenshot(path=report_file('provider-metadata-definition.png'), full_page=True)
                report_file('provider-cold-review.json').write_text(json.dumps(report, indent=2))


