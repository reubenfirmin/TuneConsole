"""Regression and parity tests for #2386 slow SQL fixes, snapshot reads, and worker inputs."""
import json
import wave

from yt_playlist.core.db_revisions import column_group_reads
from yt_playlist.core.worker_coordinator import WorkerCoordinator
from yt_playlist.library.local_music import file_revision
from yt_playlist.library.spotify_data import import_spotify_data
from yt_playlist.repos import album_tracklists, genre_identity, local_sources
from yt_playlist.repos.album_queries import FETCH_STATE
from yt_playlist.repos.music_api import MusicAPIRepo


def _plan_lines(conn, sql, params=()):
    return [row[-1] for row in conn.execute(f'EXPLAIN QUERY PLAN {sql}', params).fetchall()]


def test_recording_aliases_index_present_and_used_by_listening_keys(store):
    indexes = {
        row[0] for row in store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='recording_aliases'"
        )
    }
    assert 'ix_recording_aliases_recording' in indexes

    store.tracks.upsert_track('vid_alias_1', 'Original Song', 'Original Artist')
    rid = store.tracks.recording_for_source('vid_alias_1')
    assert rid is not None
    store.recording_keys.repository.add_alias('legacy_alias_key_2386', rid, 'test')

    plan = _plan_lines(
        store.conn,
        'SELECT alias FROM recording_aliases WHERE recording_id=? '
        'UNION SELECT identity_key FROM recordings WHERE id=?',
        (rid, rid),
    )
    assert any('ix_recording_aliases_recording' in line for line in plan), plan
    assert not any('SCAN recording_aliases' in line for line in plan), plan

    keys = store.recording_keys.repository.listening_keys(rid)
    assert 'legacy_alias_key_2386' in keys


def test_recap_full_album_tracks_matches_album_tracks_view_without_observations_scan(store):
    store.tracks.upsert_track('vid_alb_1', 'Track One', 'Album Artist', album='Complete Album',
                              album_browse_id='MPRE_complete_2386')
    store.tracks.upsert_track('vid_alb_2', 'Track Two', 'Album Artist', album='Complete Album',
                              album_browse_id='MPRE_complete_2386')
    store.tracks.upsert_track('vid_loose', 'Loose Track', 'Album Artist', album='Loose Album',
                              album_browse_id='MPRE_loose_2386')
    e1 = store.conn.execute("SELECT id, recording_id FROM track_sources WHERE video_id='vid_alb_1'").fetchone()
    e2 = store.conn.execute("SELECT id, recording_id FROM track_sources WHERE video_id='vid_alb_2'").fetchone()
    el = store.conn.execute("SELECT id, recording_id FROM track_sources WHERE video_id='vid_loose'").fetchone()

    with store.conn.atomic():
        album_id = store.conn.execute(
            "SELECT album_id FROM album_provider_ids WHERE provider='youtube' AND provider_id='MPRE_complete_2386'"
        ).fetchone()[0]
        store.conn.execute(
            "UPDATE albums SET title='Complete Album', artist='Album Artist', year=2024 WHERE id=?",
            (album_id,),
        )
        tl_id = album_tracklists.begin(
            store.conn, album_id, 'MPRE_complete_2386',
            provider='youtube', expected_count=2, fetched_at=1000,
        )
        album_tracklists.occurrence(store.conn, tl_id, entry_id=e1['id'], position=0)
        # Occurrence 2 has no album_occurrence_sources row (resolved directly on occurrence.recording_id + raw_identity_key)
        store.conn.execute(
            'INSERT INTO album_track_occurrences(tracklist_id, position, recording_id, raw_identity_key, resolution_status) '
            "VALUES (?, 1, ?, 'legacy_occ_2', 'resolved')",
            (tl_id, e2['recording_id']),
        )
        album_tracklists.finish(store.conn, tl_id, complete=True, notify=False)
        # Loose observation on another album must not appear in full_album_tracks
        loose_album = store.conn.execute(
            "SELECT album_id FROM album_provider_ids WHERE provider='youtube' AND provider_id='MPRE_loose_2386'"
        ).fetchone()[0]
        store.conn.execute(
            "INSERT OR IGNORE INTO album_item_observations(album_id, entry_id, provider) VALUES (?, ?, 'youtube')",
            (loose_album, el['id']),
        )

    sort_key = lambda row: (row['id'], row['track_key'] or '')
    expected = sorted(
        (
            dict(row) for row in store.conn.execute(
                f"SELECT a.id,a.title,a.artist,a.thumbnail,p.provider_id browse_id, "
                f"COALESCE(r.identity_key,at.legacy_track_key) track_key FROM {FETCH_STATE} f "
                "JOIN albums a ON a.id=f.album_id "
                "JOIN album_provider_ids p ON p.album_id=a.id AND p.provider='youtube' AND p.is_primary=1 "
                "JOIN album_tracks at ON at.album_id=a.id AND at.is_full=1 "
                "LEFT JOIN track_sources e ON e.id=at.entry_id "
                "LEFT JOIN recordings r ON r.id=COALESCE(e.recording_id,at.recording_id) WHERE f.complete=1"
            )
        ),
        key=sort_key,
    )
    actual = sorted(store.recap.repository.full_album_tracks(), key=sort_key)
    assert actual == expected
    assert len(actual) == 2


def test_playlist_playback_context_entries_matches_member_sources_projection(store):
    store.tracks.upsert_track('vid_pl_1', 'First Song', 'First Artist', duration_s=200, thumbnail='https://img/1.jpg')
    store.tracks.upsert_track('vid_pl_2', 'Second Song', 'Second Artist', duration_s=180, available=0)
    e1 = store.conn.execute("SELECT id, recording_id FROM track_sources WHERE video_id='vid_pl_1'").fetchone()
    e2 = store.conn.execute("SELECT id, recording_id FROM track_sources WHERE video_id='vid_pl_2'").fetchone()

    account = store.accounts.upsert_account('Playlist Owner', None, True)
    pid = store.playlists.repository.create_device_playlist(
        'Parity Playlist',
        [(e1['id'], None, None), (e2['id'], None, None)],
        generated=False,
        account_id=account,
    )

    members = MusicAPIRepo(store).member_sources('playlist', pid)
    expected = [
        {
            'id': member['occurrence_id'],
            'recording_id': member['recording_id'],
            **member['metadata'],
            'youtube_ids': [source['video_id'] for source in member['sources'] if source.get('video_id')],
        }
        for member in members
    ]
    from_playlists = store.playlists.playback_context_entries(pid)
    assert from_playlists == expected
    assert len(from_playlists) == 2


def test_local_publish_albums_skips_rebuild_when_youtube_source_also_linked(store, tmp_path):
    store.tracks.upsert_track('vid_linked_2386', 'Shared Song', 'Shared Artist', album='Other Release')
    yt_entry = store.conn.execute("SELECT id, recording_id FROM track_sources WHERE video_id='vid_linked_2386'").fetchone()

    wav_path = tmp_path / 'shared.wav'
    with wave.open(str(wav_path), 'wb') as audio:
        audio.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        audio.writeframes(b'\x00\x01' * 8000)
    snap = {
        'folders': {str(tmp_path): {'identity': file_revision(tmp_path.stat())[:2]}},
        'files': {
            'local-file-shared-2386': {
                'root': str(tmp_path),
                'file': wav_path.name,
                'revision': file_revision(wav_path.stat()),
                'duration': 1,
                'title': 'Shared Song',
                'artist': 'Shared Artist',
                'album': 'Shared Local Album',
                'tagged': True,
                'artwork_stream': None,
            }
        },
    }
    store.tracks.publish_local_music(snap, now=1000)
    row = store.conn.execute(
        "SELECT a.id, a.current_tracklist_id FROM albums a "
        "JOIN album_provider_ids p ON p.album_id=a.id WHERE p.provider='local'"
    ).fetchone()
    assert row is not None
    album_id, first_tl = row['id'], row['current_tracklist_id']
    occ_id = store.conn.execute(
        'SELECT id FROM album_track_occurrences WHERE tracklist_id=?', (first_tl,)
    ).fetchone()[0]

    # Attach an associated YouTube source to the same occurrence.
    with store.conn.atomic():
        store.conn.execute(
            "INSERT INTO album_occurrence_sources(occurrence_id, provider, entry_id) VALUES (?, 'youtube', ?)",
            (occ_id, yt_entry['id']),
        )

    tl_count_before = store.conn.execute('SELECT COUNT(*) FROM album_tracklists').fetchone()[0]
    occ_count_before = store.conn.execute('SELECT COUNT(*) FROM album_track_occurrences').fetchone()[0]
    with store.conn.atomic():
        local_sources.publish_albums(store.conn, snap, 2000)
    second_tl = store.conn.execute('SELECT current_tracklist_id FROM albums WHERE id=?', (album_id,)).fetchone()[0]
    assert second_tl == first_tl
    assert store.conn.execute('SELECT COUNT(*) FROM album_tracklists').fetchone()[0] == tl_count_before
    assert store.conn.execute('SELECT COUNT(*) FROM album_track_occurrences').fetchone()[0] == occ_count_before


def test_local_youtube_metadata_sources_scoped_video_matches_unscoped(store):
    store.tracks.upsert_track('vid_meta_1', 'Meta One', 'Artist One', album='Album One', duration_s=195)
    store.tracks.upsert_track('vid_meta_2', 'Meta Two', 'Artist Two', album='Album Two', duration_s=205)
    all_rows = {row['video_id']: row for row in store.tracks.local_sources.local_youtube_metadata_sources()}
    scoped = store.tracks.local_sources.local_youtube_metadata_sources('vid_meta_1')
    assert [row['video_id'] for row in scoped] == ['vid_meta_1']
    assert scoped[0] == all_rows['vid_meta_1']


def test_genre_and_artist_reads_preserve_parity_and_snapshot_dependencies(store):
    store.genres.configure_catalog()
    store.genres.add_genre('Électro Custom')
    store.tracks.upsert_track('vid_genre_lib', 'Genre Song', 'Genre Artist')
    lib_entry_id = store.conn.execute("SELECT id FROM track_sources WHERE video_id='vid_genre_lib'").fetchone()[0]
    store.metadata_choices.choose(lib_entry_id, 'genre', 'Jazz')

    # Non-library catalog track (library=False) must NOT appear in all_genres (#1363 scope).
    store.tracks.observe_track('vid_genre_nonlib', 'Outside Song', 'Outside Artist')
    nonlib_rid = store.tracks.recording_for_source('vid_genre_nonlib')
    with store.conn.atomic():
        store.conn.execute("UPDATE recordings SET effective_unresolved_genre='SynthwaveNonLib' WHERE id=?", (nonlib_rid,))

    labels = ['Jazz', 'JAZZ', 'rock', 'Électro Custom', 'électro custom', 'Unknown Style 2386']
    pairs = [(label, genre_identity.normalize(label)) for label in labels]
    assert store.genres.repository.axis_matches(pairs) == genre_identity.axis_match_rows(store.conn, pairs)

    # Mutating the result cannot change subsequent reads.
    wl_first = store.genres.get_genre_whitelist()
    wl_first.append('MUTATED_COPY')
    assert 'MUTATED_COPY' not in store.genres.get_genre_whitelist()

    facts_first = store.genres.repository.matcher_facts()
    facts_first['enabled']['mutated'] = 'Mutated'
    assert 'mutated' not in store.genres.repository.matcher_facts()['enabled']

    collected = store.genres.all_genres()
    assert 'Jazz' in collected
    assert 'SynthwaveNonLib' not in collected

    assert store.artists.resolve_many(['Genre Artist', 'GENRE ARTIST', 'Nobody']) == {
        'Genre Artist': store.artists.resolve('Genre Artist'),
        'GENRE ARTIST': store.artists.resolve('Genre Artist'),
        'Nobody': None,
    }

    expected_genres_axes = store.genres.feature_axes(labels)
    expected_whitelist = store.genres.get_genre_whitelist()
    expected_artist_id = store.artists.resolve('Genre Artist')

    # Repeat reads reuse only the snapshot's inputs and retain their dependencies.
    with store.read_snapshot() as snapshot:
        with column_group_reads(snapshot.store, 'recordings', 'catalog'):
            assert snapshot.store.genres.feature_axes(labels) == expected_genres_axes
            assert snapshot.store.genres.get_genre_whitelist() == expected_whitelist
            assert snapshot.store.genres.all_genres() == collected
            assert snapshot.store.artists.name_matches(['GENRE ARTIST']) == {'GENRE ARTIST': {expected_artist_id}}
            statements = []
            snapshot.store.conn.set_trace_callback(statements.append)
            try:
                assert snapshot.store.genres.feature_axes(labels) == expected_genres_axes
                assert snapshot.store.genres.get_genre_whitelist() == expected_whitelist
                assert snapshot.store.genres.all_genres() == collected
                assert snapshot.store.artists.name_matches(['GENRE ARTIST']) == {'GENRE ARTIST': {expected_artist_id}}
            finally:
                snapshot.store.conn.set_trace_callback(None)
        assert statements == []
        assert snapshot.is_current()

        # Mutate genre_catalog outside the snapshot and confirm snapshot dependency tracking detects it!
        store.genres.add_genre('Brand New Genre 2386')
        assert not snapshot.is_current()

    assert 'Brand New Genre 2386' in store.genres.get_genre_whitelist()
    new_id = store.artists.ensure_artist('Fresh Alias Artist')
    assert store.artists.resolve('fresh alias artist') == new_id


def test_reconcile_spotify_skips_unchanged_catalog_and_wakes_on_catalog_change(store):
    store.accounts.upsert_account('main', None, True)
    payload = json.dumps([{
        'ts': '2024-01-01T20:40:00Z',
        'ms_played': 180000,
        'master_metadata_track_name': 'Pending Song',
        'master_metadata_album_artist_name': 'Pending Artist',
        'master_metadata_album_album_name': 'Pending Album',
        'spotify_track_uri': 'spotify:track:pending2386',
    }])
    assert import_spotify_data(store, payload)['pending_youtube'] == 1

    calls = 0
    real_factory = store.tracks.recording_matcher

    def counted_factory():
        nonlocal calls
        calls += 1
        return real_factory()

    assert store.history.reconcile_spotify(counted_factory) == 0
    assert calls == 1
    assert store.history.reconcile_spotify(counted_factory) == 0
    assert calls == 1

    store.tracks.observe_track('vid_pending_2386', 'Pending Song', 'Pending Artist',
                               album='Pending Album', duration_s=180)
    assert store.history.reconcile_spotify(counted_factory) == 1
    assert calls == 2
    assert store.history.reconcile_spotify(counted_factory) == 0
    assert calls == 2


def test_reconcile_spotify_retries_after_transient_lookup_failed(store):
    store.accounts.upsert_account('main', None, True)
    payload = json.dumps([{
        'ts': '2024-01-02T20:40:00Z',
        'ms_played': 180000,
        'master_metadata_track_name': 'Deferred Song',
        'master_metadata_album_artist_name': 'Deferred Artist',
        'spotify_track_uri': 'spotify:track:deferred2386',
    }])
    assert import_spotify_data(store, payload)['pending_youtube'] == 1

    calls = 0

    class TransientMatcher:
        def catalog(self, _source):
            return {'match': None, 'status': 'lookup_failed' if calls == 1 else 'unmatched'}

    def factory():
        nonlocal calls
        calls += 1
        return TransientMatcher()

    assert store.history.reconcile_spotify(factory) == 0
    assert calls == 1
    assert store.history.reconcile_spotify(factory) == 0
    assert calls == 2
    assert store.history.reconcile_spotify(factory) == 0
    assert calls == 2


def test_reconcile_spotify_runs_inside_worker_coordinator_background_turn(store):
    store.accounts.upsert_account('main', None, True)
    payload = json.dumps([{
        'ts': '2024-01-03T20:40:00Z',
        'ms_played': 180000,
        'master_metadata_track_name': 'Coordinator Song',
        'master_metadata_album_artist_name': 'Coordinator Artist',
        'master_metadata_album_album_name': 'Coordinator Album',
        'spotify_track_uri': 'spotify:track:coord2386',
    }])
    assert import_spotify_data(store, payload)['pending_youtube'] == 1

    calls = 0
    real_factory = store.tracks.recording_matcher

    def counted_factory():
        nonlocal calls
        calls += 1
        return real_factory()

    coordinator = WorkerCoordinator(store)
    try:
        def run_turn():
            return store.history.reconcile_spotify(counted_factory)

        assert coordinator.submit(run_turn, name='rec: history reconciliation').result(5) == 0
        assert calls == 1
        assert coordinator.submit(run_turn, name='rec: history reconciliation').result(5) == 0
        assert calls == 1

        store.tracks.observe_track('vid_coord_2386', 'Coordinator Song', 'Coordinator Artist',
                                   album='Coordinator Album', duration_s=180)
        assert coordinator.submit(run_turn, name='rec: history reconciliation').result(5) == 1
        assert calls == 2
        assert coordinator.submit(run_turn, name='rec: history reconciliation').result(5) == 0
        assert calls == 2

        second_payload = json.dumps([{
            'ts': '2024-01-04T20:40:00Z',
            'ms_played': 180000,
            'master_metadata_track_name': 'Transient Coordinator Song',
            'master_metadata_album_artist_name': 'Transient Coordinator Artist',
            'spotify_track_uri': 'spotify:track:coord_transient_2386',
        }])
        assert import_spotify_data(store, second_payload)['pending_youtube'] == 1

        transient_calls = 0

        class TransientMatcher:
            def catalog(self, _source):
                return {'match': None, 'status': 'lookup_failed' if transient_calls == 1 else 'unmatched'}

        def transient_factory():
            nonlocal transient_calls
            transient_calls += 1
            return TransientMatcher()

        def run_transient_turn():
            return store.history.reconcile_spotify(transient_factory)

        assert coordinator.submit(run_transient_turn, name='rec: history reconciliation').result(5) == 0
        assert transient_calls == 1
        assert coordinator.submit(run_transient_turn, name='rec: history reconciliation').result(5) == 0
        assert transient_calls == 2
        assert coordinator.submit(run_transient_turn, name='rec: history reconciliation').result(5) == 0
        assert transient_calls == 2
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)


def test_recent_liked_with_ts_sql_limit_and_revisit_candidates_scope(store):
    store.tracks.upsert_track('vid_like_1', 'Like 1', 'Artist 1')
    store.tracks.upsert_track('vid_like_2', 'Like 2', 'Artist 2')
    store.tracks.upsert_track('vid_like_3', 'Like 3', 'Artist 3')
    for idx, vid in enumerate(('vid_like_1', 'vid_like_2', 'vid_like_3'), start=1):
        key = store.conn.execute(
            'SELECT r.identity_key FROM track_sources s JOIN recordings r ON r.id=s.recording_id WHERE s.video_id=?',
            (vid,),
        ).fetchone()[0]
        store.rec_model.record_feedback('like', key, 'like', reason='action', now=1000 + idx * 10)

    all_liked = store.rec_model.repository.recent_liked_with_ts()
    top_two = store.rec_model.repository.recent_liked_with_ts(limit=2)
    assert len(all_liked) == 3
    assert top_two == all_liked[:2]

    # Verify revisit_candidates and comfort_candidates exclude non-library catalog recordings (#1363 scope).
    store.tracks.observe_track('vid_nonlib_cand', 'Nonlib Cand', 'Artist X')
    revisit = store.rec_candidates.revisit_candidates(100 * 86400)
    comfort = store.rec_candidates.comfort_candidates(100 * 86400, min_plays=0)
    assert all(row['title'] != 'Nonlib Cand' for row in revisit)
    assert all(row['title'] != 'Nonlib Cand' for row in comfort)
