"""Verify #2593 Library page SQL optimization, query plans, gzip compression, and #1363 Library scope parity."""
from fastapi import FastAPI
from fastapi.responses import Response, StreamingResponse
from fastapi.testclient import TestClient

from yt_playlist.repos import artist_catalog, listening_writes as listening, source_metadata
from yt_playlist.web.app import _SafeGZipMiddleware, create_app


def _capture_queries(conn, operation):
    captured = []

    class Proxy:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def execute(self, sql, params=()):
            plan = [row[-1] for row in self._inner.execute('EXPLAIN QUERY PLAN ' + sql, params)]
            captured.append((sql, plan))
            return self._inner.execute(sql, params)

    result = operation(Proxy(conn))
    return result, captured


def test_library_pages_album_and_artist_queries_preserve_parity_and_drop_unused_work(store):
    from yt_playlist.repos import library_pages

    account = store.accounts.upsert_account('Main', None, True)
    other = store.accounts.upsert_account('Other', 'brand2', False)
    with store.conn:
        listening.calendar(store.conn, account, 'UTC')
        listening.calendar(store.conn, other, 'UTC')

    pid = store.playlists.upsert_playlist(account, 'PL1', 'Owned Playlist', 0, 'h', 0)

    # Album B_ALB: song 1 has empty thumbnail (must be skipped in favor of song 2 thumbnail),
    # multi-credit artists, organic + calendar + generated plays.
    e1 = store.tracks.upsert_track(
        'v1', 'A-First', 'Feat Main', 'Album One', 180,
        thumbnail='', album_browse_id='B_ALB',
    )
    e2 = store.tracks.upsert_track(
        'v2', 'Z-Second', 'Feat Main', 'Album One', 200,
        thumbnail='https://img/album1-z', album_browse_id='B_ALB',
    )
    # Unavailable track included when playable_only=False and excluded when playable_only=True.
    e_unavail = store.tracks.upsert_track(
        'v3', 'M-Unavail', 'Feat Main', 'Album One', 210,
        available=False, thumbnail='https://img/unavail', album_browse_id='B_ALB',
    )
    store.playlists.set_playlist_tracks(pid, [e1, e2, e_unavail])

    # Non-Library discovery track with heavy listening/metadata MUST stay excluded (#1363).
    outside_key = store.tracks.observe_track(
        'v_outside_2593', 'Outside Track', 'Outside Discovery Artist', album='Outside Album', duration_s=190
    )

    # Local-only artist & album
    with store.conn:
        guest_aid = artist_catalog.ensure(store.conn, 'Alpha Guest')
        store.conn.execute(
            "INSERT INTO entry_artists VALUES (?, 1, ?, 'Alpha Guest', 'fixture')",
            (e1, guest_aid),
        )
        local_aid = artist_catalog.ensure(store.conn, 'Local Creator')
        local_alb_id = store.conn.execute(
            "INSERT INTO albums(title, artist, metadata_rank) VALUES ('Local Tape', 'Local Creator', 1) RETURNING id"
        ).fetchone()[0]
        store.conn.execute(
            "INSERT INTO album_provider_ids(album_id, provider, provider_id, is_primary) VALUES (?, 'local', 'local:tape', 1)",
            (local_alb_id,),
        )
        store.conn.execute(
            "INSERT INTO album_artists(album_id, position, artist_id, credit) VALUES (?, 0, ?, 'Local Creator')",
            (local_alb_id, local_aid),
        )
        r_loc = store.conn.execute(
            "INSERT INTO recordings(identity_key, title, artist, effective_title, effective_artist, has_saved_source) "
            "VALUES ('local song|local creator', 'Local Song', 'Local Creator', 'Local Song', 'Local Creator', 1) RETURNING id"
        ).fetchone()[0]
        e_loc = store.conn.execute(
            "INSERT INTO track_sources(recording_id, video_id, title, artist, album, thumbnail, "
            "source_type, local_id, local_root, local_path, local_present, available, library_origin) "
            "VALUES (?, NULL, 'Local Song', 'Local Creator', 'Local Tape', 'https://img/local', "
            "'local', 'loc-2593', '/music', 'song.flac', 1, 1, 'local_music') RETURNING id",
            (r_loc,),
        ).fetchone()[0]
        source_metadata.refresh_entries(store.conn, [e_loc])
        store.conn.execute(
            "INSERT INTO entry_artists VALUES (?, 0, ?, 'Local Creator', 'fixture')",
            (e_loc, local_aid),
        )
        store.conn.execute(
            "INSERT INTO album_item_observations(album_id, entry_id, recording_id, provider) VALUES (?, ?, ?, 'local')",
            (local_alb_id, e_loc, r_loc),
        )

    # Saved-album-only artist with NO library tracks in playlists/local files.
    store.collection.add_saved_album({
        'browse': 'B_SAVED_ONLY',
        'title': 'Saved Only Album',
        'artist': 'Saved Only Artist',
        'thumbnail': 'https://img/saved-only',
    })

    k1 = store.tracks.catalog_subject(e1)['identity_key']
    k2 = store.tracks.catalog_subject(e2)['identity_key']
    day1, day2, day3 = 86400, 2 * 86400, 3 * 86400
    # k1: 1 exact organic play on day1 + 1 coarse play on day2 + 1 second account coarse on day1
    store.history.record_play_event(account, k1, 'v1', day1 + 100, source_timezone='UTC', context_choice=False)
    store.history.record_history_plays(account, day2, [(k1, 'today')], source_timezone='UTC')
    store.history.record_history_plays(other, day1, [(k1, 'today')], source_timezone='UTC')
    # k2: generated-only exact play MUST NOT count toward eligible listening_day_counts
    store.history.record_play_event(account, k2, 'v2', day3 + 100, source_timezone='UTC', context_choice=True)
    # Local track + non-Library track plays
    store.history.record_history_plays(
        account, day1, [('local song|local creator', 'today'), (outside_key, 'today')], source_timezone='UTC'
    )

    for playable_only in (False, True):
        albums, album_captured = _capture_queries(
            store.conn,
            lambda proxy: library_pages.album_rows(
                proxy,
                album_tracks=store.collection.repository.album_tracks_table,
                playable_only=playable_only,
            ),
        )
        artists, artist_captured = _capture_queries(
            store.conn,
            lambda proxy: library_pages.artist_rows(
                proxy,
                album_tracks=store.collection.repository.album_tracks_table,
                entry_artists=store.collection.repository.entry_artists_table,
                playable_only=playable_only,
            ),
        )

        by_album = {row['browse']: row for row in albums}
        assert set(by_album) == {'B_ALB', 'local:tape'}
        assert by_album['B_ALB']['plays'] == 3
        assert by_album['B_ALB']['songs'] == (2 if playable_only else 3)
        assert by_album['B_ALB']['n_pls'] == 1
        assert by_album['B_ALB']['thumb'] == ('https://img/album1-z' if playable_only else 'https://img/unavail')
        assert by_album['local:tape']['plays'] == 1
        assert by_album['local:tape']['songs'] == 1

        by_artist = {row['artist']: row for row in artists}
        assert 'Outside Discovery Artist' not in by_artist
        assert 'Alpha Guest' in by_artist
        assert 'Local Creator' in by_artist
        if playable_only:
            assert 'Saved Only Artist' not in by_artist
        else:
            assert by_artist['Saved Only Artist']['thumbnail'] == 'https://img/saved-only'
            assert by_artist['Saved Only Artist']['n_albums'] == 1
            assert by_artist['Saved Only Artist']['songs'] == 0
        # e1 has thumbnail='', so Feat Main picks e_unavail when playable_only=False and e2 when True.
        assert by_artist['Feat Main']['thumbnail'] == (
            'https://img/album1-z' if playable_only else 'https://img/unavail'
        )
        assert by_artist['Feat Main']['plays'] == 3
        assert by_artist['Feat Main']['songs'] == (2 if playable_only else 3)
        assert by_artist['Alpha Guest']['plays'] == 3
        assert by_artist['Alpha Guest']['songs'] == 1

        # Verify query structure and EXPLAIN QUERY PLAN read listening_day_counts directly
        # without per-key listening_views materialization or correlated scalar scans.
        unused_ctes = (
            'requested_listening_keys',
            'requested_listening_subjects',
            'recent_play_event_subjects',
            'recent_listening_observation_subjects',
            'recent_listening_evidence',
            'recent_eligible_listening_evidence',
            'recent_listening_days',
            'recent_listening_daily_items',
            'recent_listening_daily_snapshots',
            'recent_listening_activity',
            'recent_listening_day_counts',
        )
        assert len(album_captured) == 1
        album_sql, album_plan = album_captured[0]
        album_plan_text = '\n'.join(album_plan)
        for name in unused_ctes:
            assert name not in album_sql
            assert name not in album_plan_text
        assert 'FROM listening_day_counts' in album_sql
        assert album_plan_text.count('SCAN covers') == 1
        assert '(SELECT thumbnail FROM covers' not in album_sql

        assert len(artist_captured) == 1
        artist_sql, artist_plan = artist_captured[0]
        artist_plan_text = '\n'.join(artist_plan)
        for name in unused_ctes:
            assert name not in artist_sql
            assert name not in artist_plan_text
        assert 'FROM listening_day_counts' in artist_sql
        assert 'SELECT artist FROM artist_tracks' not in artist_sql
        assert 'SELECT thumbnail FROM artist_tracks' not in artist_sql
        assert 'SELECT artist FROM saved_artists' not in artist_sql
        assert 'SELECT thumbnail FROM saved_artists' not in artist_sql
        assert 'FROM playlist_members p WHERE p.entry_id=s.id' not in artist_sql


def test_library_pages_gzip_html_and_skip_sse_and_audio(store):
    account = store.accounts.upsert_account('Main', None, True)
    pid = store.playlists.upsert_playlist(account, 'PL1', 'Owned Playlist', 0, 'h', 0)
    entry = store.tracks.upsert_track(
        'v1', 'Song One', 'Compress Artist', 'Compress Album', 180,
        thumbnail='https://img/compress', album_browse_id='B_COMP',
    )
    store.playlists.set_playlist_tracks(pid, [entry])

    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        for path, expected in (('/artists', 'Compress Artist'), ('/albums', 'Compress Album')):
            resp = client.get(path, headers={'Accept-Encoding': 'gzip'})
            assert resp.status_code == 200
            assert resp.headers.get('content-encoding') == 'gzip'
            assert expected in resp.text

    probe = FastAPI()

    @probe.get('/sse')
    def sse():
        return StreamingResponse(iter([b'data: ' + b'x' * 2048 + b'\n\n']), media_type='text/event-stream')

    @probe.get('/audio')
    def audio():
        return Response(content=b'R' * 4096, media_type='audio/wav')

    probe.add_middleware(_SafeGZipMiddleware, minimum_size=100, compresslevel=5)
    with TestClient(probe, base_url='http://localhost') as client:
        sse_resp = client.get('/sse', headers={'Accept-Encoding': 'gzip'})
        assert sse_resp.status_code == 200
        assert 'content-encoding' not in sse_resp.headers
        assert len(sse_resp.content) > 2000

        audio_resp = client.get('/audio', headers={'Accept-Encoding': 'gzip'})
        assert audio_resp.status_code == 200
        assert 'content-encoding' not in audio_resp.headers
        assert audio_resp.content == b'R' * 4096
