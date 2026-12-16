"""Actual-library benchmark and parity check for #2587 Road Trip opening performance."""
import logging
import time

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.composition import road_trip_composition
from yt_playlist.composition.store import Store
from yt_playlist.controllers.road_trip_commands import RoadTripCommands
from yt_playlist.core.activity import Activity
from yt_playlist.library import personal_scores


def test_actual_library_road_trip_session_load_and_ranking():
    path = managed_database()
    if path is None:
        pytest.skip('Run through scripts/test-library.py')

    store = Store(path)
    try:
        t0 = time.perf_counter()
        store.init_schema()
        print(f'init_schema: {time.perf_counter() - t0:.2f}s', flush=True)

        now = time.time()
        drafts = road_trip_composition.drafts(
            store, now=lambda: now, work=Activity(), spawn=lambda fn: None,
        )
        commands = RoadTripCommands(
            store.road_trip, drafts,
            account=lambda: (_ for _ in ()).throw(ValueError('offline')),
            generated=lambda: None,
            artist_genre=lambda name: None,
            logger=logging.getLogger('bench'),
        )

        latest = store.road_trip.latest_road_trip_draft()
        rid = latest['recipe_id'] if latest else None
        if rid is None:
            rid = store.road_trip.save_road_trip_recipe(
                None, 'Bench #2587', 100, [], ['Rock'], 30, now,
            )
            drafts.build(rid, None)

        # 1. Cold personal_scores + unrelated version revision bump must NOT score full library synchronously.
        personal_scores.clear(store)
        existing = store.road_trip.get_road_trip_draft(rid)
        assert existing is not None
        vp = dict(existing.get('version_policy') or {})
        vp['membership_revision'] = 'stale-unrelated-rev'
        existing['version_policy'] = vp
        store.road_trip.replace_road_trip_draft(
            rid, existing, now, expected_revision=existing.get('revision'),
        )

        t_cold = time.perf_counter()
        first = drafts.view_with_measurement(rid)
        cold_unrelated_s = time.perf_counter() - t_cold
        print(f'cold_unrelated_view: {cold_unrelated_s:.3f}s', flush=True)
        assert first is not None
        assert cold_unrelated_s < 0.5

        # 2. Real warm GET /road_trip page command.
        t_warm = time.perf_counter()
        page = commands.page(rid)
        warm_page_s = time.perf_counter() - t_warm
        print(f'warm_page: {warm_page_s:.3f}s', flush=True)
        assert page['draft'] is not None
        assert warm_page_s < 0.5

        # 3. Prepared personal_scores + background churn + real version conflict reuses prepared cache.
        t_ps = time.perf_counter()
        personal_scores.prepare(store, now, include_content=True)
        print(f'personal_scores.prepare: {time.perf_counter() - t_ps:.2f}s', flush=True)

        account = store.road_trip.repository.master_account()
        if account is not None:
            store.player_events.record_player_event(account, 'tick', 'bench_vid', 5.0, 180.0, None, None, now + 1.0)
        store.tracks.upsert_track('bench_new_vid_2587', 'Bench New Song', 'Bench Artist', duration_s=180, library=True)

        current = store.road_trip.get_road_trip_draft(rid)
        vp2 = dict(current.get('version_policy') or {})
        vp2['membership_revision'] = 'stale-conflict-rev'
        current['version_policy'] = vp2
        current.setdefault('stats', {})['version_short'] = True
        store.road_trip.replace_road_trip_draft(
            rid, current, now + 2.0, expected_revision=current.get('revision'),
        )

        t_conflict = time.perf_counter()
        repicked = drafts.view_with_measurement(rid)
        conflict_repick_s = time.perf_counter() - t_conflict
        print(f'conflict_repick_after_churn: {conflict_repick_s:.3f}s', flush=True)
        assert repicked is not None
        assert conflict_repick_s < 2.0
    finally:
        store.conn.close()
