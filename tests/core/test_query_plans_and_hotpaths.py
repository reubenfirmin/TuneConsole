"""Regression tests for #2233: SQL query plans, migration 290 indexes, #1363 scope, N+1 batching, and rec/ CPU hotspots."""
import json
import sqlite3

import pytest

from yt_playlist.rec import group_neighbors, group_similarity, listening_calculations
from yt_playlist.repos import live_group_queries, recording_relationships
from yt_playlist.web import artist_links


def _plan_lines(conn, sql, params=()):
    return [row[-1] for row in conn.execute(f'EXPLAIN QUERY PLAN {sql}', params).fetchall()]


def test_migration_290_indexes_present_and_duplicates_removed(store):
    indexes = {
        row[0] for row in store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        ).fetchall()
    }
    expected_added = {
        'ix_rec_feedback_recording',
        'ix_item_ratings_recording',
        'ix_spotify_history_artist',
        'ix_albums_title_nocase',
        'ix_album_item_observations_provider',
    }
    assert expected_added <= indexes
    assert 'ix_youtube_recording' not in indexes
    assert 'idx_genre_alias_genre' not in indexes
    assert 'ix_entries_recording' in indexes
    assert 'ix_genre_alias_owner' in indexes

    # Verify SQLite uses each new index for its targeted predicate.
    assert any('ix_rec_feedback_recording' in line for line in _plan_lines(
        store.conn, 'SELECT rowid FROM rec_feedback WHERE recording_id=?', (1,)))
    assert any('ix_item_ratings_recording' in line for line in _plan_lines(
        store.conn, 'SELECT video_id FROM item_ratings WHERE recording_id=?', (1,)))
    assert any('ix_spotify_history_artist' in line for line in _plan_lines(
        store.conn, 'SELECT rowid FROM spotify_history_listens WHERE artist_id=?', (1,)))
    assert any('ix_albums_title_nocase' in line for line in _plan_lines(
        store.conn, 'SELECT id FROM albums WHERE title=? COLLATE NOCASE', ('Test',)))
    assert any('ix_album_item_observations_provider' in line for line in _plan_lines(
        store.conn, "SELECT album_id,entry_id FROM album_item_observations WHERE provider='local'"))


def test_rewritten_sql_plans_avoid_full_table_scans(store):
    store.tracks.upsert_track('vid_plan_1', 'Plan Track', 'Plan Artist')
    rid = store.tracks.recording_for_source('vid_plan_1')
    assert rid is not None

    # 1. recording_for_source UNION ALL avoids SCAN track_sources (uses both video_id and partial local_id indexes)
    plan = _plan_lines(
        store.conn,
        'SELECT COALESCE(r.redirect_recording_id,r.id) FROM ('
        'SELECT recording_id FROM track_sources WHERE video_id=? '
        'UNION ALL '
        "SELECT recording_id FROM track_sources WHERE source_type='local' AND local_id=?"
        ') s JOIN recordings r ON r.id=s.recording_id LIMIT 1',
        ('vid_plan_1', 'vid_plan_1'),
    )
    assert not any('SCAN track_sources' in line for line in plan), plan
    assert any('ix_track_source_local_id' in line for line in plan), plan

    # 2. target_recordings CTE avoids SCAN recordings
    plan = _plan_lines(
        store.conn,
        'WITH target_recordings(id) AS ('
        'SELECT id FROM recordings WHERE id=? AND redirect_recording_id IS NULL '
        'UNION ALL SELECT id FROM recordings WHERE redirect_recording_id=?) '
        'SELECT s.video_id FROM target_recordings tr '
        'JOIN track_sources s ON s.recording_id=tr.id',
        (rid, rid),
    )
    assert not any('SCAN recordings' in line for line in plan), plan
    assert any('ix_recordings_redirect_target' in line for line in plan), plan

    # 3. recording_relationships.detail avoids SCAN recording_relationships and SCAN recordings
    current = recording_relationships.CURRENT
    plan = _plan_lines(
        store.conn,
        f'''WITH target_recordings(id) AS MATERIALIZED (
            SELECT id FROM recordings WHERE id=? AND redirect_recording_id IS NULL
            UNION ALL SELECT id FROM recordings WHERE redirect_recording_id=?
        ), matched_ids(id) AS (
            SELECT l.id FROM target_recordings tr
            CROSS JOIN recording_relationships l ON l.recording_id=tr.id WHERE {current}
            UNION
            SELECT l.id FROM target_recordings tr
            CROSS JOIN recording_relationships l ON l.related_recording_id=tr.id
            WHERE l.related_recording_id IS NOT NULL AND {current}
        )
        SELECT l.id FROM matched_ids m CROSS JOIN recording_relationships l ON l.id=m.id''',
        (rid, rid),
    )
    assert not any('SCAN recordings' in line for line in plan), plan
    assert not any('SCAN l' in line or 'SCAN recording_relationships' in line for line in plan), plan

    # 4. require_current_recordings checks only requested IDs
    live_group_queries.require_current_recordings(store.conn, [rid])
    with pytest.raises(ValueError, match='deleted or merged'):
        live_group_queries.require_current_recordings(store.conn, [rid, 999999])

    # 5. metadata_file_writes.references() uses partial index ix_collection_selected_metadata
    plan = _plan_lines(
        store.conn,
        'WITH wanted(mkey,rev) AS (VALUES (?,?),(?,?)) '
        'SELECT w.mkey,w.rev,c.file_address,c.content_digest,c.byte_size '
        'FROM wanted w CROSS JOIN collection_file_writes c '
        "WHERE c.kind='runtime-metadata' AND c.selected=1 "
        'AND c.metadata_owner_key=w.mkey AND c.owner_id->>0=? AND c.owner_id->>2=w.rev',
        ('k1', '1', 'k2', '2', 'conflicts'),
    )
    assert any('ix_collection_selected_metadata' in line for line in plan), plan
    assert not any('ix_collection_file_address' in line for line in plan), plan
    from yt_playlist.repos import metadata_file_writes
    assert metadata_file_writes.references(store.conn, 'conflicts', [((1,), 1), ((2,), None)]) == {
        ((1,), 1): None, ((2,), None): None}


def test_charts_recording_library_scope_excludes_scored_out_of_scope_catalog_recording(store):
    account = store.accounts.upsert_account('Main', None, True)
    # In-library recording
    lib_entry = store.tracks.upsert_track('vid_lib_1', 'Library Song', 'Library Artist',
                                          thumbnail='https://img/lib.jpg', library=True)
    store.tracks.set_track_genre(lib_entry, 'Electronic')
    lib_rid = store.tracks.recording_for_source('vid_lib_1')

    # Out-of-scope catalog-only recording (library=False, no saved source, no eligible listen)
    cat_entry = store.tracks.upsert_track('vid_cat_1', 'Catalog Only Song', 'Catalog Artist',
                                          thumbnail='https://img/cat.jpg', library=False)
    store.tracks.set_track_genre(cat_entry, 'Jazz')
    cat_rid = store.tracks.recording_for_source('vid_cat_1')
    # Add a Vibe score to the out-of-scope catalog recording to confirm scoring never admits it to Library.
    vibe_name = store.conn.execute('SELECT vibe FROM vibe_definitions LIMIT 1').fetchone()[0]
    store.conn.execute(
        "INSERT INTO recording_vibes(recording_id,vibe,score,support,source) VALUES (?,?,0.9,1.0,'heuristic')",
        (cat_rid, vibe_name))
    store.conn.commit()

    genres = store.charts.corpus_distribution('genre')
    assert genres.get('Electronic') == 1
    assert 'Jazz' not in genres

    # Record a listening day for the Library song (not the catalog-only song)
    lib_key = store.tracks.identity_key_for_video('vid_lib_1')
    store.history.record_play_event(account, lib_key, 'vid_lib_1', 1_700_000_000.0)
    top = store.charts.top_tracks(limit=10)
    assert [row['recording_id'] for row in top] == [lib_rid]
    assert cat_rid not in {row['recording_id'] for row in top}

    activity = store.charts.story_activity(since=0)
    assert 'Library Artist' in activity['artist']
    assert 'Catalog Artist' not in activity['artist']


def test_batch_writes_and_batched_repo_helpers_preserve_behavior(store):
    account = store.accounts.upsert_account('Main', None, True)
    # Create Liked Music playlist
    lm_id = store.playlists.upsert_playlist(account, 'LM', 'Liked Music', 0, 'h0', 100.0)

    # Batch 10 track upserts inside batch_writes()
    with store.tracks.batch_writes():
        entries = [
            store.tracks.upsert_track(f'vid_b_{i}', f'Batch Song {i}', f'Batch Artist {i}', library=True)
            for i in range(10)
        ]
    assert len(entries) == 10

    # track_ids_for_videos batched lookup
    mapped = store.tracks.track_ids_for_videos([f'vid_b_{i}' for i in range(10)] + ['missing_vid'])
    assert len(mapped) == 10
    assert 'missing_vid' not in mapped
    for i, entry in enumerate(entries):
        assert mapped[f'vid_b_{i}'] == entry

    # snapshot_track_facts batched lookup + missing validation
    facts = store.playlists.repository.snapshot_track_facts(entries[:3])
    assert [row['id'] for row in facts] == entries[:3]
    with pytest.raises(ValueError, match='Unknown track reference'):
        store.playlists.repository.snapshot_track_facts([entries[0], 999999])

    # set_songs_liked batch update
    store.playlists.set_songs_liked(account, {f'vid_b_{i}': (i < 5) for i in range(10)})
    lm_tracks = store.playlists.get_playlist_track_ids(lm_id)
    assert set(lm_tracks) == set(entries[:5])
    store.playlists.set_songs_liked(account, {'vid_b_0': False, 'vid_b_5': True})
    lm_tracks = store.playlists.get_playlist_track_ids(lm_id)
    assert set(lm_tracks) == set(entries[1:6])

    # get_playlists_track_keys matches per-playlist get_playlist_track_keys
    pl2 = store.playlists.upsert_playlist(account, 'PL_2', 'Second', 0, 'h1', 100.0)
    store.playlists.set_playlist_tracks(pl2, entries[6:9])
    batched = store.playlists.get_playlists_track_keys([lm_id, pl2])
    assert batched[lm_id] == store.playlists.get_playlist_track_keys(lm_id)
    assert batched[pl2] == store.playlists.get_playlist_track_keys(pl2)

    # radio_navigation batches video credits
    state = {'directions': [{'tracks': [{'video_id': f'vid_b_{i}', 'artist': f'Batch Artist {i}'} for i in range(4)]}]}
    enriched = artist_links.radio_navigation(state, store.artists)
    for idx, song in enumerate(enriched['directions'][0]['tracks']):
        assert song['artist_links']
        assert song['artist_links'][0]['name'] == f'Batch Artist {idx}'


def test_rec_cpu_hotspots_preserve_exact_semantics():
    # 1. group_similarity: _sound_likeness (half-time tempo) & _vibe_likeness & Similarity.pairs
    dims = group_similarity.DIMENSIONS
    tempo_idx = dims.index('tempo')
    v_a = [0.5] * len(dims)
    v_b = [0.5] * len(dims)
    # 70 BPM vs 140 BPM -> half-time equivalent (30 + 270 * v)
    v_a[tempo_idx] = (70 - 30) / 270
    v_b[tempo_idx] = (140 - 30) / 270
    sup = tuple(1.0 for _ in dims)
    rec_a = group_similarity.Recording('k1', 'rock', 'rock', 2000, tuple(v_a), sup, 'v1')
    rec_b = group_similarity.Recording('k2', 'rock', 'rock', 2000, tuple(v_b), sup, 'v1')
    assert rec_a.known
    sound_score, sound_sup = group_similarity._sound_likeness(rec_a, rec_b)
    assert sound_score == pytest.approx(1.0)
    assert sound_sup > 0

    la = group_similarity.likeness_recording(
        rec_a, vibe_fits={'focus': {'score': 0.8, 'support': 1.0, 'source': 'audio_measurement'},
                          'night': {'score': 0.6, 'support': 0.5, 'source': 'audio_measurement'}})
    lb = group_similarity.likeness_recording(
        rec_b, vibe_fits={'focus': {'score': 0.7, 'support': 0.8, 'source': 'audio_measurement'},
                          'uplift': {'score': 0.9, 'support': 1.0, 'source': 'audio_measurement'}})
    vibe_score, vibe_sup = group_similarity._vibe_likeness(la.measured_vibes, lb.measured_vibes)
    assert vibe_score == pytest.approx(0.7)
    assert vibe_sup == pytest.approx(0.8)
    pair = group_similarity.likeness_pair(la, lb)
    assert 'measured_vibe' in pair.evidence
    assert 'independent_sound' in pair.evidence

    sim = group_similarity.Similarity([rec_a, rec_b])
    scores, supports = sim.pairs(0, [1])
    assert scores[0] == pytest.approx(1.0)
    assert supports[0] > 0

    # 2. group_neighbors: bisect_left lookup + bounded deterministic candidates
    rows = [
        group_similarity.likeness_recording(
            group_similarity.Recording(f'key:{i:04d}', 'rock', 'rock', None, tuple(v_a), sup, 'v1'),
            artist=1, albums=('alb1',), playlists=('pl1',))
        for i in range(300)
    ]
    indexer = group_neighbors.NeighborIndex(rows)
    cands = indexer.candidates(0, cursor=0)
    assert len(cands) <= group_neighbors.MAX_CANDIDATES
    assert 0 not in cands
    assert cands == indexer.candidates(0, cursor=0)

    graph = group_neighbors.build(rows[:5])
    assert group_neighbors.recording_neighbors(graph, 'key:0000')
    assert group_neighbors.recording_neighbors(graph, 'key:0004')
    assert group_neighbors.recording_neighbors(graph, 'key:9999') == []
    assert group_neighbors.recording_neighbors(graph, 'aaa') == []

    # 3. listening_calculations.partition: single-pass JSON matches schema & decodes cleanly
    payload = {
        'schema': listening_calculations.SCHEMA,
        'built_at': 1000.0,
        'today': '2026-01-15',
        'timezone': 'UTC',
        'columns': ['day', 'key', 'plays'],
        'retained': True,
        'discovery_start': '2025-01-01',
        'catalog': {
            'k1': {'cohort': 'core', 'title': 'Song 1'},
            'k2': {'cohort': 'fresh', 'title': 'Song 2'},
            'k3': {'title': 'No cohort'},
        },
        'rows': [
            ['2026-01-01', 'k1', 2],
            ['2026-01-02', 'k2', 1],
            ['2026-01-03', 'k3', 1],
            ['2026-02-01', 'k1', 3],
        ],
    }
    chunks, manifest = listening_calculations.partition(payload)
    assert manifest['available'] is True
    assert len(manifest['chunks']) == 2
    decoded = [json.loads(chunks[ref['key']]) for ref in manifest['chunks']]
    assert decoded[0]['rows'] == [['2026-01-01', 'k1', 2], ['2026-01-02', 'k2', 1], ['2026-01-03', 'k3', 1]]
    assert decoded[0]['catalog'] == {'k1': {'cohort': 'core'}, 'k2': {'cohort': 'fresh'}}
    assert decoded[1]['rows'] == [['2026-02-01', 'k1', 3]]
    assert decoded[1]['catalog'] == {'k1': {'cohort': 'core'}}
    for ref in manifest['chunks']:
        assert ref['bytes'] == len(chunks[ref['key']].encode())
