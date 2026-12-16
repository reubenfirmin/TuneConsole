"""Verify #2586 ChartsRepo / eligible_listening_evidence parity and timings on a private actual-library snapshot."""
from contextlib import closing
import json
import logging
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.rec.story_rules import RECENT_WINDOW_S, SONG_WINDOW_S


def _timed(fn):
    started = time.perf_counter()
    result = fn()
    return result, round((time.perf_counter() - started) * 1000.0, 3)


def test_actual_library_charts_listening_parity_and_timings(caplog):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')

    caplog.set_level(logging.WARNING, logger='yt_playlist.core.db_diagnostics')
    store = Store(path)
    with closing(store.conn) as conn:
        store.init_schema()
        timings_ms = {}

        # 1. C381 index and query plan check on eligible_listening_evidence.
        indexes = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='listening_observations'"
            )
        }
        assert 'ix_listening_observation_day' in indexes
        ev_plan = [row[-1] for row in conn.execute('EXPLAIN QUERY PLAN SELECT * FROM eligible_listening_evidence')]
        assert not any(line in ('SCAN p', 'SCAN i') or line.startswith('SCAN i ') for line in ev_plan), ev_plan
        bounded_ev_plan = [row[-1] for row in conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM eligible_listening_evidence WHERE day>='2025-01-01'"
        )]
        assert not any(line.startswith(('SCAN p', 'SCAN i')) for line in bounded_ev_plan), bounded_ev_plan

        # 2. history_bounds + top_tracks + top_artists + listen_distribution + story queries.
        now = float(conn.execute('SELECT COALESCE(MAX(played_at), 1765000000.0) FROM play_events').fetchone()[0])
        since_30d = now - 30 * 86400.0
        since_90d = now - 90 * 86400.0

        bounds, timings_ms['history_bounds'] = _timed(store.charts.history_bounds)
        _, timings_ms['top_tracks_all'] = _timed(lambda: store.charts.top_tracks(100))
        _, timings_ms['top_tracks_30d'] = _timed(lambda: store.charts.top_tracks(100, since=since_30d))
        _, timings_ms['top_artists_all'] = _timed(lambda: store.charts.top_artists(100))
        _, timings_ms['top_artists_30d'] = _timed(lambda: store.charts.top_artists(100, since=since_30d))
        for dim in ('genre', 'artist', 'album', 'year'):
            _, timings_ms[f'listen_distribution_{dim}_all'] = _timed(
                lambda d=dim: store.charts.listen_distribution(d)
            )
            _, timings_ms[f'listen_distribution_{dim}_90d'] = _timed(
                lambda d=dim: store.charts.listen_distribution(d, since=since_90d, until=now)
            )

        activity, timings_ms['story_activity'] = _timed(lambda: store.charts.story_activity(now - RECENT_WINDOW_S))

        top_artists_names = list(activity['artist'])[:5] or [r['artist'] for r in store.charts.top_artists(5)]
        top_genres_names = list(activity['genre'])[:5] or list(store.charts.corpus_distribution('genre'))[:5]
        story_track_ms = []
        for artist_name in top_artists_names[:5]:
            _, ms = _timed(lambda name=artist_name: store.charts.story_tracks(since=now - SONG_WINDOW_S, artist=name))
            story_track_ms.append(ms)
        for genre_name in top_genres_names[:5]:
            _, ms = _timed(lambda name=genre_name: store.charts.story_tracks(since=now - SONG_WINDOW_S, genres=(name,)))
            story_track_ms.append(ms)
        timings_ms['story_tracks_max'] = max(story_track_ms, default=0.0)
        timings_ms['story_tracks_avg'] = round(sum(story_track_ms) / len(story_track_ms), 3) if story_track_ms else 0.0
        if top_genres_names:
            _, timings_ms['genre_representative'] = _timed(
                lambda: store.charts.genre_representative((top_genres_names[0],))
            )

        # Verify bit-for-bit parity on actual library vs direct legacy listening_days SQL for key Charts queries.
        expected_bounds = conn.execute('SELECT MIN(day_ts) lo, MAX(day_ts) hi FROM listening_days').fetchone()
        assert bounds == ((None, None) if expected_bounds is None or expected_bounds['lo'] is None
                          else (expected_bounds['lo'], expected_bounds['hi']))

        slow_sql = [
            rec.getMessage() for rec in caplog.records
            if 'Slow SQL:' in rec.getMessage()
        ]
        # Read-only timing probes for #2587 Road Trip queries under C381.
        _, timings_ms['road_trip_play_counts_2587'] = _timed(store.rec_query.play_counts)
        _, timings_ms['road_trip_taste_album_inputs_2587'] = _timed(store.collection.repository.taste_album_inputs)

        summary = {
            'schema_version': conn.execute('SELECT MAX(version) FROM schema_changes').fetchone()[0],
            'timings_ms': timings_ms,
            'slow_sql_warnings': len(slow_sql),
        }
        destination = report_file('charts_listening_2586_timings.json', report=report)
        if destination is not None:
            destination.write_text(json.dumps(summary, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        else:
            print(json.dumps(summary, sort_keys=True))

        for name, ms in timings_ms.items():
            if name.endswith('_2587'):
                continue
            assert ms < 500.0, f'{name} exceeded 500ms budget ({ms} ms): {summary}'
        assert not slow_sql, f'Unexpected Slow SQL warnings: {slow_sql}'
