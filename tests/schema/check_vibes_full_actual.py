"""Render the complete Vibes page over a private copy of the installed library."""
import re
import socket
from contextlib import closing

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.rec import vibe_accuracy
from yt_playlist.repos import recording_library
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def _assert_distribution_layout(panel):
    for card in panel.locator('.taste-vibe-card').all():
        figures = [card.locator(f'.taste-vibe-distribution-{style}')
                   for style in ('sample', 'predicted', 'confidence')]
        sample, predicted, confidence = [figure.bounding_box() for figure in figures]
        assert sample['y'] + sample['height'] < predicted['y']
        assert abs(predicted['y'] - confidence['y']) < 1
        assert predicted['x'] + predicted['width'] < confidence['x']
        for figure in figures:
            expect(figure.locator('figcaption span')).to_have_count(0)
            plot = figure.locator('.taste-vibe-distribution-plot')
            if plot.count():
                figure_bounds, plot_bounds = figure.bounding_box(), plot.bounding_box()
                assert abs(plot_bounds['x'] - figure_bounds['x'] - 48) < 1
                assert abs(plot_bounds['x'] + plot_bounds['width'] -
                           figure_bounds['x'] - figure_bounds['width'] + 18) < 1


def test_actual_library_vibes_full_page(page, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        vibe_accuracy.prepare(store)
        expected = {}
        seen = set()
        for vibe, recording_id, score, support, source, variance in store.conn.execute(f'''
                WITH eligible AS NOT MATERIALIZED ({recording_library.ENRICHMENT_SQL})
                SELECT fit.vibe, fit.recording_id, fit.score, fit.support, fit.source, fit.variance
                FROM served_vibe_fits fit JOIN eligible USING(recording_id)
                WHERE fit.support>0'''):
            assert (vibe, recording_id) not in seen
            seen.add((vibe, recording_id))
            bands = expected.setdefault(vibe, {style: [0] * 10 for style in ('sample', 'predicted', 'confidence')})
            bands['sample' if source == 'audio_measurement' else 'predicted'][min(9, max(0, int(score * 10)))] += 1
            if source in ('artist', 'artist_genre', 'genre') and variance is not None:
                certainty = support * max(0, 1 - variance / .25)
                bands['confidence'][min(9, int(certainty * 10))] += 1
        print('VIBE_CONFIDENCE_BANDS', {key: value['confidence'] for key, value in expected.items()}, flush=True)
        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                response = page.goto(f'http://127.0.0.1:{port}/taste#vibes', timeout=90000)
                assert response.ok
                panel = page.locator('.taste-vibes')
                expect(panel.locator('.taste-vibe-card')).to_have_count(6, timeout=90000)
                assert panel.locator('[hx-get="/taste/vibe-fit"]').count() == 0
                assert 'Vibe scores are updating' not in panel.inner_text()
                sampled, estimated, playback = [], [], []
                for card in panel.locator('.taste-vibe-card').all():
                    counts = card.locator('.taste-vibe-counts dd').all_text_contents()
                    sample_fit, sample_total = (int(value.replace(',', '')) for value in
                                                re.findall(r'\d[\d,]*', counts[0])[:2])
                    estimate_fit, estimate_total = (int(value.replace(',', '')) for value in
                                                    re.findall(r'\d[\d,]*', counts[1])[:2])
                    sampled.append((sample_fit, sample_total))
                    estimated.append((estimate_fit, estimate_total))
                    playback.append(counts[2].strip())
                    assert 0 < sample_fit <= sample_total
                    assert 0 < estimate_fit <= estimate_total
                    assert re.fullmatch(r'\d+\.\d%', counts[2].strip())
                    key = card.get_attribute('aria-labelledby').removeprefix('taste-vibe-')
                    bands = expected.get(key, {style: [0] * 10 for style in ('sample', 'predicted', 'confidence')})
                    for style, total in (('sample', sample_total), ('predicted', estimate_total),
                                         ('confidence', sum(bands['confidence']))):
                        figure = card.locator(f'.taste-vibe-distribution-{style}')
                        assert sum(bands[style]) == total
                        label = {'sample': 'Measured from audio', 'predicted': 'Estimated', 'confidence': 'Confidence'}
                        assert figure.locator('figcaption').inner_text().strip() == label[style]
                        if total:
                            expect(figure.locator('desc')).to_contain_text(', '.join(map(str, bands[style])))
                            expect(figure.locator('polyline')).to_be_visible()
                        else:
                            expect(figure.get_by_text('No audio measurements yet.' if style == 'sample'
                                                      else 'No estimates yet.')).to_be_visible()
                assert len(set(sampled)) > 1 and len(set(estimated)) > 1
                assert len(set(playback)) > 1
                _assert_distribution_layout(panel)
                chart = page.get_by_role('region', name='Vibe prediction error')
                expect(chart.locator('p')).to_have_count(1)
                expect(chart.locator('button, select, input, details')).to_have_count(0)
                plots = chart.get_by_label('Vibe predictions checked against audio', exact=True)
                expect(plots.locator('.taste-vibe-error-panel')).to_have_count(len(vibe_accuracy.PRESETS))
                for key, preset in vibe_accuracy.PRESETS.items():
                    history = vibe_accuracy.history(store.vibe_models.accuracy, key)
                    coverage = chart.get_by_label(f"{preset['label']} prediction coverage", exact=True)
                    expect(coverage).to_contain_text(
                        f"{history['total']} of {history['eligible_total']} songs compared")
                    cells = plots.locator(f'.taste-vibe-error-day[data-vibe="{key}"]')
                    expect(coverage.locator('.taste-vibe-error-coverage')).to_have_count(len(history['periods']))
                    expect(cells.locator('.taste-vibe-error-histogram')).to_have_count(
                        2 * sum(bool(period['count']) for period in history['periods']))
                    for period in history['periods']:
                        assert period['eligible'] == period['count'] + period['single'] + period['missing']
                        actual = cells.and_(plots.locator(f'[data-date="{period["date"]}"]'))
                        expect(coverage.locator(f'[data-date="{period["date"]}"]')).to_have_attribute(
                            'aria-label', f"{period['label']}: {period['count']} of {period['eligible']} songs compared; "
                            f"{period['single']} with one prior prediction; "
                            f"{period['missing']} without a prior prediction")
                        for index, prediction in enumerate(('earlier', 'latest')):
                            counts = actual.locator(f'[data-prediction="{prediction}"] .taste-vibe-error-bin').evaluate_all(
                                '(bins) => bins.map(bin => Number(bin.dataset.count))')
                            assert counts == (period['errors'][index] if period['count'] else [])
                            if period['count']:
                                assert sum(counts) == period['count']
                    print(key, 'compared', history['total'], 'one prediction',
                          sum(period['single'] for period in history['periods']), 'no predictions',
                          sum(period['missing'] for period in history['periods']), flush=True)
                page.evaluate('window.scrollTo(0, 0)')
                page.screenshot(path=report_file('vibes-full-actual.png'), full_page=True)
                chart.screenshot(path=report_file('vibes-error-actual.png'),
                                 style='.setup-status, .topbar { visibility: hidden !important; }')
                page.set_viewport_size({'width': 1024, 'height': 900})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                _assert_distribution_layout(panel)
                page.evaluate('window.scrollTo(0, 0)')
                page.screenshot(path=report_file('vibes-full-actual-1024.png'), full_page=True)
                chart.screenshot(path=report_file('vibes-error-actual-1024.png'),
                                 style='.setup-status, .topbar { visibility: hidden !important; }')
                # Exercise the empty estimate state on this private snapshot.
                with store.conn:
                    store.conn.execute("DELETE FROM recording_vibes WHERE vibe='release' "
                                       "AND source<>'audio_measurement'")
                    store.conn.execute("UPDATE recordings SET acousticbrainz_estimates="
                                       "json_remove(acousticbrainz_estimates, '$.release') "
                                       "WHERE acousticbrainz_estimates IS NOT NULL AND json_valid(acousticbrainz_estimates)")
                page.reload()
                release = page.get_by_role('article', name='Let off steam')
                expect(release.locator('.taste-vibe-distribution-predicted')).to_contain_text('No estimates yet.')
                expect(release.locator('.taste-vibe-distribution-confidence')).to_contain_text('No estimates yet.')
                expect(release.locator('.taste-vibe-distribution-sample [role="img"]')).to_be_visible()
                page.screenshot(path=report_file('vibes-no-estimates-actual.png'), full_page=True)
