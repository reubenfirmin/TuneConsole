"""Opt-in actual-library timing checks for Taste preview/comparison (#2011),
eclecticism (#2012), and Road Trip transitions (#2014).
"""
import json
import time

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.composition.store import Store
from yt_playlist.library import eclecticism, personal_scores
from yt_playlist.composition import road_trip_composition
from yt_playlist.rec import surfaces
from tests import road_trip_support as road_trip


def _open_managed():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run this actual-library check through scripts/test-library.py')
    now = report.get('managed_library', {}).get('created_at', time.time())
    store = Store(path)
    store.init_schema()
    return store, now, report


def test_actual_library_request_scoring_timings():
    store, now, report = _open_managed()
    try:
        # 1. Measure background preparation separately from interactive requests.
        personal_scores.clear(store)
        t0 = time.perf_counter()
        personal_prep_ok = personal_scores.prepare(store, now, include_content=True)
        personal_prep_s = time.perf_counter() - t0

        t0 = time.perf_counter()
        eclectic_prep = (eclecticism.prepare(store, now)
                         if hasattr(eclecticism, 'prepare') else None)
        eclectic_prep_s = time.perf_counter() - t0

        # 2. Measure warm interactive Taste & eclecticism requests.
        t0 = time.perf_counter()
        sample = surfaces.taste_sample(store, now, limit=8)
        sample_s = time.perf_counter() - t0

        t0 = time.perf_counter()
        baseline = surfaces.taste_comparison(store, now, limit=24)
        baseline_s = time.perf_counter() - t0
        keys = [row['key'] for row in baseline]

        t0 = time.perf_counter()
        comparison = surfaces.taste_comparison(store, now, keys=keys, limit=24)
        comparison_s = time.perf_counter() - t0

        t0 = time.perf_counter()
        eclectic_read = (eclecticism.view(store, now)
                         if hasattr(eclecticism, 'view') else eclecticism.read(store, now))
        eclectic_read_s = time.perf_counter() - t0

        # 3. Measure warm Road Trip transitions on an existing draft or newly started one.
        transitions = road_trip_composition.transitions(store)
        latest = store.road_trip.latest_road_trip_draft()
        if latest and latest.get('state') and (latest['state'].get('picks') or latest['state'].get('picked')):
            state = transitions.normalize(dict(latest['state']), now)
        else:
            recipes = store.road_trip.list_road_trip_recipes()
            recipe = recipes[0] if recipes else {
                'name': 'Bench', 'own_pct': 100, 'artists': [], 'genres': [],
                'target_minutes': 60, 'familiarity_pct': 50, 'blacklist_genres': [],
            }
            state = transitions.start(recipe, now, 42)
            state = transitions.finish(state, now)

        t0 = time.perf_counter()
        state_shuffle = transitions.repick({**state, 'seed': (state.get('seed', 1) + 1)}, now)
        shuffle_s = time.perf_counter() - t0

        active_picks = state_shuffle.get('picks') or state_shuffle.get('picked') or ()
        t0 = time.perf_counter()
        state_reroll = transitions.reroll(state_shuffle, 0, now) if active_picks else state_shuffle
        reroll_s = time.perf_counter() - t0

        mine_axes = state_reroll.get('axes', {}).get('mine') or ()
        axis = next(
            (item['key'] for item in mine_axes
             if isinstance(item, dict) and str(item.get('key', '')).startswith('genre:')),
            None,
        )
        if axis is None:
            targets = state_reroll.get('targets', {}).get('mine') or {}
            axis = next((k for k in targets if isinstance(k, str) and k.startswith(('genre:', 'era:'))), None)
        t0 = time.perf_counter()
        if axis is not None:
            transitions.tilt(state_reroll, 'mine', axis, 0.25, now)
        tilt_s = time.perf_counter() - t0

        # 4. Measure cold synchronous baselines on the same isolated snapshot for comparison.
        t0 = time.perf_counter()
        eclecticism.read(store, now)
        eclectic_cold_s = time.perf_counter() - t0

        personal_scores.clear(store)
        t0 = time.perf_counter()
        surfaces.taste_sample(store, now, limit=8)
        sample_cold_s = time.perf_counter() - t0

        personal_scores.clear(store)
        t0 = time.perf_counter()
        surfaces.taste_comparison(store, now, keys=keys, limit=24)
        comparison_cold_s = time.perf_counter() - t0

        personal_scores.clear(store)
        t0 = time.perf_counter()
        transitions.repick({**state, 'seed': (state.get('seed', 1) + 2)}, now)
        shuffle_cold_s = time.perf_counter() - t0

        summary = {
            'baseline': report.get('managed_library', {}).get('id'),
            'schema': report.get('source_version'),
            'modeled_vectors': store.rec_model.rec_vectors_count(),
            'personal_scores_prep_ok': personal_prep_ok,
            'personal_scores_prep_s': round(personal_prep_s, 4),
            'taste_sample_warm_s': round(sample_s, 4),
            'taste_sample_cold_s': round(sample_cold_s, 4),
            'taste_sample_count': len(sample),
            'taste_comparison_initial_warm_s': round(baseline_s, 4),
            'taste_comparison_with_keys_warm_s': round(comparison_s, 4),
            'taste_comparison_with_keys_cold_s': round(comparison_cold_s, 4),
            'taste_comparison_count': len(comparison),
            'eclecticism_prep_s': round(eclectic_prep_s, 4) if eclectic_prep is not None else None,
            'eclecticism_read_warm_s': round(eclectic_read_s, 4),
            'eclecticism_read_cold_s': round(eclectic_cold_s, 4),
            'eclecticism_score': eclectic_read.get('score') if isinstance(eclectic_read, dict) else None,
            'eclecticism_recordings': eclectic_read.get('recordings') if isinstance(eclectic_read, dict) else None,
            'road_trip_shuffle_warm_s': round(shuffle_s, 4),
            'road_trip_shuffle_cold_s': round(shuffle_cold_s, 4),
            'road_trip_reroll_warm_s': round(reroll_s, 4),
            'road_trip_tilt_axis': axis,
            'road_trip_tilt_warm_s': round(tilt_s, 4),
            'road_trip_picked': len(state_reroll.get('picks') or state_reroll.get('picked') or ()),
        }
        print('\nACTUAL_LIBRARY_TIMINGS=' + json.dumps(summary, indent=2))
        assert personal_prep_ok is True
        assert axis is not None
        assert sample
        assert comparison
        assert eclectic_read is not None
    finally:
        store.conn.close()
