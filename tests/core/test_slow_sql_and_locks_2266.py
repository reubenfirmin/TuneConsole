"""Focused regression checks for #2266 (Slow SQL query plans & observation journal lock isolation)."""
import threading

from yt_playlist.core.db_context import RequestRead
from yt_playlist.composition.store import Store


def test_2266_onboarding_progress_does_not_share_sqlite_writer_lock(file_backed_store):
    store = file_backed_store
    assert store.onboarding_progress.lock is not store._connection_lock

    entered, release = threading.Event(), threading.Event()
    finished = threading.Event()

    def hold_writer():
        with store._connection_lock:
            entered.set()
            assert release.wait(5)

    holder = threading.Thread(target=hold_writer)
    holder.start()
    try:
        assert entered.wait(2)
        # Recording onboarding progress while SQLite writer lock is held must complete immediately.
        worker = threading.Thread(
            target=lambda: (store.onboarding_progress.record(1000.0, used=('listening',)), finished.set())
        )
        worker.start()
        assert finished.wait(2), 'OnboardingProgress blocked on SQLite writer lock'
        worker.join(2)
    finally:
        release.set()
        holder.join(2)


def test_2266_measured_scores_uses_partial_index_and_memoizes_boundaries(file_backed_store):
    store = file_backed_store
    with store.read_view() as view:
        plan = ' | '.join(
            row['detail'] for row in view.conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT fit.vibe, fit.score FROM recording_vibes fit "
                "JOIN vibe_definitions d ON fit.vibe=d.vibe AND d.kind='specialist' "
                "WHERE fit.source='audio_measurement' AND fit.support>0"
            ).fetchall()
        )
    assert 'ix_recording_vibes_audio_measurement' in plan

    calls = [0]

    def compute(reader):
        calls[0] += 1
        return {'calls': calls[0], 'rows': len(reader.measured_scores())}

    with store.read_view(pinned=True) as view:
        first = view.vibe_predictions.repository.memoized_report('vibe-category-boundaries', compute)
        second = view.vibe_predictions.repository.memoized_report('vibe-category-boundaries', compute)
    assert first == second
    assert calls[0] == 1
    fresh = store.vibe_predictions.repository.memoized_report('vibe-category-boundaries', compute)
    assert fresh['calls'] == 2


def test_2266_all_genres_uses_reader_and_skips_listening_event_scans(file_backed_store):
    store = file_backed_store
    captured = []
    with RequestRead(store).entered():
        with store.read_view() as view:
            view.conn.set_trace_callback(captured.append)
            try:
                assert store.genres.all_genres() == []
            finally:
                view.conn.set_trace_callback(None)
    selects = [s for s in captured if 'raw_genres' in s]
    assert len(selects) == 1
    plan = ' | '.join(row['detail'] for row in store.conn.execute('EXPLAIN QUERY PLAN ' + selects[0]).fetchall())
    assert 'play_events' not in plan
    assert 'listening_observations' not in plan


def test_2266_playback_source_inputs_avoids_album_tracks_view_scan(file_backed_store):
    store = file_backed_store
    store.tracks.upsert_track('vid-2266', 'Song', 'Artist', 'Album', 200, True, created_at=10)
    captured = []
    with store.read_view() as view:
        view.conn.set_trace_callback(captured.append)
        try:
            view.collection.repository.playback_source_inputs(None, 'vid-2266', None)
        finally:
            view.conn.set_trace_callback(None)
    album_selects = [s for s in captured if 'matched_albums' in s]
    assert len(album_selects) == 1
    plan = ' | '.join(row['detail'] for row in store.conn.execute('EXPLAIN QUERY PLAN ' + album_selects[0]).fetchall())
    assert 'ix_album_occurrence_entry' in plan or 'ix_album_item_entry' in plan
    assert 'CO-ROUTINE album_tracks' not in plan


def test_2266_rating_cte_selected_uses_video_index(file_backed_store):
    from yt_playlist.repos.rating_queries import rating_cte

    store = file_backed_store
    sql = (
        'WITH requested_recordings(recording_id) AS (VALUES (1)), '
        + rating_cte(selected=True)
        + ' SELECT * FROM recording_ratings'
    )
    plan = ' | '.join(row['detail'] for row in store.conn.execute('EXPLAIN QUERY PLAN ' + sql).fetchall())
    assert 'ix_item_ratings_video' in plan
    assert 'ix_item_ratings_recording' in plan
