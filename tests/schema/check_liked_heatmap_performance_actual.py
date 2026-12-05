"""Profile the existing liked-group view on a private actual-library snapshot."""
from contextlib import closing
from decimal import Decimal, ROUND_HALF_UP
from functools import wraps
from hashlib import sha256
import json
from pathlib import Path
from socket import socket
from time import perf_counter

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from tests.liked_heatmap_support import canvas_pair_color, hover_canvas_pair
from yt_playlist.controllers.taste_readings import TasteReadings
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.library import taste_composition
from yt_playlist.repos import listening_analytics, live_group_queries
from yt_playlist.rec import scoring, taste_analysis, taste_viz
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_liked_heatmap_performance_actual_library(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    server_times, errors = [], []
    page.on('pageerror', lambda error: errors.append(str(error)))

    def timed(owner, name):
        original = getattr(owner, name)

        @wraps(original)
        def measured(*args, **kwargs):
            started = perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                server_times.append({'call': f'{owner.__name__}.{name}',
                                     'ms': 1000 * (perf_counter() - started)})

        monkeypatch.setattr(owner, name, measured)

    timed(listening_analytics.ListeningAnalyticsRepo, 'liked_landscape')
    timed(listening_analytics.ListeningAnalyticsRepo, 'liked_group_crossings')
    timed(live_group_queries, '_group_crossings')
    timed(taste_composition, 'liked_landscape')
    timed(taste_viz, 'model_transparency')
    for name in ('source_weights', '_artist_shares', 'mode_layers', '_sources'):
        timed(TasteReadings, name)
    timed(taste_analysis, 'taste_breadth')
    timed(taste_analysis, 'era_distribution')
    timed(scoring, 'facet_breakdown')
    page.add_init_script('''
      window.heatmapTiming = {tasks: [], swap: null, ready: null, painted: null};
      new PerformanceObserver(list => {
        for (const task of list.getEntries())
          window.heatmapTiming.tasks.push({start: task.startTime, ms: task.duration});
      }).observe({type: 'longtask', buffered: true});
      document.addEventListener('htmx:beforeSwap', event => {
        if (event.detail.xhr.responseURL.endsWith('/taste/panels/profile'))
          window.heatmapTiming.swap = performance.now();
      });
      new MutationObserver(() => {
        if (window.heatmapTiming.ready !== null ||
            !document.querySelector('.taste-liked-heatmap-canvas[data-layout-ready="true"]')) return;
        window.heatmapTiming.ready = performance.now();
        requestAnimationFrame(() => requestAnimationFrame(() => {
          window.heatmapTiming.painted = performance.now();
        }));
      }).observe(document, {childList: true, subtree: true});
    ''')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, lambda: {}, background_work=False)
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(
                app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(f'http://127.0.0.1:{port}/playlists')
                page.evaluate('window.heatmapDocument = crypto.randomUUID()')
                document = page.evaluate('window.heatmapDocument')
                page.get_by_role('button', name='Tools', exact=True).click()
                taste_link = page.get_by_role('link', name='Taste model', exact=True)
                expect(taste_link).to_be_visible()
                expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
                page.screenshot(path=report_file('taste-menu-1440.png'))
                taste_link.click()
                with page.expect_response(lambda response: response.url.endswith('/taste/panels/profile')) as loaded:
                    page.get_by_role('tab', name='Taste profile', exact=True).click()
                assert loaded.value.ok
                assert page.evaluate('window.heatmapDocument') == document
                chart = page.locator('.taste-liked-heatmap-canvas')
                expect(chart).to_have_attribute('data-layout-ready', 'true', timeout=90000)
                page.wait_for_function('window.heatmapTiming.painted !== null')
                graph = json.loads(page.locator('[data-taste-liked-heatmap]').text_content())
                liked_nodes = [node for node in graph['nodes'] if node['likes']]
                assert len(liked_nodes) == int(chart.get_attribute('data-group-count'))
                expect(chart.locator('*')).to_have_count(0)
                report = {
                    'entry_point': 'Playlists > Tools > Taste model > Taste profile',
                    'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                    'coverage': page.locator('.taste-liked-group .taste-liked-coverage-label').inner_text(),
                    'server_calls': server_times.copy(),
                    'initial': page.evaluate('window.heatmapTiming'),
                    'request': page.evaluate('''performance.getEntriesByType('resource')
                      .filter(row => row.name.endsWith('/taste/panels/profile'))
                      .map(row => ({ms: row.duration, ttfb_ms: row.responseStart - row.requestStart,
                        bytes: row.decodedBodySize}))'''),
                    'chart_width': chart.bounding_box()['width'],
                    'panel_width': page.locator('.taste-liked-group').bounding_box()['width'],
                    'pair_count': len(liked_nodes) ** 2,
                    'cell_dom_nodes': chart.locator('*').count(),
                    'interactions': [],
                    'graph': graph,
                }
                report['assets'] = []
                static = Path(__file__).parents[2] / 'src/yt_playlist/web/static'
                for filename in ('taste-liked-heatmap.js', 'taste-eclecticism.js', 'app-styles.css'):
                    selector = (f'script[src*="/{filename}?"]' if filename.endswith('.js')
                                else f'link[href*="/{filename}?"]')
                    url = page.locator(selector).get_attribute('src' if filename.endswith('.js') else 'href')
                    response = page.request.get(f'http://127.0.0.1:{port}' + url)
                    digest = sha256(response.body()).hexdigest()
                    assert response.ok and digest == sha256((static / filename).read_bytes()).hexdigest()
                    report['assets'].append({'url': url, 'sha256': digest})
                page.locator('.taste-liked-heatmap-layout').screenshot(path=report_file('heatmap-overview-1440.png'))
                profiler = page.context.new_cdp_session(page)
                profiler.send('Profiler.enable')
                profiler.send('Profiler.start')
                for action in ('Zoom in', 'Zoom out', 'Zoom in', 'Show all'):
                    result = page.evaluate('''async name => {
                      const control = [...document.querySelectorAll('.taste-liked-heatmap-actions button')]
                        .find(button => button.textContent.trim() === name);
                      const started = performance.now();
                      control.click();
                      const handler = performance.now() - started;
                      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
                      return {action: name, handler_ms: handler, through_frame_ms: performance.now() - started,
                        cell_dom_nodes: document.querySelector('.taste-liked-heatmap-canvas').childElementCount};
                    }''', action)
                    report['interactions'].append(result)
                cpu_profile = profiler.send('Profiler.stop')['profile']
                report_file('heatmap-interaction-cpu.json').write_text(json.dumps(cpu_profile) + '\n')
                profiler.detach()
                # Pointer selection uses the existing production hit testing and
                # Alpine updates, rather than calling a private helper.
                for index in (0, len(liked_nodes) // 2, len(liked_nodes) - 1):
                    ordered = json.loads(chart.get_attribute('data-group-ids'))
                    hover_canvas_pair(page, chart, ordered[index], ordered[0])
                    expect(page.locator('.taste-liked-heatmap-selected > strong')).not_to_be_empty()
                page.set_viewport_size({'width': 1024, 'height': 1000})
                page.locator('.taste-liked-heatmap-layout').screenshot(path=report_file('heatmap-overview-1024.png'))
                # Contrast real supported, thin-evidence and missing relationships.
                # These named groups are present in the captured owner library.
                ids = {node['name']: node['id'] for node in liked_nodes}
                links = {frozenset((left, right)): (score, support)
                         for left, right, score, support in graph['edges']}
                report['contrasting_pairs'] = []
                pairs = [
                    ('supported', 'Relaxed rock', 'rock'),
                    ('thin evidence', 'funk', 'Electronic & Synth / House / Techno'),
                    ('missing', 'Music like Zedjue', 'rock (TOKYO SKA PARADISE ORCHESTRA)'),
                ]
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1000})
                    for label, left, right in pairs:
                        hover_canvas_pair(page, chart, ids[left], ids[right])
                        expect(page.locator('.taste-liked-heatmap-selected > strong')).to_have_text(left)
                        expect(page.locator('.taste-liked-heatmap-comparison > strong')).to_have_text(right)
                        edge = links.get(frozenset((ids[left], ids[right])))
                        if edge:
                            score = format(Decimal(str(edge[0] * 100)).quantize(
                                Decimal('.1'), rounding=ROUND_HALF_UP), 'f').rstrip('0').rstrip('.')
                            expected = f'Resemblance: {score}%'
                        else:
                            expected = 'No comparison recorded'
                        expect(page.locator('.taste-liked-heatmap-reading')).to_have_text(expected)
                        report['contrasting_pairs'].append({'width': width, 'kind': label,
                            'left': left, 'right': right, 'edge': edge, 'reading': expected,
                            'pixel': canvas_pair_color(chart, ids[left], ids[right])})
                        # Capture the actual viewport, including its navigation,
                        # separately from the tall element/full-page captures.
                        page.evaluate('''() => {
                          const card = document.querySelector('.taste-liked-group');
                          const header = document.querySelector('header');
                          const inset = getComputedStyle(header).position === 'fixed'
                            && header.getBoundingClientRect().height < 200
                            ? header.getBoundingClientRect().height + 16 : 16;
                          scrollTo({top: scrollY + card.getBoundingClientRect().top - inset,
                            behavior: 'instant'});
                        }''')
                        page.screenshot(path=report_file(f'heatmap-{label.replace(" ", "-")}-viewport-{width}.png'))
                    hover_canvas_pair(page, chart, ids['funk'], ids['funk'])
                    related = page.locator('.taste-liked-comparisons')
                    names = related.locator('.taste-liked-comparison-name').all_text_contents()
                    assert names[0] == 'Music like Underworld'
                    assert names.index('Electronic & Synth / House / Techno') > 0
                    weak = related.get_by_role('button').filter(has_text='Electronic & Synth / House / Techno')
                    weak.focus()
                    weak.press('Enter')
                    expect(weak).to_have_attribute('aria-pressed', 'true')
                    expect(page.locator('.taste-liked-heatmap-reading')).to_have_text('Resemblance: 99.5%')
                    report['contrasting_pairs'].append({'width': width, 'kind': 'accessible thin comparison',
                        'related_group_count': len(names), 'first': names[0],
                        'thin_comparison_position': names.index('Electronic & Synth / House / Techno')})
                report['all_long_tasks'] = page.evaluate('window.heatmapTiming.tasks')
                report['desktop_layouts'] = []
                for width, height in ((1024, 1000), (1440, 1000), (1920, 1080), (3096, 1924)):
                    page.set_viewport_size({'width': width, 'height': height})
                    hover_canvas_pair(page, chart, ids['funk'], ids['funk'])
                    page.locator('.taste-liked-group').evaluate('''el => {
                      scrollTo({top: scrollY + el.getBoundingClientRect().top - 16, behavior: 'instant'});
                    }''')
                    zoom = page.get_by_role('button', name='Zoom in', exact=True)
                    legend = page.locator('.taste-liked-heatmap-same-key')
                    expect(zoom).to_be_in_viewport()
                    expect(legend).to_be_in_viewport()
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    assert canvas_pair_color(chart, ids['funk'], ids['funk'])[3] == 255
                    report['desktop_layouts'].append({'viewport': {'width': width, 'height': height},
                        'canvas': chart.bounding_box(), 'legend': legend.bounding_box()})
                    page.screenshot(path=report_file(f'heatmap-compact-{width}.png'))
                report_file('heatmap-profile.json').write_text(json.dumps(report, indent=2) + '\n')
                # High density desktop rendering uses the same ordinary canvas,
                # not a phone emulation or an alternate chart implementation.
                with page.context.browser.new_context(
                        viewport={'width': 1440, 'height': 1000}, device_scale_factor=2) as display:
                    dense = display.new_page()
                    dense.on('pageerror', lambda error: errors.append(str(error)))
                    dense.goto(f'http://127.0.0.1:{port}/playlists')
                    dense.get_by_role('button', name='Tools', exact=True).click()
                    dense.get_by_role('link', name='Taste model', exact=True).click()
                    dense.get_by_role('tab', name='Taste profile', exact=True).click()
                    dense_chart = dense.locator('.taste-liked-heatmap-canvas')
                    expect(dense_chart).to_have_attribute('data-layout-ready', 'true', timeout=90000)
                    hover_canvas_pair(dense, dense_chart, ids['Relaxed rock'], ids['rock'])
                    supported_reading = next(pair['reading'] for pair in report['contrasting_pairs']
                                             if pair['kind'] == 'supported' and pair['width'] == 1440)
                    expect(dense.locator('.taste-liked-heatmap-reading')).to_have_text(supported_reading)
                    assert canvas_pair_color(dense_chart, ids['Relaxed rock'], ids['rock'])[3] == 255
                    report['high_density'] = dense_chart.evaluate('''el => ({
                      ratio: devicePixelRatio, width: el.width, cssWidth: el.getBoundingClientRect().width})''')
                    dense.locator('.taste-liked-heatmap-layout').screenshot(path=report_file('heatmap-density-2.png'))
                assert not errors, errors
                report_file('heatmap-profile.json').write_text(json.dumps(report, indent=2) + '\n')
