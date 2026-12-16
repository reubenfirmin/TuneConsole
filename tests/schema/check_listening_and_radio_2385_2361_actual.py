"""Verify #2385 and #2361 parity, query plans, and timings on a private actual-library snapshot."""
from contextlib import closing
import json
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import (
    migrate,
    optimize_listening_and_playback_queries as opt,
    regular,
)
from yt_playlist.repos.music_api import MusicAPIRepo


def _timed(fn):
    started = time.perf_counter()
    result = fn()
    return result, round((time.perf_counter() - started) * 1000.0, 3)


def _snapshot_views(conn):
    return {
        'recording_listening_summary': [
            tuple(r) for r in conn.execute(
                'SELECT * FROM recording_listening_summary ORDER BY account_id, recording_id'
            )
        ],
        'artist_listening_summary': [
            tuple(r) for r in conn.execute(
                'SELECT * FROM artist_listening_summary ORDER BY account_id, artist_id'
            )
        ],
        'listening_activity': [
            tuple(r) for r in conn.execute(
                'SELECT * FROM listening_activity ORDER BY account_id, identity_key, day, precision, event_id'
            )
        ],
        'trend_first_play': [
            tuple(r) for r in conn.execute(
                'SELECT * FROM trend_first_play ORDER BY kind, id_key, source'
            )
        ],
    }


def test_actual_library_listening_and_radio_parity_and_timings(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')

    store = Store(path)
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == opt.NAME)

    with closing(store.conn) as conn:
        with monkeypatch.context() as pre:
            pre.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, prepare_change=lambda name, now: store._application.prepare_migration(store, name, now))

        timings_before = {}
        _, timings_before['recording_listening_summary_full'] = _timed(
            lambda: conn.execute('SELECT * FROM recording_listening_summary').fetchall()
        )
        _, timings_before['artist_listening_summary_full'] = _timed(
            lambda: conn.execute('SELECT * FROM artist_listening_summary').fetchall()
        )
        _, timings_before['listening_activity_full'] = _timed(
            lambda: conn.execute('SELECT * FROM listening_activity').fetchall()
        )
        _, timings_before['trend_first_play_full'] = _timed(
            lambda: conn.execute('SELECT * FROM trend_first_play').fetchall()
        )
        sample_rid = conn.execute(
            'SELECT recording_id FROM recording_listening_summary LIMIT 1'
        ).fetchone()[0]
        sample_aid = conn.execute(
            'SELECT artist_id FROM artist_listening_summary LIMIT 1'
        ).fetchone()[0]
        _, timings_before['recording_listening_summary_point'] = _timed(
            lambda: conn.execute('SELECT * FROM recording_listening_summary WHERE recording_id=?', (sample_rid,)).fetchall()
        )
        _, timings_before['artist_listening_summary_point'] = _timed(
            lambda: conn.execute('SELECT * FROM artist_listening_summary WHERE artist_id=?', (sample_aid,)).fetchall()
        )
        legacy = _snapshot_views(conn)

        store.init_schema()
        store._bind_repositories()

        # Assert 100% row-for-row parity on all 4 views + first_play_map.
        migrated = _snapshot_views(conn)
        for view_name in legacy:
            assert migrated[view_name] == legacy[view_name], f'Parity mismatch in {view_name}'

        track_map = store.trends.first_play_map('track')
        artist_map = store.trends.first_play_map('artist')
        assert track_map == {r[1]: r[2] for r in legacy['trend_first_play'] if r[0] == 'track'}
        assert artist_map == {r[1]: r[2] for r in legacy['trend_first_play'] if r[0] == 'artist'}

        timings_after = {}
        _, timings_after['recording_listening_summary_full'] = _timed(
            lambda: conn.execute('SELECT * FROM recording_listening_summary').fetchall()
        )
        _, timings_after['artist_listening_summary_full'] = _timed(
            lambda: conn.execute('SELECT * FROM artist_listening_summary').fetchall()
        )
        _, timings_after['listening_activity_full'] = _timed(
            lambda: conn.execute('SELECT * FROM listening_activity').fetchall()
        )
        _, timings_after['trend_first_play_full'] = _timed(
            lambda: conn.execute('SELECT * FROM trend_first_play').fetchall()
        )
        _, timings_after['recording_listening_summary_point'] = _timed(
            lambda: conn.execute('SELECT * FROM recording_listening_summary WHERE recording_id=?', (sample_rid,)).fetchall()
        )
        _, timings_after['artist_listening_summary_point'] = _timed(
            lambda: conn.execute('SELECT * FROM artist_listening_summary WHERE artist_id=?', (sample_aid,)).fetchall()
        )
        _, timings_after['first_play_map_track'] = _timed(lambda: store.trends.first_play_map('track'))
        _, timings_after['first_play_map_artist'] = _timed(lambda: store.trends.first_play_map('artist'))

        # Verify #2361 repos on actual library.
        _, timings_after['measured_scores_cold'] = _timed(store.vibe_predictions.repository.measured_scores)
        _, timings_after['measured_scores_warm'] = _timed(store.vibe_predictions.repository.measured_scores)
        _, timings_after['recent_liked_with_ts_50'] = _timed(
            lambda: store.rec_model.repository.recent_liked_with_ts(limit=50)
        )
        pid_row = conn.execute(
            'SELECT id FROM playlists WHERE is_current=1 ORDER BY track_count DESC, id LIMIT 1'
        ).fetchone()
        if pid_row is not None:
            music_api = MusicAPIRepo(store)
            _, timings_after['member_sources_top_playlist'] = _timed(
                lambda: music_api.member_sources('playlist', pid_row[0])
            )
        sample_keys = [
            row[0] for row in conn.execute(
                'SELECT identity_key FROM recordings WHERE has_saved_source=1 LIMIT 40'
            )
        ]
        if sample_keys:
            _, timings_after['recording_details_40'] = _timed(
                lambda: store.radio_catalog.recording_details(sample_keys)
            )

        # Verify EXPLAIN QUERY PLAN for point lookups on actual library.
        rls_plan = [r[-1] for r in conn.execute(
            'EXPLAIN QUERY PLAN SELECT * FROM recording_listening_summary WHERE recording_id=?', (sample_rid,)
        )]
        als_plan = [r[-1] for r in conn.execute(
            'EXPLAIN QUERY PLAN SELECT * FROM artist_listening_summary WHERE artist_id=?', (sample_aid,)
        )]
        assert not any(line.startswith('SCAN p ') or line.startswith('SCAN o ') for line in rls_plan), rls_plan
        assert not any(line.startswith(('SCAN p ', 'SCAN o ', 'SCAN ea ')) for line in als_plan), als_plan

        report.update(
            timings_before_ms=timings_before,
            timings_after_ms=timings_after,
            counts={k: len(v) for k, v in migrated.items()},
        )
    report_file('listening-and-radio-2385-2361.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, sort_keys=True))
