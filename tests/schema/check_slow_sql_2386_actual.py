"""Verify #2386 query plans, exact output parity, and timings on a private actual-library snapshot."""
from contextlib import closing
import json
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.repos import genre_identity
from yt_playlist.repos.album_queries import FETCH_STATE
from yt_playlist.repos.music_api import MusicAPIRepo


def _timed(fn):
    started = time.perf_counter()
    result = fn()
    return result, round((time.perf_counter() - started) * 1000.0, 3)


def test_actual_library_slow_sql_parity_and_timings():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')

    store = Store(path)
    with closing(store.conn) as conn:
        store.init_schema()
        timings_ms = {}

        # 1. Verify ix_recording_aliases_recording exists and is used without SCAN recording_aliases.
        indexes = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='recording_aliases'"
            )
        }
        assert 'ix_recording_aliases_recording' in indexes
        plan = [
            row[-1] for row in conn.execute(
                'EXPLAIN QUERY PLAN SELECT alias FROM recording_aliases WHERE recording_id=? '
                'UNION SELECT identity_key FROM recordings WHERE id=?',
                (1, 1),
            )
        ]
        assert any('ix_recording_aliases_recording' in line for line in plan), plan
        assert not any('SCAN recording_aliases' in line for line in plan), plan

        sample_rid = conn.execute('SELECT id FROM recordings WHERE redirect_recording_id IS NULL LIMIT 1').fetchone()[0]
        _, timings_ms['listening_keys'] = _timed(lambda: store.recording_keys.repository.listening_keys(sample_rid))

        # 2. RecapRepo.full_album_tracks parity & timing vs legacy album_tracks view query.
        sort_key = lambda row: (row['id'], row['track_key'] or '')
        legacy_albums, timings_ms['full_album_tracks_legacy_view'] = _timed(
            lambda: [
                dict(row) for row in conn.execute(
                    f"SELECT a.id,a.title,a.artist,a.thumbnail,p.provider_id browse_id, "
                    f"COALESCE(r.identity_key,at.legacy_track_key) track_key FROM {FETCH_STATE} f "
                    "JOIN albums a ON a.id=f.album_id "
                    "JOIN album_provider_ids p ON p.album_id=a.id AND p.provider='youtube' AND p.is_primary=1 "
                    "JOIN album_tracks at ON at.album_id=a.id AND at.is_full=1 "
                    "LEFT JOIN track_sources e ON e.id=at.entry_id "
                    "LEFT JOIN recordings r ON r.id=COALESCE(e.recording_id,at.recording_id) WHERE f.complete=1"
                )
            ]
        )
        new_albums, timings_ms['full_album_tracks_direct'] = _timed(store.recap.repository.full_album_tracks)
        assert sorted(new_albums, key=sort_key) == sorted(legacy_albums, key=sort_key)

        # 3. PlaylistRepo.playback_context_entries parity & timing vs MusicAPIRepo.member_sources across largest playlists.
        playlist_ids = [
            row[0] for row in conn.execute(
                'SELECT id FROM playlists WHERE is_current=1 ORDER BY track_count DESC, id LIMIT 5'
            )
        ]
        music_api = MusicAPIRepo(store)
        member_total_ms = 0.0
        context_total_ms = 0.0
        for pid in playlist_ids:
            members, ms_m = _timed(lambda pid=pid: music_api.member_sources('playlist', pid))
            entries, ms_c = _timed(lambda pid=pid: store.playlists.playback_context_entries(pid))
            member_total_ms += ms_m
            context_total_ms += ms_c
            expected_entries = [
                {
                    'id': m['occurrence_id'],
                    'recording_id': m['recording_id'],
                    **m['metadata'],
                    'youtube_ids': [s['video_id'] for s in m['sources'] if s.get('video_id')],
                }
                for m in members
            ]
            assert entries == expected_entries
        timings_ms['member_sources_top5_playlists_total'] = round(member_total_ms, 3)
        timings_ms['playback_context_entries_top5_playlists_total'] = round(context_total_ms, 3)

        # 4. GenreRepo epoch caches parity & timing.
        collected_cold, timings_ms['all_genres_cold'] = _timed(store.genres.all_genres)
        collected_warm, timings_ms['all_genres_warm'] = _timed(store.genres.all_genres)
        assert collected_warm == collected_cold

        pairs = [(g, genre_identity.normalize(g)) for g in collected_cold]
        sql_axes, timings_ms['axis_match_rows_sql'] = _timed(lambda: genre_identity.axis_match_rows(conn, pairs))
        cached_axes_cold, timings_ms['axis_matches_cold'] = _timed(lambda: store.genres.repository.axis_matches(pairs))
        cached_axes_warm, timings_ms['axis_matches_warm'] = _timed(lambda: store.genres.repository.axis_matches(pairs))
        assert cached_axes_cold == sql_axes
        assert cached_axes_warm == sql_axes

        wl_cold, timings_ms['get_genre_whitelist_cold'] = _timed(store.genres.get_genre_whitelist)
        wl_warm, timings_ms['get_genre_whitelist_warm'] = _timed(store.genres.get_genre_whitelist)
        assert wl_warm == wl_cold

        mf_cold, timings_ms['matcher_facts_cold'] = _timed(store.genres.repository.matcher_facts)
        mf_warm, timings_ms['matcher_facts_warm'] = _timed(store.genres.repository.matcher_facts)
        assert mf_warm == mf_cold

        # 5. ArtistRepo alias_rows / resolve_many cold vs warm timing.
        artist_names = [
            row[0] for row in conn.execute(
                'SELECT DISTINCT name FROM artists WHERE redirect_artist_id IS NULL AND name<>"" LIMIT 150'
            )
        ]
        res_cold, timings_ms['artists_resolve_many_150_cold'] = _timed(
            lambda: store.artists.resolve_many([n.upper() for n in artist_names])
        )
        res_warm, timings_ms['artists_resolve_many_150_warm'] = _timed(
            lambda: store.artists.resolve_many([n.upper() for n in artist_names])
        )
        assert res_warm == res_cold

        # 6. LocalSourcesRepo.local_youtube_metadata_sources & TrackRepo.recording_matching_inputs.
        sample_video_row = conn.execute(
            'SELECT video_id FROM track_sources WHERE video_id IS NOT NULL LIMIT 1'
        ).fetchone()
        all_meta, timings_ms['local_youtube_metadata_sources_all'] = _timed(
            store.tracks.local_sources.local_youtube_metadata_sources
        )
        if sample_video_row:
            vid = sample_video_row[0]
            scoped_meta, timings_ms['local_youtube_metadata_sources_single_video'] = _timed(
                lambda: store.tracks.local_sources.local_youtube_metadata_sources(vid)
            )
            by_vid = [r for r in all_meta if r['source_type'] == 'local' or r['video_id'] == vid]
            assert scoped_meta == by_vid

        _, timings_ms['recording_matching_inputs'] = _timed(store.tracks.repository.recording_matching_inputs)

        # 7. RecCandidatesRepo revisit_candidates & comfort_candidates, RecModelRepo recent_liked_with_ts.
        now = time.time()
        revisit, timings_ms['revisit_candidates'] = _timed(lambda: store.rec_candidates.revisit_candidates(now))
        comfort, timings_ms['comfort_candidates'] = _timed(lambda: store.rec_candidates.comfort_candidates(now))
        liked_50, timings_ms['recent_liked_with_ts_limit50'] = _timed(
            lambda: store.rec_model.repository.recent_liked_with_ts(limit=50)
        )
        liked_all, timings_ms['recent_liked_with_ts_all'] = _timed(
            store.rec_model.repository.recent_liked_with_ts
        )
        assert liked_50 == liked_all[:50]

        # 8. History.reconcile_spotify first pass vs gated repeat pass.
        _, timings_ms['reconcile_spotify_first'] = _timed(
            lambda: store.history.reconcile_spotify(store.tracks.recording_matcher)
        )
        _, timings_ms['reconcile_spotify_repeat_gated'] = _timed(
            lambda: store.history.reconcile_spotify(store.tracks.recording_matcher)
        )

        report['counts'] = {
            'full_album_tracks': len(new_albums),
            'top5_playlists_checked': len(playlist_ids),
            'collected_genres': len(collected_cold),
            'artists_tested': len(artist_names),
            'youtube_metadata_sources': len(all_meta),
            'revisit_candidates': len(revisit),
            'comfort_candidates': len(comfort),
            'liked_total': len(liked_all),
        }
        report['timings_ms'] = timings_ms
        report_file('slow_sql_2386_report.json').write_text(json.dumps(report, indent=2, sort_keys=True))
