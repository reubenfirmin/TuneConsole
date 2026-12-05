"""Model health diagnostics, automatic selection and recovery controls."""
import json
from pathlib import Path
import re
from unittest.mock import Mock
from urllib.parse import urlsplit

import numpy as np
import pytest
from playwright.sync_api import expect

from tests.audio_model_support import save_measured_vibe
from yt_playlist.core.audio_vibe_contract import fit_family_prefix
from yt_playlist.repos import vibe_versions
from yt_playlist.rec import autotune_run, eval_recs, scorecard, vibe_score_versions


@pytest.mark.parametrize('width', [1440])
def test_taste_health_and_history_show_daily_selection_without_retired_trials(
        live_app, store, page, width):
    setup = {'method': 'svd', 'dim': 48}
    result = {'kind': 'daily', 'ran_at': 0, 'status': 'retained', 'phase': 'complete',
              'previous': setup, 'selected': setup, 'grid': [],
              'baseline': {'trials': 60, 'windows': 1, 'active_days': 8}, 'evidence_end': 0}
    daily = store.model_selection.start_selection(0, result)
    page.set_viewport_size({'width': width, 'height': 1000})
    page.goto(live_app + '/taste#health')
    expect(page.get_by_role('heading', name='Latest 30-day comparison')).to_be_visible()
    expect(page.get_by_role('heading', name='Vibe fit', exact=True)).to_have_count(0)
    expect(page.get_by_role('table', name='Observed choices and listening by format and setup')).to_have_count(0)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.get_by_role('button', name='Pause automatic selection', exact=True).click()
    expect(page.get_by_role('button', name='Resume automatic selection', exact=True)).to_be_visible()
    page.get_by_role('button', name='Resume automatic selection', exact=True).click()
    expect(page.get_by_role('button', name='Pause automatic selection', exact=True)).to_be_visible()
    page.get_by_role('link', name='History and test details', exact=True).click()
    expect(page.locator(f'#selection-run-{daily}')).to_contain_text('60 comparable first-play tracks across 8 active days')
    expect(page.locator('section[id^="selection-run-"]')).to_have_count(1)
    expect(page.get_by_role('table', name='Listening outcomes by format', exact=True)).to_have_count(0)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_vibes_tab_counts_fits_within_score_coverage_and_playback(
        store, monkeypatch, page, request):
    recordings = {}
    for name in ('sampled', 'reference', 'predicted', 'neutral', 'unscored', 'cached'):
        entry = store.tracks.upsert_track(name, name, 'Artist', library=name != 'cached')
        recordings[name] = store.tracks.catalog_subject(entry)['recording_id']
    with store.conn as conn:
        policy = vibe_versions.intern(conn, 'prediction-current')
        save_measured_vibe(conn, recordings['sampled'], 'relax', .60, 'sample-current')
        save_measured_vibe(conn, recordings['reference'], 'relax', .49, 'sample-current')
        for name, vibe, score in (
                ('predicted', 'relax', .60),
                ('neutral', 'relax', .5),
                ('cached', 'relax', .99),
                ('predicted', 'release', .4)):
            recording = recordings[name]
            prediction = conn.execute(
                "INSERT INTO predictions(recording_id,vibe,score,support,kind,lineage_complete,policy_version_id) "
                "VALUES (?,?,?,.5,'artist',0,?)", (recording, vibe, score, policy)).lastrowid
            conn.execute("INSERT INTO vibe_recording_fits(recording_id,vibe,score,support,source,"
                         "prediction_id,inputs_version) VALUES (?,?,?,.5,'artist',?,'prediction-current')",
                         (recording, vibe, score, prediction))
        for name, variance in [('predicted', .05), ('neutral', .25), ('cached', .01)]:
            conn.execute("UPDATE recording_vibes SET variance=? WHERE recording_id=? AND vibe='relax'",
                         (variance, recordings[name]))
    account = store.accounts.upsert_account('main', None, True)
    for name, at in (('sampled', 100), ('unscored', 200)):
        store.history.record_play_event(account, store.tracks.identity_key_for_video(name), name, at,
                                        source_timezone='UTC')

    coverage = Mock(wraps=store.vibe_predictions.training_coverage)
    monkeypatch.setattr(store.vibe_predictions, 'training_coverage', coverage)
    live_app = request.getfixturevalue('live_app')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/taste#health')
    expect(page.get_by_role('heading', name='How your model is doing')).to_be_visible()
    coverage.assert_not_called()

    page.get_by_role('tab', name='Vibes', exact=True).click()
    panel = page.get_by_role('tabpanel', name='Vibes', exact=True)
    expect(panel.locator('.taste-vibe-card').get_by_role('heading', level=3)).to_have_text(
        ['Relax', 'Focus', 'Cruise', 'Energize', 'Lift my mood', 'Let off steam'])
    relax = panel.get_by_role('article', name='Relax')
    expect(panel.get_by_text('Matches at', exact=False)).to_have_count(0)
    expect(panel.get_by_text('Update pending', exact=True)).to_have_count(0)
    expect(panel.get_by_text('songs in Library and Discovery.', exact=False)).to_have_count(0)
    expect(panel.get_by_text('A song fits when its score falls', exact=False)).to_have_count(0)
    expect(panel.get_by_text('Audio scores take precedence over estimates.', exact=False)).to_have_count(0)
    expect(panel.get_by_text('Songs scored', exact=True)).to_have_count(0)
    expect(relax.locator('.taste-vibe-counts dd')).to_have_text(['1 of 2', '1 of 2', '50.0%'])
    expect(relax.locator('.taste-vibe-distribution')).to_have_count(3)
    expect(relax.locator('.taste-vibe-distribution-sample figcaption')).to_have_text('Measured from audio')
    expect(relax.locator('.taste-vibe-distribution-predicted figcaption')).to_have_text('Estimated')
    expect(relax.locator('.taste-vibe-distribution-sample desc')).to_contain_text(
        '0, 0, 0, 0, 1, 0, 1, 0, 0, 0 songs')
    expect(relax.locator('.taste-vibe-distribution-predicted desc')).to_contain_text(
        '0, 0, 0, 0, 0, 1, 1, 0, 0, 0 songs')
    expect(relax.locator('.taste-vibe-distribution-confidence figcaption')).to_have_text('Confidence')
    expect(relax.locator('.taste-vibe-distribution-confidence desc')).to_contain_text(
        '1, 0, 0, 0, 1, 0, 0, 0, 0, 0 songs')
    expect(relax.locator('.taste-vibe-distribution-confidence svg text').last).to_have_text('Confidence (%)')
    expect(relax.locator('.taste-vibe-distribution-sample svg text')).to_contain_text(['Songs', '1', '0', '0', '50', '100', 'Score (%)'])
    expect(relax.locator('.taste-vibe-distribution-scale')).to_have_count(0)
    sample_axis = relax.locator('.taste-vibe-distribution-sample .taste-vibe-distribution-axis')
    predicted_axis = relax.locator('.taste-vibe-distribution-predicted .taste-vibe-distribution-axis')
    def assert_distribution_layout():
        sample = relax.locator('.taste-vibe-distribution-sample').bounding_box()
        predicted = relax.locator('.taste-vibe-distribution-predicted').bounding_box()
        confidence = relax.locator('.taste-vibe-distribution-confidence').bounding_box()
        assert abs(sample_axis.bounding_box()['x'] - predicted_axis.bounding_box()['x']) < 2
        for style, bounds in (('sample', sample), ('predicted', predicted), ('confidence', confidence)):
            plot = relax.locator(f'.taste-vibe-distribution-{style} .taste-vibe-distribution-plot').bounding_box()
            assert abs(plot['x'] + plot['width'] - (bounds['x'] + bounds['width'] - 18)) < 1
        assert sample['y'] + sample['height'] < predicted['y']
        assert abs(predicted['y'] - confidence['y']) < 2
        assert predicted['x'] + predicted['width'] < confidence['x']
        assert predicted['width'] < sample['width'] * .5
        expect(relax.locator('.taste-vibe-distribution figcaption span')).to_have_count(0)
    assert_distribution_layout()
    release = panel.get_by_role('article', name='Let off steam')
    expect(release.locator('.taste-vibe-counts dd')).to_have_text(['— of 0', '— of 1', '—'])
    expect(release.locator('.taste-vibe-distribution-sample')).to_contain_text('No audio measurements yet.')
    expect(release.locator('.taste-vibe-distribution-predicted figcaption')).to_have_text('Estimated')
    focus = panel.get_by_role('article', name='Focus')
    expect(focus.locator('.taste-vibe-distribution-predicted')).to_contain_text('No estimates yet.')
    expect(focus.locator('.taste-vibe-distribution-confidence')).to_contain_text('No estimates yet.')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'taste-vibes-1440.png'), full_page=True)
    expect(page.get_by_role('tab', name='Vibes', exact=True)).to_have_attribute('aria-selected', 'true')
    coverage.assert_called_once_with()
    page.set_viewport_size({'width': 1024, 'height': 900})
    page.reload()
    expect(panel.get_by_role('heading', name='Vibe fit', exact=True)).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert_distribution_layout()
    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'taste-vibes-1024.png'), full_page=True)


def test_vibes_tab_serves_stored_scores_without_version_refresh(store, live_app, page, request):
    recordings = {}
    for name in ('low', 'high', 'estimated'):
        entry = store.tracks.upsert_track(name, name, 'Artist', library=True)
        recordings[name] = store.tracks.catalog_subject(entry)['recording_id']
    previous = fit_family_prefix() + 'previous-profile/previous-audio-model'
    with store.conn as conn:
        save_measured_vibe(conn, recordings['low'], 'relax', .5, previous)
        save_measured_vibe(conn, recordings['high'], 'relax', .8, previous)
        policy = vibe_versions.intern(conn, previous)
        prediction = conn.execute(
            "INSERT INTO predictions(recording_id,vibe,score,support,kind,lineage_complete,policy_version_id) "
            "VALUES (?,'relax',.7,.5,'artist',0,?)", (recordings['estimated'], policy)).lastrowid
        conn.execute("INSERT INTO vibe_recording_fits(recording_id,vibe,score,support,source,"
                     "prediction_id,inputs_version) VALUES (?,'relax',.7,.5,'artist',?,?)",
                     (recordings['estimated'], prediction, previous))
    account = store.accounts.upsert_account('main', None, True)
    store.history.record_play_event(account, store.tracks.identity_key_for_video('high'), 'high', 100,
                                    source_timezone='UTC')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/taste#vibes')
    panel = page.locator('.taste-vibes')
    expect(panel.get_by_text('Vibe scores are updating.', exact=False)).to_have_count(0)
    expect(panel).not_to_have_attribute('hx-get', '/taste/vibe-fit')
    relax = panel.get_by_role('article', name='Relax')
    expect(relax.locator('.taste-vibe-counts dd')).to_have_text(['1 of 2', '1 of 1', '100.0%'])
    expect(relax.locator('.taste-vibe-distribution-sample desc')).to_contain_text(
        '0, 0, 0, 0, 0, 1, 0, 0, 1, 0 songs')
    expect(relax.locator('.taste-vibe-distribution-predicted desc')).to_contain_text(
        '0, 0, 0, 0, 0, 0, 0, 1, 0, 0 songs')
    confidence = relax.locator('.taste-vibe-distribution-confidence')
    expect(confidence.locator('p')).to_have_text('Confidence is not available for these estimates yet.')
    expect(confidence.locator('svg')).to_have_count(0)
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'taste-vibes-stored.png'), full_page=True)
    with store.conn as conn:
        for name, score in (('low', .5), ('high', .8)):
            save_measured_vibe(conn, recordings[name], 'relax', score, vibe_score_versions.measurement_version())
        conn.execute('DELETE FROM recording_vibes WHERE recording_id=?', (recordings['estimated'],))
    page.reload()
    panel = page.locator('.taste-vibes')
    expect(panel).not_to_have_attribute('hx-get', '/taste/vibe-fit')
    expect(panel.get_by_role('article', name='Relax').locator('.taste-vibe-counts dd')).to_have_text(
        ['1 of 2', '0 of 0', '100.0%'])
    expect(panel.get_by_role('article', name='Relax').locator('.taste-vibe-distribution-confidence p')).to_have_text(
        'No estimates yet.')


def test_vibe_accuracy_shows_error_change_coverage_and_gaps(store, page, request):
    store.vibe_models.accuracy.write('relax', {
        'prediction_checks': {str(i): {'at': 1700000000 + (i // 9) * 7 * 86400,
                                       'earlier': 0., 'earlier_error': (i % 6) * 8,
                                       'prediction': .08 if i % 6 else 0., 'measured': (i % 6) * .08,
                                       'error': max(0, (i % 6) * 8 - 8)}
                   for i in range(36)} | {'single': {'at': 1700000000 + 3 * 7 * 86400,
                                                    'prediction': .2, 'measured': .4, 'error': 20}},
        'prediction_eligible': {**{str(i): {'at': 1700000000 + (i // 9) * 7 * 86400,
                                            'forecast': True}
                        for i in range(36)},
                     'missing-none-a': {'at': 1700000000 + 3 * 7 * 86400, 'forecast': False},
                     'missing-none-b': {'at': 1700000000 + 3 * 7 * 86400, 'forecast': False}},
    })
    store.vibe_models.accuracy.write('concentrate', {
        'prediction_checks': {}, 'prediction_eligible': {'unpredicted': {'at': 1700000000, 'forecast': False}},
    })
    live_app = request.getfixturevalue('live_app')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/taste#vibes')
    chart = page.get_by_role('region', name='Vibe prediction error')
    expect(chart.locator('p')).to_have_count(1)
    expect(chart.locator('button, select, input, details')).to_have_count(0)
    plots = chart.get_by_label('Vibe predictions checked against audio', exact=True)
    expect(plots.locator('.taste-vibe-error-panel')).to_have_count(6)
    relax = plots.locator('.taste-vibe-error-day[data-vibe="relax"]')
    first = relax.first
    expect(relax.first).to_have_attribute('data-date', '2023-12-04')
    expect(relax.last).to_have_attribute('data-date', '2023-11-13')
    expect(chart.get_by_label('Relax prediction coverage', exact=True)).to_contain_text('36 of 39 songs compared')
    dates = chart.get_by_label('Relax prediction coverage', exact=True).locator('figcaption')
    expect(dates.locator('time')).to_have_text(['Dec 04–10', 'Nov 13–19'])
    expect(dates).not_to_contain_text('songs')
    coverage = chart.get_by_label('Relax prediction coverage', exact=True).locator('.taste-vibe-error-coverage').first
    expect(coverage).to_have_attribute(
        'aria-label', 'Dec 04–10: 9 of 12 songs compared; 1 with one prior prediction; 2 without a prior prediction')
    expect(first.locator('[data-prediction="earlier"]')).to_have_attribute(
        'aria-label', 'Dec 04–10: earlier predictions for 9 songs; average difference 24.0 percentage points')
    expect(first.locator('[data-prediction="latest"]')).to_have_attribute(
        'aria-label', 'Dec 04–10: latest predictions for 9 songs; average difference 16.9 percentage points')
    for prediction, counts in (('earlier', [1, 1, 1, 2, 4, 0]), ('latest', [2, 1, 2, 2, 2, 0])):
        assert first.locator(f'[data-prediction="{prediction}"] i').evaluate_all(
            '(bins) => bins.map(bin => Number(bin.dataset.count))') == counts
    assert float(coverage.locator('.single').evaluate('(bar) => bar.style.height').removesuffix('%')) == pytest.approx(100 / 12)
    expect(relax).to_have_count(4)
    expect(relax.locator('.taste-vibe-error-histogram')).to_have_count(8)
    expect(relax.locator('.taste-vibe-error-bin')).to_have_count(48)
    expect(chart.get_by_text('Earlier release checks', exact=True)).to_have_count(0)
    expect(chart.locator('.taste-vibe-error-scale')).to_contain_text('Difference · percentage points')
    focus = chart.get_by_label('Focus prediction coverage', exact=True)
    expect(focus).to_contain_text('0 of 1 songs compared')
    expect(focus.locator('.taste-vibe-error-coverage')).to_have_attribute(
        'aria-label', 'Nov 13–19: 0 of 1 songs compared; 0 with one prior prediction; 1 without a prior prediction')
    focus_plots = chart.get_by_label('Focus prediction checks', exact=True)
    expect(focus_plots.get_by_text('No songs with two prior predictions', exact=True)).to_be_visible()
    expect(focus_plots.locator('.taste-vibe-error-histogram')).to_have_count(0)
    expect(chart.get_by_label('Energize prediction checks', exact=True)).to_contain_text('No first audio scores yet')
    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    chart.screenshot(path=str(Path(request.config.getoption('output')) / 'taste-vibe-accuracy.png'))
    page.set_viewport_size({'width': 1024, 'height': 900})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    chart.screenshot(path=str(Path(request.config.getoption('output')) / 'taste-vibes-trend-1024.png'))


@pytest.mark.parametrize('width', [1440, 1024])
def test_vibe_accuracy_keeps_realistic_saved_history_visible(store, page, request, width):
    first_at = 1794370000
    # A sparse history spanning several months should use monthly bars rather
    # than 28 thin weekly groups, retaining earlier/latest comparisons.
    for vibe in ('relax', 'concentrate', 'cruise', 'energize', 'uplift', 'release'):
        checks, eligible = {}, {}
        for day in range(28):
            at = first_at + day * 7 * 86400
            for index in range(0 if day % 5 == 0 else day % 7 + 1):
                key = f'{day}-{index}'
                error = (index * 7 + day) % 75
                checks[key] = {'at': at, 'earlier': 0., 'earlier_error': error,
                               'prediction': min(error / 100, .1),
                               'measured': error / 100, 'error': max(0, error - 10)}
                eligible[key] = {'at': at, 'forecast': True}
            eligible[f'{day}-missing'] = {'at': at, 'forecast': False}
            if day % 2:
                checks[f'{day}-single'] = {'at': at, 'prediction': .2, 'measured': .4, 'error': 20}
        store.vibe_models.accuracy.write(vibe, {
            'prediction_checks': checks, 'prediction_eligible': eligible,
        })
    live_app = request.getfixturevalue('live_app')
    page.set_viewport_size({'width': width, 'height': 1000})
    page.goto(live_app + '/taste#vibes')
    chart = page.get_by_role('region', name='Vibe prediction error')
    assert store.vibe_models.accuracy.read('relax')['prediction_checks']['1-0']['earlier_error'] == 1
    expect(chart.get_by_text('Earlier release checks', exact=True)).to_have_count(0)
    expect(chart).to_contain_text('by month')
    from yt_playlist.rec import vibe_accuracy
    history = vibe_accuracy.history(store.vibe_models.accuracy, 'relax')
    assert history['unit'] == 'month'
    expect(chart.locator('.taste-vibe-error-coverage')).to_have_count(len(history['periods']) * 6)
    expect(chart.locator('.taste-vibe-error-day')).to_have_count(
        sum(bool(period['count']) for period in history['periods']) * 6)
    for day in chart.locator('.taste-vibe-error-day').all():
        totals = []
        for histogram in day.locator('.taste-vibe-error-histogram').all():
            counts = histogram.locator('.taste-vibe-error-bin').evaluate_all(
                '(bins) => bins.map(bin => Number(bin.dataset.count))')
            assert len(counts) == 6 and sum(counts) > 0
            totals.append(sum(counts))
        assert len(totals) == 2 and totals[0] == totals[1]
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    capture_style = '.setup-status, .topbar { visibility: hidden !important; }'
    chart.screenshot(path=str(Path(request.config.getoption('output')) / f'taste-vibe-accuracy-dense-{width}.png'),
                     style=capture_style)
    page.locator('#taste-vibe-accuracy').screenshot(
        path=str(Path(request.config.getoption('output')) / f'taste-vibe-accuracy-full-{width}.png'),
        style=capture_style)


def test_vibe_accuracy_without_audio_does_not_imply_missing_predictions(store, page, request):
    live_app = request.getfixturevalue('live_app')
    page.goto(live_app + '/taste#vibes')
    chart = page.get_by_role('region', name='Vibe prediction error')
    expect(chart.get_by_text('No first audio scores yet', exact=True)).to_have_count(12)
    expect(chart.locator('.taste-vibe-error-day')).to_have_count(0)
    expect(chart.locator('.taste-vibe-error-histogram')).to_have_count(0)
    expect(chart.locator('.taste-vibe-error-coverage')).to_have_count(0)


@pytest.fixture
def health_live_app(request, store, monkeypatch):
    counts = Mock(return_value={"play": 38, "like": 8, "slider": 3})
    monkeypatch.setattr(store.rec_signals, "graduation_log_counts", counts)
    return request.getfixturevalue('live_app'), counts


@pytest.mark.parametrize("width", [1440])
def test_model_health_groups_results_and_explains_tuning(health_live_app, store, page, monkeypatch, width, tmp_path, request):
    live_app, counts = health_live_app
    iid = store.accounts.get_accounts()[0].id
    tracks, vectors = [], []
    for i in range(24):
        tid = store.tracks.upsert_track(f"health-{i}", f"Track {i}", f"Artist {i % 4}", "Album", None)
        tracks.append(tid)
        store.tracks.set_track_genre(tid, "Jazz" if i % 2 else "Techno")
        vectors.append((f"track {i}|artist {i % 4}", np.eye(4, dtype=np.float32)[i % 4].tobytes()))
    store.tracks.upsert_track("health-singleton", "Unlinked song", "Unshared artist", None, None)
    store.playlists.set_playlist_tracks(store.playlists.upsert_playlist(iid, "health-mix", "Weekend mix", 24, "health", 0), tracks)
    store.rec_model.replace_rec_vectors(vectors)
    store.settings.set_setting("rec_dim", "4")
    store.settings.set_setting("rec_embed_method", "svd")
    store.history.record_history_plays(iid, 0, [key for key, _ in vectors], source_timezone="UTC")
    monkeypatch.setattr(eval_recs, "recall_at_k", lambda *args, **kwargs:
                        {"recall_at_k": .68, "k": 20, "trials": 42, "lift": 2.4})
    monkeypatch.setattr(eval_recs, "rolling_temporal_recall", lambda *args, **kwargs:
                        {"recall": .34, "k": 20, "trials": 120, "viable_windows": 2,
                         "requested_windows": 3, "generated_excluded": 8})
    monkeypatch.setattr(eval_recs, "projection_recall", lambda *args, **kwargs:
                        {"recall": .52, "k": 20, "trials": 80, "breakdown": {"by_coverage": {
                            "genre": {"recall": .40, "trials": 40},
                            "genre+year+audio": {"recall": .64, "trials": 40}}}})
    monkeypatch.setattr(scorecard, "recommendation_scorecard", lambda *args, **kwargs:
                        {"impressions": 80, "played": 16, "acceptance_rate": .20,
                         "organic": 10, "generated": 8, "powered": False, "min_impressions": 100,
                         "open": 8, "start": 10, "save": 4, "promotion": 1, "conversion": 2,
                         "cold_impressions": 8, "unique_artists": 12, "unique_genres": 3,
                         "by_ownership": {"cold": {"played": 2, "impressions": 8, "powered": False}},
                         "by_metadata": {"genre": {"missing": {"played": 1, "impressions": 5,
                                                                  "powered": False}}}})
    store.settings.set_setting(autotune_run.RESULT_SETTING, json.dumps({
        "ran_at": 1_792_512_000,
        "winner": {"method": "svd", "dim": 64, "recall": .34},
        "previous": {"method": "svd", "dim": 48, "recall": .29},
        "grid": [{"method": "svd", "dim": 64, "recall": .34},
                 {"method": "svd", "dim": 48, "recall": .29},
                 {"method": "item2vec", "dim": 64, "recall": 0, "failed": True}],
        "metric": "causal_temporal_recall", "in_sample": False,
        "recs": {"compared": 15,
                 "added": [{"title": "A new track with an extended title", "artist": "New artist"}],
                 "dropped": [{"title": "A previous suggestion", "artist": "Another artist"}]}}))
    run = {"ran_at": 1_792_512_000, "status": "applied", "reason": "Improved predictions across multiple test periods.",
           "previous": {"method": "svd", "dim": 48}, "selected": {"method": "svd", "dim": 64},
           "comparison": {"eligible": True, "trials": 120, "windows": 3, "previous_score": .29, "score": .34},
           "grid": [{"method": "svd", "dim": 64, "eligible": True, "score": .34, "reason": "Clear improvement"},
                    {"method": "item2vec", "dim": 64, "eligible": False, "reason": "Incomplete test coverage"}],
           "followup": {"trials": 80, "previous_hits": 20, "selected_hits": 28, "previous_score": .25, "score": .35,
                        "forecasts": 3, "updated_at": 1_792_512_000 + 7 * 86400,
                        "points": [{"at": 1_792_512_000 + 2 * 86400, "trials": 20, "previous_score": .3, "score": .4},
                                   {"at": 1_792_512_000 + 7 * 86400, "trials": 80, "previous_score": .25, "score": .35}]}}
    run_id = store.model_selection.start_selection(run["ran_at"], run)
    store.settings.set_setting("rec_selection_active_run", str(run_id))
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    from yt_playlist.rec import model_health
    assert model_health.prepare(store, 1_792_512_000) is not None
    page.set_viewport_size({"width": width, "height": 1000})
    page.goto(live_app + "/taste#health")
    health = page.locator("#taste-health-panel")
    expect(health.get_by_role("heading", name="How your model is doing", exact=True)).to_be_visible()
    facts = health.locator(".model-health-facts")
    expect(facts.locator("strong").nth(0)).to_have_text("24")
    expect(facts.get_by_text("of 25 Library recordings. 1 is not yet placed in the song similarity map.")).to_be_visible()
    expect(facts.locator("strong").nth(1)).to_have_text("Shared song patterns")
    expect(facts.locator("strong").nth(2)).to_have_text("4 numbers per song")
    expect(health.locator(".model-health-gap")).to_contain_text("1 qualifies as a song but does not yet have a usable link")
    expect(facts.locator("xpath=ancestor::details")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    facts.screenshot(path=str(tmp_path / f"model-health-kpis-{width}.png"))
    health.locator("#model-health-checks").evaluate("el => el.scrollIntoView({block: 'start'})")
    for heading in ("How well it predicts", "What happens when you listen", "Automatic model selection"):
        expect(health.get_by_role("heading", name=heading, exact=True)).to_be_visible()
    expect(health.locator(".model-health-tests .model-health-reading")).to_have_text(["34%", "68%", "52%"])
    expect(health.get_by_text("Early result:", exact=False)).to_be_visible()
    expect(health.get_by_text("Saved slider settings", exact=True)).to_be_visible()
    counts.assert_called_with()
    results = health.get_by_role("table", name="Model prediction comparison", exact=True)
    expect(results.get_by_role("row", name="Difference", exact=False)).to_contain_text("+5.0 pts")
    expect(results.get_by_role("row", name="Difference", exact=False)).to_contain_text("+10.0 pts")
    expect(health.locator(".selection-chart")).to_be_visible()
    expect(health.locator("#autotune-status details")).to_have_count(0)
    health.get_by_text("Results by available track details", exact=True).click()
    expect(health.get_by_text("Genre, year, audio", exact=True)).to_be_visible()
    health.locator(".model-health-tuning").screenshot(path=str(tmp_path / f"model-selection-{width}.png"))
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(Path(request.config.getoption('output')) / f"taste-health-{width}.png"), full_page=True)
    expect(health.get_by_role("heading", name="Recent sound", exact=True)).to_have_count(0)
    expect(health.get_by_role("heading", name="Playlist influence", exact=False)).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    health.get_by_role("link", name="Review learning settings", exact=True).click()
    expect(page).to_have_url(live_app + "/taste#settings/learning")
    expect(page.get_by_role("tab", name="Settings", exact=True)).to_have_attribute("aria-selected", "true")
    expect(page.get_by_role("tab", name="Learning", exact=True)).to_have_attribute("aria-selected", "true")
    expect(page.get_by_role("heading", name="Learning controls", exact=True)).to_be_visible()
    page.screenshot(path=Path(request.config.getoption('output')) / 'health-learning-settings.png', full_page=True)
    page.get_by_role("tab", name="Recent & learning", exact=True).click()
    sound = page.locator("#taste-recent-sound")
    sound.scroll_into_view_if_needed()
    expect(sound.get_by_role("group", name="Jazz", exact=True)).to_be_visible()
    expect(sound.get_by_role("group", name="Techno", exact=True)).to_be_visible()
    expect(sound.get_by_label("Comparison periods")).to_contain_text("Today")
    expect(sound.get_by_label("Comparison periods")).to_contain_text("Recent")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    sound.locator("..").screenshot(path=Path(request.config.getoption('output')) / f"recent-sound-{width}.png")
    influence = page.locator("#taste-playlist-influence")
    with page.expect_response('**/taste/viz/playlist-influence'):
        page.locator("#taste-learning-panel").get_by_role("link", name="Taste profile", exact=True).click()
        influence.scroll_into_view_if_needed()
    expect(page.get_by_role("tab", name="Taste profile", exact=True)).to_have_attribute("aria-selected", "true")
    expect(influence).to_have_count(0)
    expect(page.get_by_role('heading', name='Taste influences', exact=True)).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.goto(live_app + "/taste#health")
    page.get_by_role("link", name="History and test details", exact=True).click()
    table = page.get_by_role("table", name="Automatic model comparison", exact=True)
    expect(table).to_be_visible()
    expect(table.get_by_role("row").filter(has_text="Track co-occurrence")).to_contain_text("Not enough evidence")
    expect(page.get_by_text("A new track with an extended title", exact=True)).to_be_visible()
    expect(page.locator(".selection-history details")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.get_by_role("link", name="Back to Model health", exact=True).click()
    expect(page.get_by_role("tab", name="Model health", exact=True)).to_have_attribute("aria-selected", "true")
    health.locator("#model-health-checks").scroll_into_view_if_needed()
    expect(health.locator(".model-health-tests .model-health-reading")).to_have_text(["34%", "68%", "52%"])
    assert errors == []


def test_recent_sound_empty_state_gains_comparison_periods(live_app, store, page, request):
    from tests.conftest import seed_catalog_track

    output = Path(request.config.getoption('output'))
    page.set_viewport_size({'width': 1440, 'height': 1100})
    page.goto(live_app + '/playlists')
    page.get_by_role('button', name='Tools', exact=True).click()
    menu = page.locator('.tools-pop')
    expect(menu).to_have_css('opacity', '1')
    expect(menu.get_by_role('link', name='Taste model', exact=True)).to_be_visible()
    menu.get_by_role('link', name='Taste model', exact=True).click()
    page.get_by_role('tab', name='Recent & learning', exact=True).click()
    sound = page.locator('#taste-recent-sound')
    sound.scroll_into_view_if_needed()
    expect(sound).to_contain_text('No listening or choices with genre information yet')
    expect(sound.get_by_label('Comparison periods')).to_have_count(0)
    sound.locator('..').screenshot(path=output / 'recent-sound-empty.png')
    page.evaluate('window.scrollTo(0, 0)')
    page.screenshot(path=output / 'recent-sound-empty-page.png', full_page=True)

    vectors = []
    for index, genre in enumerate(('Jazz', 'Techno')):
        key = f'comparison {index}|artist'
        seed_catalog_track(store, key, f'Comparison {index}', 'Artist', genre=genre)
        vectors.append((key, np.eye(2, dtype=np.float32)[index].tobytes()))
    store.rec_model.replace_rec_vectors(vectors)
    store.rec_model.record_feedback('for_you', vectors[0][0], 'more', now=.5)
    page.reload()
    sound.scroll_into_view_if_needed()
    expect(sound.get_by_label('Comparison periods')).to_be_visible()
    expect(sound.get_by_text('Today · since midnight', exact=True)).to_be_visible()
    expect(sound.get_by_role('group', name='Jazz', exact=True)).to_be_visible()
    expect(sound).not_to_contain_text('No listening or choices with genre information yet')
    sound.locator('..').screenshot(path=output / 'recent-sound-populated.png')
    page.evaluate('window.scrollTo(0, 0)')
    page.screenshot(path=output / 'recent-sound-populated-page.png', full_page=True)


def test_recent_sound_shows_tagged_activity_and_accessible_genre_details(live_app, store, page, request):
    account = store.accounts.get_accounts()[0].id
    rows = [('Dance', 'Hi-NRG'), ('First sketch', 'Comedy'), ('Second sketch', 'Comedy'), ('Song', 'Turkish')]
    vectors = []
    for i, (title, genre) in enumerate(rows):
        video_id = f'recent-sound-{i}'
        track = store.tracks.upsert_track(video_id, title, 'Artist', None, 180)
        store.tracks.set_track_genre(track, genre)
        key = store.tracks.identity_key_for_video(video_id)
        vectors.append((key, np.array([1, i], dtype=np.float32).tobytes()))
    store.rec_model.replace_rec_vectors(vectors)
    store.history.record_play_event(account, vectors[0][0], 'recent-sound-0', .25, source_timezone='UTC')

    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/taste#learning')
    sound = page.locator('#taste-recent-sound')
    sound.scroll_into_view_if_needed()
    dance = sound.get_by_role('group', name='Hi-NRG', exact=True)
    expect(dance).to_be_visible()
    expect(sound.get_by_role('group', name='Comedy', exact=True)).to_have_count(0)
    expect(sound.get_by_role('group', name='Turkish', exact=True)).to_have_count(0)
    expect(dance.get_by_role('group', name='Today', exact=True)).to_contain_text('No comparison')
    expect(dance.get_by_role('group', name='Today', exact=True)).to_contain_text('1 song played')
    expect(dance.locator('.sound-dot--today')).to_have_count(0)
    expect(dance.get_by_role('group', name='Recent', exact=True).locator('strong')).to_have_text('+1')
    expect(dance.get_by_role('group', name='Recent', exact=True)).to_contain_text('1 song played')
    output = Path(request.config.getoption('output'))
    sound.locator('..').screenshot(path=output / 'recent-sound-tagged-missing-today-comparison.png')
    dance.hover()
    tip = page.get_by_role('tooltip')
    expect(tip.locator('.vt-title')).to_have_text('Hi-NRG')
    expect(tip).to_contain_text('Library examples')
    expect(tip).to_contain_text('1 song played')
    page.mouse.move(0, 0)
    expect(page.locator('.viz-tip.on')).to_have_count(0)
    expect(dance).to_have_attribute('tabindex', '0')
    dance.focus()
    expect(page.locator('.viz-tip.on')).to_have_count(1)
    expect(tip.locator('.vt-title')).to_have_text('Hi-NRG')

    store.rec_model.record_feedback('for_you', vectors[3][0], 'more', now=.5)
    page.reload()
    sound.scroll_into_view_if_needed()
    turkish = sound.get_by_role('group', name='Turkish', exact=True)
    expect(turkish.get_by_role('group', name='Recent')).to_contain_text('1 song with More feedback')
    turkish.focus()
    expect(tip).to_contain_text('1 song with More feedback')

    store.history.record_play_event(account, vectors[1][0], 'recent-sound-1', .5, source_timezone='UTC')
    store.history.record_play_event(account, vectors[3][0], 'recent-sound-3', .75, source_timezone='UTC')
    page.reload()
    sound.scroll_into_view_if_needed()
    comedy = sound.get_by_role('group', name='Comedy', exact=True)
    expect(comedy).to_contain_text('2 library examples')
    expect(sound.get_by_role('group', name='Turkish', exact=True)).to_contain_text('1 library example')
    comedy.focus()
    expect(tip.locator('.vt-title')).to_have_text('Comedy')
    assert 'other:' not in sound.inner_text()
    page.screenshot(path=output / 'recent-sound-tagged-genres-and-tooltip.png', full_page=True)


def test_model_health_checks_can_retry_without_reloading_the_tab(live_app, store, page):
    from yt_playlist.rec import model_health
    assert model_health.prepare(store, 1_792_512_000) is not None
    page.clock.install()
    page.route("**/taste/recall", lambda route: route.fulfill(status=503, body="Unavailable"))
    page.goto(live_app + "/taste#health")
    expect(page.get_by_text("No track similarity model has been built yet.", exact=False)).to_be_visible()
    with page.expect_response("**/taste/recall") as failed:
        page.locator("#model-health-checks").scroll_into_view_if_needed()
    assert failed.value.status == 503
    page.evaluate("window.healthRecoveryDocument = document")
    expect(page.locator("[role=alert]:visible, .toast-err, #navigation-error")).to_have_count(0)
    page.unroute("**/taste/recall")
    with page.expect_response("**/taste/recall") as retried:
        page.clock.run_for(2100)
    assert retried.value.status == 200
    expect(page.get_by_text("Not enough history", exact=True)).to_be_visible()
    expect(page.get_by_text("Not enough playlist data", exact=True)).to_be_visible()
    expect(page.get_by_text("No recommendations tracked yet", exact=True)).to_be_visible()
    assert page.evaluate("document === window.healthRecoveryDocument")


def test_model_health_remembers_running_selection_after_reload(live_app, store, page):
    run = {"kind": "daily", "ran_at": 1, "status": "running", "previous": {"method": "svd", "dim": 48},
           "selected": {"method": "svd", "dim": 48}, "grid": [], "progress": "Comparing setup 2 of 4."}
    run_id = store.model_selection.start_selection(1, run)
    paths = []
    page.on("request", lambda request: paths.append(urlsplit(request.url).path))
    page.goto(live_app + "/taste#health")
    expect(page.get_by_role("heading", name="Comparing model setups", exact=True)).to_be_visible()
    page.reload()
    expect(page.get_by_role("heading", name="Comparing model setups", exact=True)).to_be_visible()
    run.update(status="retained", reason="No reliable improvement; current model kept.")
    store.model_selection.save_selection(run_id, run)
    store.settings.set_setting("rec_embed_method", "item2vec")
    store.settings.set_setting("rec_dim", "2")
    store.tracks.upsert_track("selection-new-track", "New track", "Artist", None, 200)
    store.rec_model.replace_rec_vectors([("new track|artist", np.array([1, 0], dtype=np.float32).tobytes())])
    expect(page.get_by_role("heading", name="Current model retained", exact=True)).to_be_visible(timeout=10000)
    expect(page.locator(".model-health-facts > div").first.locator("strong")).to_have_text("1")
    expect(page.locator(".model-health-facts strong").nth(1)).to_have_text("Listening order")
    expect(page.locator(".model-health-facts strong").nth(2)).to_have_text("2 numbers per song")
    expect(page.get_by_role("heading", name="Latest 30-day comparison", exact=True)).to_be_visible()
    assert "/taste/viz/engine" not in paths


@pytest.mark.parametrize("width", [1440])
@pytest.mark.parametrize("state", ["waiting", "insufficient", "retained", "paused"])
def test_automatic_selection_explains_waiting_and_empty_measurements(live_app, store, page, width, state, tmp_path):
    if state != "waiting":
        store.model_selection.start_selection(1, {
            "ran_at": 1, "status": "insufficient" if state == "insufficient" else "retained",
            "previous": {"method": "svd", "dim": 48}, "selected": {"method": "svd", "dim": 48},
            "reason": "More comparable listening evidence needed." if state == "insufficient" else "No reliable improvement; current setup kept.",
            "grid": [], "baseline": {"trials": 29, "windows": 3},
            "comparison": {"eligible": True, "trials": 80, "windows": 3, "previous_score": .4, "score": .4}})
    if state == "insufficient":
        # Reproduce the screenshot: library/history gates pass, but the actual test is short.
        iid = store.accounts.get_accounts()[0].id
        store.history.record_history_plays(iid, 1 - 15 * 86400, ["earlier|artist"], source_timezone="UTC")
        store.history.record_history_plays(iid, 1, ["later|artist"], source_timezone="UTC")
        for i in range(100):
            store.tracks.upsert_track(f"selection-{i}", f"Track {i}", "Artist", None, 200)
        store.rec_model.replace_rec_vectors([(f"track {i}|artist", np.ones(2, dtype=np.float32).tobytes()) for i in range(100)])
        store.settings.set_setting("rec_dim", "128")
        store.settings.set_setting(autotune_run.RESULT_SETTING, json.dumps({
            "ran_at": -1000, "winner": {"method": "svd", "dim": 128, "recall": .787},
            "previous": {"method": "svd", "dim": 128, "recall": .787},
            "grid": [], "recs": {"compared": 0}}))
    if state == "paused":
        store.settings.set_setting("rec_selection_paused", "1")
    page.set_viewport_size({"width": width, "height": 1000})
    page.goto(live_app + "/taste#health")
    section = page.locator(".model-health-tuning")
    if state == "waiting":
        expect(section.get_by_role("heading", name="First comparison hasn’t run yet", exact=True)).to_be_visible()
        expect(section).to_contain_text("0 / 44 days")
        expect(section).to_contain_text("0 / 100 tracks")
    elif state == "insufficient":
        expect(section.get_by_role("heading", name="More listening needed", exact=True)).to_be_visible()
        expect(section.locator("#selection-test-tracks")).to_have_attribute("value", "29")
        expect(section.locator("#selection-test-tracks")).to_have_attribute("max", "50")
        expect(section).to_contain_text("3 test periods available · 1 required")
        expect(section.locator("progress")).to_have_count(1)
        expect(section.get_by_text("Playlist patterns", exact=True)).to_have_count(1)
        expect(section).not_to_contain_text("78.7%")
        if width == 1440:
            assert section.bounding_box()["height"] < 500
    else:
        expect(section.get_by_text("No later measurements yet", exact=True)).to_be_visible()
        table = section.get_by_role("table", name="Model prediction comparison", exact=True)
        expect(table.get_by_role("row", name="Current", exact=False)).to_contain_text("40.0%")
        expect(table.locator("tbody tr")).to_have_count(1)
    if state == "paused":
        expect(section.get_by_role("button", name="Resume automatic selection", exact=True)).to_be_visible()
    expect(section.get_by_role("button", name="Compare model setups", exact=True)).to_have_count(0)
    expect(section.locator("details")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    section.screenshot(path=str(tmp_path / f"selection-{state}-{width}.png"))


def test_model_selection_restore_and_resume_controls(live_app, store, page, monkeypatch):
    from yt_playlist.rec.rec_worker import RecWorker
    store.tracks.upsert_track("selection-old", "Old", "Artist", None, 200)
    store.tracks.upsert_track("selection-new", "New", "Artist", None, 200)
    old = [("old|artist", np.array([1, 0], dtype=np.float32).tobytes())]
    store.rec_model.replace_rec_vectors(old)
    result = {"ran_at": 1, "status": "applied", "previous": {"method": "svd", "dim": 2},
              "selected": {"method": "svd", "dim": 3}, "reason": "Measured improvement.", "grid": []}
    run_id = store.model_selection.start_selection(1, result)
    store.model_selection.save_selection(run_id, result, rows=[("new|artist", np.ones(3, dtype=np.float32).tobytes())])

    def complete_restore(self):
        requested = store.settings.get_setting("rec_selection_restore")
        if requested:
            store.model_selection.restore_model_selection(int(requested), 2)

    monkeypatch.setattr(RecWorker, "trigger", complete_restore)
    page.goto(live_app + "/taste#health")
    page.get_by_role("button", name="Restore previous model", exact=True).click()
    page.get_by_role("dialog").get_by_role("button", name="Confirm", exact=True).click()
    expect(page.get_by_role("heading", name="Automatic selection paused", exact=True)).to_be_visible()
    assert store.rec_model.get_rec_vectors() == old
    assert store.settings.get_setting("rec_dim") == "2"
    page.get_by_role("button", name="Resume automatic selection", exact=True).click()
    expect(page.get_by_role("heading", name="Previous model restored", exact=True)).to_be_visible()
    assert store.settings.get_setting("rec_selection_paused") == ""


