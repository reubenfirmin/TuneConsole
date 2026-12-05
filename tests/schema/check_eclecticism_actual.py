"""Opt-in eclecticism checks on a private managed actual-library snapshot."""
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
from socket import socket
from time import time, perf_counter

import numpy as np
import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.library import eclecticism
from yt_playlist.rec import eclecticism as calculation, musical_profiles
from yt_playlist.repos.recording_library import ENRICHMENT_SQL
from yt_playlist.web.app import create_app


def test_eclecticism_evidence():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        store.conn.execute('PRAGMA query_only=ON')
        now = time()
        keys = {row['identity_key'] for row in store.history.listening_window_plays(now-365*86400, now)}
        keys.update(row[0] for row in store.conn.execute(
            "SELECT item_key FROM rec_feedback WHERE kind='like' AND artist_id IS NULL"))
        scoped = {row['identity_key'] for row in store.conn.execute(ENRICHMENT_SQL)}
        profiles = {}
        selected = sorted(keys & scoped)
        reference = sorted(scoped)
        for offset in range(0, len(reference), 512):
            profiles.update(store.musical_profiles.by_keys(reference[offset:offset+512]))
        dims, vibes, sources = Counter(), Counter(), Counter()
        examples = []
        for key, profile in profiles.items():
            known = [name for name in musical_profiles.DIMENSIONS
                     if musical_profiles.dimension(profile, name)[1] > 0 and
                     musical_profiles.independent(profile['dimensions'][name])]
            dims.update(known)
            fits = profile.get('vibes', {}).get('fits', {})
            sources.update(fit.get('source') for fit in fits.values())
            measured = {name: fit for name, fit in fits.items() if fit.get('source') == 'audio_measurement'}
            vibes.update(measured.keys())
            if known or measured:
                examples.append({'key': key, 'dimensions': {name: profile['dimensions'][name] for name in known},
                                 'measured_vibes': measured})
        report = {'interests': len(keys), 'scoped': len(selected), 'profiles': len(profiles),
                  'independent_dimensions': dict(dims), 'measured_vibes': dict(vibes),
                  'vibe_sources': dict(sources), 'examples': examples[:10]}
        metadata = store.listening_analytics.eclecticism_catalog()
        features = {key: calculation.sound(profile) for key, profile in profiles.items()}
        styles = defaultdict(list)
        for key in selected:
            sound = features.get(key, {})
            if 'intensity' in sound and metadata[key]['genre']:
                styles[metadata[key]['genre']].append(key)
        candidates = [sorted(group, key=lambda key: features[key]['intensity'][0])
                      for group in styles.values() if len(group) >= 3]
        assert candidates
        group = max(candidates, key=lambda group:
                    features[group[-1]]['intensity'][0]-features[group[0]]['intensity'][0])
        contrasting = [group[0], group[-1]]
        similar = min(zip(group, group[1:]), key=lambda pair:
                      features[pair[1]]['intensity'][0]-features[pair[0]]['intensity'][0])
        cases = {}
        for name, pair in (('contrasting_same_style', contrasting), ('similar_same_style', similar)):
            result = calculation.calculate(pair, {}, {key: row['genre'] for key, row in metadata.items()}, profiles)
            tracks = []
            for key in pair:
                row = store.conn.execute('SELECT effective_title title,effective_artist artist '
                                         'FROM recordings WHERE identity_key=?', (key,)).fetchone()
                tracks.append({'key': key, **dict(row), 'genre': metadata[key]['genre'],
                               'sound': features[key], 'profile': profiles[key]})
            cases[name] = {'tracks': tracks, 'axes': result['layers']['combined']['axes']}
        energy = lambda name: next(axis['value'] for axis in cases[name]['axes'] if axis['key'] == 'energy')
        assert energy('contrasting_same_style') > energy('similar_same_style')
        assert all(next(axis['value'] for axis in case['axes'] if axis['key'] == 'style') == 0
                   for case in cases.values())
        missing = next(key for key in selected if not features.get(key))
        unknown = calculation.calculate([*contrasting, missing], {}, {}, profiles)
        assert unknown['recordings'] == 3 and unknown['sound_recordings'] == 2 and unknown['estimated']
        cases['missing_sound'] = {'key': missing, 'axes': unknown['layers']['combined']['axes']}
        report_file('eclecticism-actual-contrasts.json').write_text(json.dumps(cases, indent=2))
        report_file('eclecticism-inputs.json').write_text(json.dumps(report, indent=2))
        print(json.dumps({key: value for key, value in report.items() if key != 'examples'}))
        assert profiles


def test_eclecticism_calculation():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        started = perf_counter()
        result = eclecticism.read(store, time())
        result['seconds'] = perf_counter()-started
        report_file('eclecticism-reading.json').write_text(json.dumps(result, indent=2))
        print(json.dumps(result))
        assert result['score'] is not None and 0 <= result['score'] <= 100
        assert result['listening']['qualified_plays'] > 0
        assert result['sound_recordings'] > 0
        assert len(result['layers']['combined']['axes']) == 6
        axes = [axis for axis in result['layers']['combined']['axes'] if axis['value'] is not None]
        assert result['score'] == pytest.approx(sum(axis['value']*axis['coverage'] for axis in axes)/sum(axis['coverage'] for axis in axes))


def test_eclecticism_energy_evidence():
    """Retain the actual interest weights, sound provenance and contrasting songs."""
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        store.conn.execute('PRAGMA query_only=ON')
        now = time()
        likes = store.listening_analytics.eclecticism_likes(now)
        plays = store.history.listening_window_plays(now-calculation.YEAR_S, now)
        metadata = store.listening_analytics.eclecticism_catalog()
        listening, evidence = calculation.listening_weights(
            plays, store.listening_analytics.eclecticism_player(now-calculation.YEAR_S-5, now), now,
            zone=store.settings.get_setting('listening_timezone'),
            durations={key: row['duration'] for key, row in metadata.items()})
        profiles = {}
        selected = list(metadata)
        for offset in range(0, len(selected), 512):
            profiles.update(store.musical_profiles.by_keys(selected[offset:offset+512]))
        features = {key: calculation.sound(profile) for key, profile in profiles.items()}
        weights = calculation.interests(likes, listening)
        names = next(names for key, _, names in calculation.AXES if key == 'energy')
        rows = []
        for key, weight in weights.items():
            identity = store.conn.execute('SELECT id,effective_title title,effective_artist artist '
                                          'FROM recordings WHERE identity_key=?', (key,)).fetchone()
            rows.append({'key': key, **(dict(identity) if identity else {}),
                         'weight': weight, 'liked': key in likes, 'listening': listening.get(key, 0),
                         'genre': metadata.get(key, {}).get('genre'),
                         'sound': features.get(key, {}), 'profile': profiles.get(key, {})})
        origins = Counter()
        for row in rows:
            detail = row['profile'].get('dimensions', {}).get('intensity', {})
            origins['independent_profile' if calculation.sound({'dimensions': {'intensity': detail}})
                    else 'specialist' if 'audio_intensity' in row['sound'] else 'unknown'] += 1
        layers = {}
        for layer, raw in (('combined', weights), ('likes', dict.fromkeys(likes, 1)), ('listening', listening)):
            normalized = calculation.normalized(raw)
            summary = calculation.fingerprint(normalized, {}, features)['axes'][2]
            dimensions = {}
            for name in names:
                known = [row for row in rows if name in row['sound'] and row['key'] in normalized]
                mass = sum(normalized[row['key']] for row in known)
                bins = [sum(normalized[row['key']] for row in known
                            if min(4, int(5*row['sound'][name][0])) == index) for index in range(5)]
                dimensions[name] = {'known': len(known), 'interest_mass': mass, 'bins': bins,
                                    'quantiles': np.quantile([row['sound'][name][0] for row in known],
                                                             [0, .1, .25, .5, .75, .9, 1]).tolist() if known else [],
                                    'axis_alone': calculation.fingerprint(normalized, {},
                                        {key: {name: sound[name]} for key, sound in features.items() if name in sound})['axes'][2]}
            # Independent CDF integration: E|X-Y| = 2 integral F(t)(1-F(t)) dt.
            # This does not use the production sorted-pair formula.
            name = 'audio_intensity'
            reference_mass = Counter()
            for sound in features.values():
                if name in sound:
                    value, support = sound[name]
                    reference_mass[value] += support
            total_reference = sum(reference_mass.values())
            ranks, before = {}, 0.
            for value, support in sorted(reference_mass.items()):
                ranks[value] = (before+support/2)/total_reference
                before += support
            low, high = min(ranks.values()), max(ranks.values())
            interest_mass = Counter()
            for key, weight in normalized.items():
                if name in features.get(key, {}):
                    value, support = features[key][name]
                    interest_mass[(ranks[value]-low)/(high-low)] += weight*support
            total_interest = sum(interest_mass.values())
            cumulative = expected = 0.
            ordered = sorted(interest_mass)
            for left, right in zip(ordered, ordered[1:]):
                cumulative += interest_mass[left]/total_interest
                expected += 400*(right-left)*cumulative*(1-cumulative)
            assert dimensions[name]['axis_alone']['value'] == pytest.approx(expected)
            layers[layer] = {'energy': summary, 'dimensions': dimensions}
        intensity = sorted((row for row in rows if 'intensity' in row['sound']),
                           key=lambda row: row['sound']['intensity'][0])
        assert intensity and intensity[-1]['sound']['intensity'][0] > intensity[0]['sound']['intensity'][0]
        named = [row for row in rows if row.get('id') in (18681, 650, 6564, 1314, 263, 732, 18347)]
        contrast = [row for row in named if row.get('id') in (18681, 650)]
        assert len(contrast) == 2 and all(row['liked'] and row['listening'] > 0 for row in contrast)
        pair = calculation.fingerprint(dict.fromkeys((row['key'] for row in contrast), 1), {}, features)
        assert pair['axes'][2]['value'] > layers['combined']['energy']['value']
        report = {'at': now, 'likes': len(likes), 'listening': evidence, 'interests': len(weights),
                  'reference_recordings': len(metadata),
                  'intensity_origins': dict(origins), 'named_interests': named, 'balanced_contrast': pair,
                  'layers': layers, 'low_intensity': intensity[:8], 'high_intensity': intensity[-8:],
                  'heaviest_interests': sorted(rows, key=lambda row: row['weight'], reverse=True)[:20]}
        report_file('eclecticism-energy-evidence.json').write_text(json.dumps(report, indent=2))
        report_file('eclecticism-interest-inputs.json').write_text(json.dumps(rows, indent=2))
        report_file('eclecticism-reference.json').write_text(json.dumps({
            'genres': {key: row['genre'] for key, row in metadata.items()}, 'features': features}, indent=2))
        print(json.dumps({key: value for key, value in report.items()
                          if key not in ('low_intensity', 'high_intensity', 'heaviest_interests', 'named_interests')}))


@pytest.mark.browser
def test_eclecticism_actual_page(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time()
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, lambda: {}, background_work=False, now_fn=lambda: now)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 900})
                page.goto(f'http://127.0.0.1:{port}/playlists')
                page.get_by_role('button', name='Tools', exact=True).click()
                link = page.get_by_role('link', name='Taste model', exact=True)
                expect(link).to_be_visible()
                expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
                page.screenshot(path=report_file('eclecticism-tools-navigation.png'), full_page=True)
                link.click()
                page.get_by_role('tab', name='Taste profile', exact=True).click()
                section = page.locator('.taste-eclecticism')
                expect(section.locator('.taste-eclecticism-score strong')).to_be_visible(timeout=90000)
                data = json.loads(section.locator('[data-eclecticism]').text_content())
                assert data['score'] is not None and data['listening']['qualified_plays'] > 0
                axes = [axis for axis in data['layers']['combined']['axes'] if axis['value'] is not None]
                assert data['score'] == pytest.approx(sum(axis['value']*axis['coverage'] for axis in axes)/sum(axis['coverage'] for axis in axes))
                headline = section.locator('.taste-eclecticism-score').inner_text()
                page.screenshot(path=report_file('eclecticism-initial-1440.png'))
                combined = section.locator('.taste-eclecticism-shape').get_attribute('d')
                expect(section.locator('.taste-eclecticism-axis')).to_have_count(6)
                expect(section.locator('svg title, [title]')).to_have_count(0)
                expect(section).not_to_contain_text('Each spoke shows variety within that dimension.')
                expect(section).not_to_contain_text('Higher scores mean your interests')
                expect(section).not_to_contain_text('Current likes and continued listening in the past year carry equal weight.')
                expect(section).not_to_contain_text('Missing details stay unknown.')
                expect(section).not_to_contain_text('A wider shape means a wider musical range.')
                section.evaluate("el => el.scrollIntoView({block: 'end', behavior: 'instant'})")
                assert section.bounding_box()['y'] + section.bounding_box()['height'] <= 901
                page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
                energy = section.locator('.taste-eclecticism-axis').nth(2)
                energy.hover()
                tip = page.locator('.viz-tip.on')
                expect(tip).to_contain_text('Energy & density')
                expect(tip).to_contain_text(str(round(data['layers']['combined']['axes'][2]['value'])) + ' / 100')
                page.screenshot(path=report_file('eclecticism-pointer-popover.png'))
                section.locator('.taste-eclecticism-axis').nth(3).focus()
                expect(tip).to_contain_text('Mood')
                page.screenshot(path=report_file('eclecticism-keyboard-popover.png'))
                for layer in ('Likes', 'Listening', 'Combined'):
                    section.get_by_role('button', name=layer, exact=True).click()
                    expect(section.get_by_role('button', name=layer, exact=True)).to_have_attribute('aria-pressed', 'true')
                    expect(page.locator('.viz-tip.on')).to_have_count(0)
                    assert section.locator('.taste-eclecticism-score').inner_text() == headline
                    if layer != 'Combined':
                        expect(section.locator('.taste-eclecticism-shape')).not_to_have_attribute('d', combined)
                    section.screenshot(path=report_file(f'eclecticism-{layer.lower()}-1440.png'))
                for width, height in ((1024, 768), (1280, 720), (1920, 1080)):
                    page.set_viewport_size({'width': width, 'height': height})
                    section.evaluate("el => el.scrollIntoView({block: 'end', behavior: 'instant'})")
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    assert section.bounding_box()['y'] + section.bounding_box()['height'] <= height + 1
                    section.screenshot(path=report_file(f'eclecticism-combined-{width}.png'))
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.screenshot(path=report_file('taste-profile-with-eclecticism.png'), full_page=True)
                assert errors == []
                report_file('eclecticism-rendered.json').write_text(json.dumps(data, indent=2))
                source = Path(__file__).parents[2] / 'src/yt_playlist/web/static/taste-eclecticism.js'
                assert page.request.get(f'http://127.0.0.1:{port}/static/taste-eclecticism.js').text() == source.read_text()
                report_file('eclecticism-runtime.json').write_text(json.dumps({
                    'entry': '/playlists > Tools > Taste model > Taste profile',
                    'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                    'browser_version': page.context.browser.version,
                    'errors': errors,
                    'headline': headline,
                    'script_matches_source': True,
                }, indent=2))
                page.goto(f'http://127.0.0.1:{port}/model-admin#eclecticism')
                definition = page.get_by_role('dialog', name='Eclecticism', exact=True)
                expect(definition).to_be_visible()
                expect(definition).to_contain_text('An audible counter sets the total heard')
                expect(definition).to_contain_text('matched progress retains its allocation across local days')
                expect(definition).to_contain_text('maximum attainable expected distance')
                expect(definition).to_contain_text('independently of their interest weights')
                page.screenshot(path=report_file('eclecticism-model-daily-allocation.png'))
