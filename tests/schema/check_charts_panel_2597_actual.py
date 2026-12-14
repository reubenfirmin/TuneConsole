"""Verify #2597 Charts panel views (artists, albums, playlists, years, songs, genres) parity and <= 0.5s target on actual library."""
from contextlib import closing, contextmanager
import json
import logging
from types import SimpleNamespace
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.controllers.analytics_queries import AnalyticsQueries
from yt_playlist.rec.ticker import periods as _ticker_periods
from yt_playlist.web import analytics_views as views


def _timed(fn):
    started = time.perf_counter()
    result = fn()
    return result, round((time.perf_counter() - started) * 1000.0, 3)


def test_actual_library_charts_panel_parity_and_timings(caplog):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')

    caplog.set_level(logging.WARNING, logger='yt_playlist.database')
    store = Store(path)
    try:
        conn = store.conn
        store.init_schema()
        caplog.clear()
        timings_ms = {}

        # 1. C383 index presence and query plans on the actual library.
        indexes = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        for idx_name in ('ix_player_event_audible_playback', 'ix_recordings_library_scope', 'ix_track_sources_recording_year'):
            assert idx_name in indexes, f'Missing C383 index: {idx_name}'

        now = float(conn.execute('SELECT COALESCE(MAX(played_at), 1765000000.0) FROM play_events').fetchone()[0])

        @contextmanager
        def reader():
            with store.read_view() as view:
                yield SimpleNamespace(charts=view.charts, playlists=view.playlists, collection=view.collection)

        queries = AnalyticsQueries(
            reader=reader,
            listening=store.listening_analytics,
            artists=store.artists,
            collection=store.collection,
            provider=lambda *_a: None,
            capture=lambda: None,
            now=lambda: now,
        )

        # 2. Measure two passes across all 6 /charts/panel views on window='all' (matching issue #2597 profiling).
        rendered_panels = {}
        for pass_num in (1, 2):
            for view_name in ('artists', 'albums', 'playlists', 'years', 'songs', 'genres'):
                dim = view_name.removesuffix('s')
                res, ms = _timed(lambda d=dim: views.rankings(queries.rankings(d, None)))
                timings_ms[f'panel_{view_name}_all_pass{pass_num}'] = ms
                if pass_num == 1:
                    rendered_panels[view_name] = res

        for view_name in ('artists', 'albums', 'playlists', 'years'):
            dim = view_name.removesuffix('s')
            _, timings_ms[f'panel_{view_name}_90d'] = _timed(
                lambda d=dim: views.rankings(queries.rankings(d, 90))
            )

        # 3. Individual ChartsRepo hotspot probes.
        _, timings_ms['playlist_session_starts'] = _timed(store.charts.playlist_session_starts)
        earliest, _ = store.charts.history_bounds()
        periods_all, _, _ = _ticker_periods(earliest, now, None)
        periods_90d, _, _ = _ticker_periods(earliest, now, 90)
        for dim in ('artist', 'album', 'year', 'genre'):
            (combined_all, win_all), timings_ms[f'ticker_distributions_{dim}_all'] = _timed(
                lambda d=dim: store.charts.ticker_distributions(d, periods_all)
            )
            (combined_90d, win_90d), timings_ms[f'ticker_distributions_{dim}_90d'] = _timed(
                lambda d=dim: store.charts.ticker_distributions(d, periods_90d)
            )

            # Bit-for-bit parity vs separate corpus_distribution + listen_distribution calls.
            assert combined_all == store.charts.corpus_distribution(dim)
            assert combined_90d == combined_all
            assert win_all == {
                label: store.charts.listen_distribution(dim, since=lo, until=hi)
                for label, (lo, hi) in periods_all
            }
            assert win_90d == {
                label: store.charts.listen_distribution(dim, since=lo, until=hi)
                for label, (lo, hi) in periods_90d
            }

        # 4. Scoped metadata parity for top-100 rendered rows.
        for dim, view_name in (('artist', 'artists'), ('album', 'albums'), ('playlist', 'playlists')):
            prefix = f'@{dim}:'
            top_ids = [
                int(row['cat'].removeprefix(prefix))
                for row in rendered_panels[view_name]['chart']['rows']
                if row['cat'].startswith(prefix)
            ]
            if not top_ids:
                continue
            scoped_thumbs = store.charts.ticker_thumbnails(dim, ids=top_ids)
            full_thumbs = store.charts.ticker_thumbnails(dim)
            assert scoped_thumbs == {k: full_thumbs[k] for k in full_thumbs if k in {f'{prefix}{i}' for i in top_ids}}

            scoped_labels = getattr(store.charts, f'{dim}_labels')(ids=top_ids)
            full_labels = getattr(store.charts, f'{dim}_labels')()
            assert scoped_labels == {k: full_labels[k] for k in full_labels if k in {f'{prefix}{i}' for i in top_ids}}

            if dim == 'album':
                scoped_browse = store.charts.album_browse_ids(ids=top_ids)
                full_browse = store.charts.album_browse_ids()
                assert scoped_browse == {k: full_browse[k] for k in full_browse if k in {f'{prefix}{i}' for i in top_ids}}

        # 5. playlist_session_starts UNION ALL parity against legacy UNION SQL.
        legacy_sql = (
            "WITH observations AS ("
            "    SELECT account_id,played_at at,playlist_ytm_id context,membership_ref_id FROM play_events"
            "    UNION"
            "    SELECT account_id,at,playlist_ytm_id,NULL FROM player_events"
            "    WHERE video_id IS NOT NULL"
            "    AND COALESCE(muted,0)=0 AND COALESCE(tab_muted,0)=0"
            "    AND COALESCE(paused,0)=0 AND COALESCE(volume,1)>0"
            "    AND ((kind='tick' AND position>0) OR (kind='state' AND playback_state='playing'))"
            "), normalized_contexts AS ("
            "    SELECT account_id,at,membership_ref_id,CASE"
            "        WHEN context LIKE 'RDAMPL%' THEN substr(context,7)"
            "        WHEN context LIKE 'VL%' THEN substr(context,3)"
            "        ELSE context END context FROM observations"
            "), normalized AS ("
            "    SELECT o.account_id,o.at,COALESCE(saved.playlist_scope_id,o.context) context FROM normalized_contexts o"
            "    LEFT JOIN playlists saved ON saved.id=o.membership_ref_id"
            "), selected_playlists AS ("
            "    SELECT account_id,provider_playlist_id,id,playlist_scope_id,created_at FROM active_playlists"
            "), playlist_contexts AS MATERIALIZED ("
            "    SELECT account_id,CAST(provider_playlist_id AS TEXT) context,id,playlist_scope_id,created_at,0 app_context FROM selected_playlists"
            "    UNION"
            "    SELECT account_id,CAST(playlist_scope_id AS TEXT),id,playlist_scope_id,created_at,playlist_scope_id LIKE '@playlist:%' FROM selected_playlists"
            "    UNION"
            "    SELECT NULL,CAST(playlist_scope_id AS TEXT),id,playlist_scope_id,created_at,0 FROM selected_playlists WHERE playlist_scope_id NOT LIKE '@playlist:%'"
            "), attributed AS ("
            "    SELECT o.account_id,o.at,p.id pid FROM normalized o"
            "    LEFT JOIN playlist_contexts p ON (p.account_id IS o.account_id OR p.app_context) AND p.context=o.context AND (p.created_at IS NULL OR o.at>=p.created_at)"
            "), ordered AS ("
            "    SELECT *,LAG(pid) OVER sequence previous, LAG(at) OVER sequence previous_at FROM attributed"
            "    WINDOW sequence AS (PARTITION BY account_id ORDER BY at,pid)"
            "), marked AS ("
            "    SELECT account_id,at,pid, CASE WHEN previous IS NOT pid OR at-previous_at>1800 THEN 1 ELSE 0 END session_start FROM ordered"
            ") SELECT pid,at FROM marked WHERE pid IS NOT NULL AND session_start=1 ORDER BY at,pid"
        )
        expected_starts = [(r[0], r[1]) for r in conn.execute(legacy_sql).fetchall()]
        assert store.charts.playlist_session_starts() == expected_starts

        slow_sql = [
            rec.getMessage() for rec in caplog.records
            if 'Slow SQL:' in rec.getMessage()
        ]

        summary = {
            'schema_version': conn.execute('SELECT MAX(version) FROM schema_changes').fetchone()[0],
            'timings_ms': timings_ms,
            'slow_sql_warnings': len(slow_sql),
        }
        destination = report_file('charts_panel_2597_timings.json')
        destination.write_text(json.dumps(summary, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        print(json.dumps(summary, indent=2, sort_keys=True))

        for name, ms in timings_ms.items():
            if name.startswith('panel_'):
                assert ms < 500.0, f'{name} exceeded 500ms budget ({ms} ms): {summary}'
        assert not slow_sql, f'Unexpected Slow SQL warnings: {slow_sql}'
    finally:
        store._close_reader_pool()
        store.conn.close()
