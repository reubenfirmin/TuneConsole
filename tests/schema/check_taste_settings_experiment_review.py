"""Review current Taste settings and comparisons on an isolated actual library."""
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
from socket import socket
import time

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.controllers.taste import Taste
from yt_playlist.controllers.taste_experiments import TasteExperiments
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.library import taste_experiment_preview
from yt_playlist.library.surface_composition import queries
from yt_playlist.rec import rec_params
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def test_actual_settings_and_experiment_workflow(page, monkeypatch):
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        experiments = TasteExperiments(store.settings, store.rec_model)
        now = time.time()
        original_profiles = deepcopy(experiments.profiles())
        rec_params.set_param(store, 'facet_gain', .35)
        experiments.save('Review lower influence')
        rec_params.set_param(store, 'facet_gain', .55)
        experiments.save('Review current influence')
        identities = {p['name']: identity for identity, p in experiments.profiles().items()}
        lower = identities['Review lower influence']
        current = identities['Review current influence']
        captured_lower = deepcopy(experiments.captured_values(lower))
        current_values = experiments.current()
        profiles, rows = taste_experiment_preview.compare(store, now, [lower, current])
        assert [p['id'] for p in profiles] == [current, lower]
        assert experiments.current() == current_values
        assert all(experiments.profiles()[key] == value for key, value in original_profiles.items())
        observed = {p['id']: {row['track'].key: row['results'][index] for row in rows}
                    for index, p in enumerate(profiles)}
        # Re-run the production ranker with actual effective settings, without the preview overlay.
        independent = {}
        for identity, gain in ((lower, .35), (current, .55)):
            rec_params.set_param(store, 'facet_gain', gain)
            with store.read_view(pinned=True) as reader:
                run = queries(reader).wheelhouse(now, 24, include_traces=True, explain=True)
            independent[identity] = run
            for key, result in observed[identity].items():
                if result['trace'] is not None:
                    assert result['trace']['final'] == pytest.approx(run['traces'][key]['final'])
                assert result['decision'] == run['decisions'].get(key)
        evidence['comparison'] = {
            'profiles': [p['name'] for p in profiles],
            'rows': len(rows),
            'production_candidates': {identity: len(run['traces']) for identity, run in independent.items()},
            'outcomes': taste_experiment_preview.presentation(profiles, rows)['summaries'],
            'songs': [{'key': row['track'].key,
                       'results': [{'position': result['decision']['position'] if result['decision'] else None,
                                    'score': result['trace']['final'] if result['trace'] else None,
                                    'outcome': result.get('outcome'), 'effect': result.get('effect')}
                                   for result in row['results']]} for row in rows],
        }
        app = create_app(store, lambda: {}, background_work=False)
        app.state.ctx.radio.stop()
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                base = f'http://127.0.0.1:{port}'
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(base + '/taste#experiment', timeout=90000)
                profile = page.locator('.taste-experiment-profile').filter(
                    has=page.get_by_role('heading', name='Review lower influence', exact=True))
                expect(profile).to_be_visible(timeout=90000)
                profile.locator('.taste-experiment-profile-head').hover()
                rename = profile.get_by_role('textbox', name='Rename Review lower influence', exact=True)
                rename.fill('Review renamed capture')
                page.screenshot(path=report_file('experiment-inline-rename-actual.png'))
                rename.press('Enter')
                expect(page.get_by_role('heading', name='Review renamed capture', exact=True)).to_be_visible()
                assert experiments.captured_values(lower) == captured_lower
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1000})
                    page.goto(base + '/taste#experiment/preview', timeout=90000)
                    expect(page.get_by_role('button', name='Compare profiles', exact=True)).to_be_visible()
                    for checkbox in page.locator('#taste-experiment-selection input[type=checkbox]').all():
                        checkbox.uncheck()
                    page.get_by_role('checkbox', name='Review renamed capture', exact=True).check()
                    page.get_by_role('checkbox', name='Review current influence', exact=True).check()
                    with page.expect_response(lambda response: response.url.endswith('/experiment-profiles/compare'),
                                              timeout=90000) as response:
                        page.get_by_role('button', name='Compare profiles', exact=True).click()
                    assert response.value.ok
                    expect(page.get_by_role('region', name='Result for Review current influence', exact=True)).to_be_visible()
                    expect(page.get_by_role('region', name='Result for Current settings', exact=True)).to_have_count(0)
                    page.mouse.move(10, 10)
                    page.screenshot(path=report_file(f'experiment-actual-{width}.png'), full_page=True)
                    ranking = page.get_by_role('table', name='Song ranking by profile', exact=True)
                    if ranking.count():
                        details = ranking.locator('details').first
                        details.locator(':scope > summary').click()
                        details.scroll_into_view_if_needed()
                        page.screenshot(path=report_file(f'experiment-details-actual-{width}.png'))
                    page.goto(base + '/taste#learning', timeout=90000)
                    expect(page.locator('.learning-card--sources .learning-dial')).to_be_visible(timeout=90000)
                    for selector, label in (('.learning-progress-cards', 'upper'), ('.learning-other', 'lower')):
                        section = page.locator(selector).last
                        section.scroll_into_view_if_needed()
                        section.screenshot(path=report_file(f'learning-{label}-actual-{width}.png'))
                        evidence[f'{label}_{width}'] = section.locator('.learning-dial').evaluate_all(
                            '(items) => items.map(item => ({top: item.getBoundingClientRect().top, text: item.innerText}))')
                    page.goto(base + '/taste#patterns', timeout=90000)
                    patterns = page.get_by_role('region', name='Listening patterns', exact=True)
                    expect(patterns).to_be_visible(timeout=90000)
                    page.screenshot(path=report_file(f'patterns-actual-{width}.png'), full_page=True)
                    page.goto(base + '/taste#settings', timeout=90000)
                    sections = page.get_by_role('tablist', name='Settings sections', exact=True)
                    expect(sections).to_be_visible(timeout=90000)
                    tabs = page.get_by_role('tablist', name='Taste Model sections', exact=True)
                    assert tabs.get_by_role('tab').all_text_contents()[-2:] == ['Settings', 'Experiment']
                    for name, label in (('Main controls', 'main'), ('Genres', 'genres'), ('By feature', 'features'),
                                        ('Learning', 'learning'), ('Mix sources', 'mix')):
                        sections.get_by_role('tab', name=name, exact=True).click()
                        panel = page.locator(f'#taste-settings-{label}-panel')
                        expect(panel).to_be_visible()
                        evidence[f'settings_{label}_{width}'] = panel.get_by_role('slider').count()
                        page.mouse.move(10, 10)
                        page.screenshot(path=report_file(f'settings-{label}-actual-{width}.png'), full_page=True)
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        evidence['source_hashes'] = {name: sha256(Path(name).read_bytes()).hexdigest() for name in (
            'src/yt_playlist/web/templates/taste.html',
            'src/yt_playlist/web/templates/_partials/taste_learning_card.html',
            'src/yt_playlist/library/taste_experiment_preview.py',
        )}
        Path(report_file('taste-settings-experiment-review.json')).write_text(json.dumps(evidence, indent=2))


def test_actual_experiment_reset_and_restore(page, monkeypatch):
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        taste = Taste(store.settings, store.rec_model)
        taste.save_checkpoint(time.time(), replace=True)
        rec_params.set_param(store, 'breadth_bias', .5)
        store.rec_model.set_weight('lane:deep_cut', 1.8, now=time.time())
        saved_weights = store.rec_model.weight_records()
        vector_count = store.rec_model.rec_vectors_count()
        app = create_app(store, lambda: {}, background_work=False)
        app.state.ctx.radio.stop()
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.goto(f'http://127.0.0.1:{port}/taste#experiment')
                recovery = page.get_by_role('region', name='Back up or reset live settings', exact=True)
                expect(recovery).to_be_visible()
                expect(recovery).not_to_contain_text('starting point')
                recovery.get_by_role('button', name='Replace settings backup', exact=True).click()
                dialog = page.get_by_role('dialog')
                expect(dialog).to_contain_text('Replace your settings backup')
                with page.expect_response(lambda response: response.url.endswith('/taste/checkpoint')
                                          and response.request.method == 'POST'):
                    dialog.get_by_role('button', name='Confirm', exact=True).click()
                expect(recovery.get_by_role('button', name='Restore settings backup', exact=True)).to_be_enabled()
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1000})
                    recovery.scroll_into_view_if_needed()
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.screenshot(path=report_file(f'experiment-recovery-{width}.png'), full_page=True)

                recovery.get_by_role('button', name='Reset all settings', exact=True).click()
                dialog.get_by_role('button', name='Cancel', exact=True).click()
                assert rec_params.get_param(store, 'breadth_bias') == .5
                assert store.rec_model.weight_records() == saved_weights
                recovery.get_by_role('button', name='Reset all settings', exact=True).click()
                with page.expect_response(lambda response: response.url.endswith('/taste/reset-all')):
                    dialog.get_by_role('button', name='Confirm', exact=True).click()
                expect(recovery).to_be_visible()
                assert rec_params.get_param(store, 'breadth_bias') == 0
                assert store.rec_model.weight_records() == {}

                recovery.get_by_role('button', name='Restore settings backup', exact=True).click()
                expect(dialog).to_contain_text('Restore your settings backup?')
                with page.expect_response(lambda response: response.url.endswith('/taste/checkpoint/restore')):
                    dialog.get_by_role('button', name='Confirm', exact=True).click()
                expect(recovery).to_be_visible()
                assert rec_params.get_param(store, 'breadth_bias') == .5
                assert store.rec_model.weight_records() == saved_weights
                assert store.rec_model.rec_vectors_count() == vector_count
                expect(page).to_have_url(re.compile(r'/taste#experiment$'))
                page.get_by_role('tab', name='Settings', exact=True).click()
                sections = page.get_by_role('tablist', name='Settings sections', exact=True)
                expect(sections.get_by_role('tab', name='Reset', exact=True)).to_have_count(0)
                expect(page.locator('#taste-settings-panel').get_by_role(
                    'button', name='Reset all settings', exact=True)).to_have_count(0)
                expect(page.locator('#param-breadth_bias')).to_have_value('0.5')
        evidence['reset_restore'] = {'saved_weight_count': len(saved_weights),
                                     'vector_count': vector_count, 'cancel_preserved_settings': True,
                                     'reset_to_defaults': True, 'restored_settings_and_preferences': True}
        Path(report_file('taste-experiment-recovery.json')).write_text(json.dumps(evidence, indent=2))
