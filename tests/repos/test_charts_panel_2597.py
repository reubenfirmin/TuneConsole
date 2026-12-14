"""Verify #2597 C383 indexes, query plans, ChartsRepo parity, Library scope, and /charts/panel routes."""
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from yt_playlist.rec.ticker import periods as _ticker_periods
from yt_playlist.web.app import create_app


NOW = 1710000000.0


def _capture_sql_plans(conn):
    plans = []
    original_execute = conn.execute

    class CaptureConn:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def execute(self, sql, params=()):
            stripped = sql.lstrip()
            if stripped.upper().startswith(('SELECT', 'WITH')) and 'EXPLAIN' not in stripped.upper():
                plans.append((stripped, [row[-1] for row in self._inner.execute('EXPLAIN QUERY PLAN ' + sql, params)]))
            return self._inner.execute(sql, params)

    return CaptureConn(conn), plans


def _seed_charts_panel_dataset(store):
    first = store.accounts.upsert_account('Main', None, True)
    second = store.accounts.upsert_account('Second', 'brand-two', False)

    t1 = store.tracks.upsert_track(
        'v1_2597', 'Song One', 'Alpha Artist', 'First Album', 200,
        album_browse_id='MPRE_one', thumbnail='/art/t1.png',
    )
    t2 = store.tracks.upsert_track(
        'v2_2597', 'Song Two', 'Beta Artist', 'Second Album', 210,
        album_browse_id='MPRE_two', thumbnail='/art/t2.png',
    )
    t3 = store.tracks.upsert_track(
        'v3_2597', 'Song Three', 'Alpha Artist', 'First Album', 190,
        album_browse_id='MPRE_one', thumbnail='/art/t3.png',
    )
    # Catalog-only non-library track (never eligible for Library Charts, #1363), even with Vibes/metadata.
    out_entry = store.tracks.upsert_track(
        'v_outside_2597', 'Outside Song', 'Outside Artist', 'Outside Album', 180,
        album_browse_id='MPRE_outside', thumbnail='/art/outside.png', library=False,
    )
    store.tracks.set_track_genre(t1, 'Dream Pop')
    store.tracks.set_track_genre(t2, 'Post-Punk')
    store.tracks.set_track_genre(t3, 'Dream Pop')
    store.tracks.set_track_genre(out_entry, 'Ambient')
    with store.conn:
        for vid, year in (('v1_2597', '1994'), ('v2_2597', '2005'), ('v3_2597', '2018'), ('v_outside_2597', '1985')):
            store.conn.execute('UPDATE track_sources SET effective_mb_year=? WHERE video_id=?', (year, vid))
        out_rid = store.tracks.recording_for_source('v_outside_2597')
        vibe_name = store.conn.execute('SELECT vibe FROM vibe_definitions LIMIT 1').fetchone()[0]
        store.conn.execute(
            "INSERT INTO recording_vibes(recording_id,vibe,score,support,source) VALUES (?,?,0.95,1.0,'heuristic')",
            (out_rid, vibe_name),
        )
        store.conn.execute("UPDATE albums SET thumbnail='/art/album1.png' WHERE id=(SELECT album_id FROM album_provider_ids WHERE provider_id='MPRE_one')")

    pl1 = store.playlists.upsert_playlist(first, 'PL_one', 'Morning Mix', 2, 'h1', NOW - 60 * 86400,
                                          thumbnail='/art/pl1.png', created_at=NOW - 100 * 86400)
    pl2 = store.playlists.upsert_playlist(first, 'PL_two', 'Night Drive', 1, 'h2', NOW - 60 * 86400,
                                          created_at=NOW - 100 * 86400)
    pl3 = store.playlists.upsert_playlist(second, 'PL_three', 'Guest List', 1, 'h3', NOW - 60 * 86400,
                                          thumbnail='/art/pl3.png', created_at=NOW - 100 * 86400)
    store.playlists.set_playlist_tracks(pl1, [t1, t3])
    store.playlists.set_playlist_tracks(pl2, [t2])
    store.playlists.set_playlist_tracks(pl3, [t2])

    k1 = store.tracks.identity_key_for_video('v1_2597')
    k2 = store.tracks.identity_key_for_video('v2_2597')
    k3 = store.tracks.identity_key_for_video('v3_2597')
    store.history.record_history_plays(first, NOW - 40 * 86400, [k1, k3], source_timezone='UTC')
    store.history.record_history_plays(first, NOW - 5 * 86400, [k1, k2], source_timezone='UTC')

    with store.conn:
        # Exact timestamp shared by play_events and player_events verifies UNION ALL collapses duplicate starts.
        store.conn.executemany(
            "INSERT INTO play_events(account_id,raw_identity_key,recording_id,video_id,played_at,playlist_ytm_id,is_generated,day) "
            "VALUES (?,?,?,?,?,?,0,'2024-03-01')",
            [
                (first, k1, store.tracks.recording_for_source('v1_2597'), 'v1_2597', NOW - 20 * 86400, 'PL_one'),
                (first, k2, store.tracks.recording_for_source('v2_2597'), 'v2_2597', NOW - 3 * 86400, 'PL_two'),
            ],
        )
        store.conn.executemany(
            "INSERT INTO player_events(account_id,kind,video_id,position,playlist_ytm_id,at,paused,muted,tab_muted,volume,playback_state) "
            "VALUES (?,?,?,?,?,?,0,0,0,1.0,?)",
            [
                (first, 'tick', 'v1_2597', 10.0, 'PL_one', NOW - 20 * 86400, None),
                (first, 'state', 'v1_2597', 0.0, 'OLAK_break', NOW - 20 * 86400 + 30.0, 'playing'),
                (first, 'tick', 'v3_2597', 12.0, 'PL_one', NOW - 20 * 86400 + 60.0, None),
                (second, 'tick', 'v2_2597', 15.0, 'PL_three', NOW - 2 * 86400, None),
            ],
        )
    return {
        'pl1': pl1, 'pl2': pl2, 'pl3': pl3,
        'a1': store.artists.resolve_exact('Alpha Artist'),
        'a2': store.artists.resolve_exact('Beta Artist'),
        'outside_artist': store.artists.resolve_exact('Outside Artist'),
        'alb_outside': store.conn.execute(
            "SELECT album_id FROM album_provider_ids WHERE provider_id='MPRE_outside'"
        ).fetchone()[0],
        'alb1': store.conn.execute(
            "SELECT album_id FROM album_provider_ids WHERE provider_id='MPRE_one'"
        ).fetchone()[0],
        'alb2': store.conn.execute(
            "SELECT album_id FROM album_provider_ids WHERE provider_id='MPRE_two'"
        ).fetchone()[0],
    }


def test_c383_indexes_and_charts_query_plans(store):
    ids = _seed_charts_panel_dataset(store)
    indexes = {
        row[0]: row[1] for row in store.conn.execute(
            "SELECT name, tbl_name FROM sqlite_master WHERE type='index'"
        )
    }
    assert indexes.get('ix_player_event_audible_playback') == 'player_events'
    assert indexes.get('ix_recordings_library_scope') == 'recordings'
    assert indexes.get('ix_track_sources_recording_year') == 'track_sources'

    capture_conn, plans = _capture_sql_plans(store.conn)
    repo = type(store.charts.repository)(SimpleNamespace(
        conn=capture_conn,
        _lock=store._lock,
        _read_only=True,
        album_tracks_table='album_tracks',
        entry_artists_table='entry_artists',
    ))

    periods, _, _ = _ticker_periods(NOW - 50 * 86400, NOW, 30)
    with store._lock:
        repo.playlist_session_starts(gap_seconds=1800)
        ps_sql, ps_plan = plans.pop()
        assert 'UNION ALL' in ps_sql
        assert any('ix_player_event_audible_playback' in line for line in ps_plan), ps_plan
        obs_start = ps_plan.index('CO-ROUTINE observations')
        obs_end = ps_plan.index('MATERIALIZE playlist_contexts')
        obs_plan = ps_plan[obs_start:obs_end]
        assert not any('MULTI-INDEX OR' in line for line in obs_plan), obs_plan
        assert not any('UNION USING TEMP B-TREE' in line for line in obs_plan), obs_plan

        for dim in ('artist', 'album', 'year', 'genre'):
            repo.ticker_distributions(dim, periods)
            _sql, plan = plans.pop()
            assert any('ix_recordings_library_scope' in line for line in plan), (dim, plan)
            assert not any('genre_catalog' in line and dim != 'genre' for line in plan), (dim, plan)
            if dim == 'year':
                assert any('ix_track_sources_recording_year' in line for line in plan), plan

        repo.corpus_distribution('playlist')
        pl_corpus_sql, pl_corpus_plan = plans.pop()
        assert 'catalog_tracks' not in pl_corpus_sql and 'genre_catalog' not in pl_corpus_sql
        assert not any('genre_catalog' in line for line in pl_corpus_plan), pl_corpus_plan

        for dim, target_ids in (('artist', [ids['a1']]), ('album', [ids['alb1']]), ('playlist', [ids['pl1']])):
            repo.ticker_thumbnails(dim, ids=target_ids)
            _sql, thumb_plan = plans.pop()
            assert not any('MATERIALIZE catalog_tracks' in line for line in thumb_plan), (dim, thumb_plan)
            assert not any('CO-ROUTINE album_tracks' in line for line in thumb_plan), (dim, thumb_plan)

        repo.album_browse_ids(ids=[ids['alb1']])
        _sql, browse_plan = plans.pop()
        assert any('SEARCH a USING INTEGER PRIMARY KEY' in line for line in browse_plan), browse_plan
        assert not any('SCAN a' in line for line in browse_plan), browse_plan


@pytest.mark.parametrize('dim', ['artist', 'album', 'year', 'genre'])
def test_ticker_distributions_match_separate_queries_and_keep_library_scope(store, dim):
    _seed_charts_panel_dataset(store)
    periods_win, _, _ = _ticker_periods(NOW - 50 * 86400, NOW, 30)
    periods_all, _, _ = _ticker_periods(NOW - 50 * 86400, NOW, None)

    for periods in (periods_win, periods_all, []):
        combined_corpus, combined_windows = store.charts.ticker_distributions(dim, periods)
        expected_corpus = store.charts.corpus_distribution(dim)
        expected_windows = {
            label: store.charts.listen_distribution(dim, since=lo, until=hi)
            for label, (lo, hi) in periods
        }
        assert combined_corpus == expected_corpus
        assert combined_windows == expected_windows

    # Out-of-scope catalog recording remains excluded even though it has metadata & Vibe score.
    all_corpus = store.charts.corpus_distribution(dim)
    if dim == 'genre':
        assert 'Ambient' not in all_corpus
    elif dim == 'year':
        assert '1980' not in all_corpus
    elif dim == 'artist':
        outside_aid = store.artists.resolve_exact('Outside Artist')
        assert f'@artist:{outside_aid}' not in all_corpus
    elif dim == 'album':
        assert all(v != 'MPRE_outside' for v in store.charts.album_browse_ids().values())


def test_playlist_session_all_and_scoped_metadata_preserve_exact_parity(store):
    ids = _seed_charts_panel_dataset(store)

    # Sessions: pl1 has 2 sessions separated by OLAK_break; pl2 and pl3 have 1 session each.
    assert store.charts.get_playlist_playback_stats() == {
        ids['pl1']: (NOW - 20 * 86400 + 60.0, 2),
        ids['pl2']: (NOW - 3 * 86400, 1),
        ids['pl3']: (NOW - 2 * 86400, 1),
    }
    starts = store.charts.playlist_session_starts()
    assert len(starts) == 4

    # Scoped helpers match subsets of unfiltered calls and exclude non-library albums.
    assert store.charts.ticker_thumbnails('artist', ids=[ids['a1'], ids['outside_artist']]) == {
        f"@artist:{ids['a1']}": '/art/t1.png',
    }
    assert store.charts.ticker_thumbnails('album', ids=[ids['alb1'], ids['alb2'], ids['alb_outside']]) == {
        f"@album:{ids['alb1']}": '/art/album1.png',
        f"@album:{ids['alb2']}": '/art/t2.png',
    }
    assert store.charts.ticker_thumbnails('playlist', ids=[ids['pl1'], ids['pl2']]) == {
        f"@playlist:{ids['pl1']}": '/art/pl1.png',
        f"@playlist:{ids['pl2']}": '/art/t2.png',
    }
    assert store.charts.album_browse_ids(ids=[ids['alb1'], ids['alb_outside']]) == {
        f"@album:{ids['alb1']}": 'MPRE_one',
    }
    assert store.charts.album_labels(ids=[ids['alb2']]) == {f"@album:{ids['alb2']}": 'Second Album'}
    assert store.charts.artist_labels(ids=[ids['a2']]) == {f"@artist:{ids['a2']}": 'Beta Artist'}
    assert store.charts.playlist_labels(ids=[ids['pl3']]) == {f"@playlist:{ids['pl3']}": 'Guest List'}
    assert store.charts.ticker_thumbnails('artist', ids=[]) == {}
    assert store.charts.album_browse_ids(ids=[]) == {}
    assert store.charts.playlist_labels(ids=[]) == {}


def test_charts_panel_endpoints_render_all_views_and_windows(store):
    ids = _seed_charts_panel_dataset(store)
    app = create_app(store, lambda: {}, now_fn=lambda: NOW, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        for window in ('all', '90d'):
            artists_res = client.get(f'/charts/panel?view=artists&window={window}')
            assert artists_res.status_code == 200
            assert 'Alpha Artist' in artists_res.text and 'Outside Artist' not in artists_res.text

            albums_res = client.get(f'/charts/panel?view=albums&window={window}')
            assert albums_res.status_code == 200
            assert 'First Album' in albums_res.text and 'MPRE_one' in albums_res.text
            assert 'Outside Album' not in albums_res.text

            playlists_res = client.get(f'/charts/panel?view=playlists&window={window}')
            assert playlists_res.status_code == 200
            assert f'/playlist/{ids["pl1"]}' in playlists_res.text
            assert 'Morning Mix' in playlists_res.text

            years_res = client.get(f'/charts/panel?view=years&window={window}')
            assert years_res.status_code == 200
            assert '1990s' in years_res.text and '1980s' not in years_res.text

            genres_res = client.get(f'/charts/panel?view=genres&window={window}')
            assert genres_res.status_code == 200
            assert 'Dream Pop' in genres_res.text and 'Ambient' not in genres_res.text

            songs_res = client.get(f'/charts/panel?view=songs&window={window}')
            assert songs_res.status_code == 200
            assert 'Song One' in songs_res.text
