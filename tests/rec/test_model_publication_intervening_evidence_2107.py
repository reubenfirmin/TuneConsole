"""Real file-backed Store regression tests for #2107 model publication under intervening evidence."""
import pytest

from yt_playlist.composition.store import Store
from yt_playlist.composition import model_composition
from yt_playlist.rec import model_calculations
from yt_playlist.repos.model_state import RecordingModelUpdate


def _seed_library_corpus(store, *, count=96, now=10_000.0):
    account = store.accounts.upsert_account('Main', None, True)
    genres = ['Jazz', 'Rock', 'Electronic']
    track_ids = []
    for i in range(count):
        tid = store.tracks.upsert_track(
            f'v{i}', f'Song {i}', f'Artist {i % 12}', f'Album {i % 16}', 200, 1,
        )
        store.tracks.set_track_genre(tid, genres[i % len(genres)])
        store.tracks.set_track_year(tid, str(1995 + (i % 25)))
        track_ids.append(tid)
    for p in range(8):
        pid = store.playlists.upsert_playlist(account, f'PL{p}', f'Playlist {p}', 24, f'h{p}', now)
        start = (p * 10) % count
        members = [track_ids[(start + j) % count] for j in range(24)]
        store.playlists.set_playlist_tracks(pid, members)
    return account, track_ids


def test_full_model_rebuild_publishes_after_cross_connection_metadata_and_listen(file_backed_store, monkeypatch):
    store = file_backed_store
    db_path = store._db_path
    account, track_ids = _seed_library_corpus(store)
    store.settings.set_setting('rec_dim', '4')
    target_tid = track_ids[41]
    original_prepare = model_calculations.calculate
    intervened = []

    def prepare_then_mutate(captured, now, **options):
        prepared = original_prepare(captured, now, **options)
        external = Store.open_current(db_path)
        try:
            external.tracks.set_track_genre(target_tid, 'Rock')
            external.history.record_play_event(account, 'song 41|artist 5', 'v41', now + 1)
            intervened.append(external.rec_refresh.revision())
        finally:
            external.conn.close()
        return prepared

    monkeypatch.setattr(model_calculations, 'calculate', prepare_then_mutate)
    result = model_composition.preparation(store).rebuild(20_000.0)
    assert result is not None
    assert len(intervened) == 1
    assert result['recording'].generation

    # Published coherent bundle survives reopening while newer evidence stays queued.
    reopened = Store.open_current(db_path)
    try:
        assert reopened.rec_model.recording_state().generation == result['recording'].generation
        assert reopened.rec_model.rec_vectors_count() == 96
        assert reopened.rec_model.rec_content_vectors_count() == 96
        assert reopened.rec_refresh.has_pending_changes()
        assert reopened.rec_refresh.revision() == intervened[0]
    finally:
        reopened.conn.close()

    # Subsequent pass incorporates the newer metadata/listen and clears pending refresh.
    monkeypatch.setattr(model_calculations, 'calculate', original_prepare)
    follow_up = model_composition.preparation(store).rebuild(20_100.0)
    assert follow_up is not None
    assert follow_up['recording'].generation != result['recording'].generation
    assert not store.rec_refresh.has_pending_changes()


@pytest.mark.parametrize('conflict', ['config', 'basis'])
def test_full_model_rebuild_defers_on_concrete_destination_change(file_backed_store, monkeypatch, conflict):
    store = file_backed_store
    db_path = store._db_path
    _, track_ids = _seed_library_corpus(store)
    store.settings.set_setting('rec_dim', '4')
    initial = model_composition.preparation(store).rebuild(20_000.0)
    assert initial is not None
    initial_gen = store.rec_model.recording_state().generation
    store.tracks.set_track_genre(track_ids[0], 'Classical')

    original_prepare = model_calculations.calculate

    def prepare_then_conflict(captured, now, **options):
        prepared = original_prepare(captured, now, **options)
        external = Store.open_current(db_path)
        try:
            if conflict == 'config':
                external.settings.set_setting('rec_dim', '8')
            else:
                external.rec_model.publish_model_state(
                    recording=RecordingModelUpdate(generation='competing-generation'))
        finally:
            external.conn.close()
        return prepared

    monkeypatch.setattr(model_calculations, 'calculate', prepare_then_conflict)
    assert model_composition.preparation(store).rebuild(20_100.0) is None
    if conflict == 'basis':
        assert store.rec_model.recording_state().generation == 'competing-generation'
    else:
        assert store.rec_model.recording_state().generation == initial_gen
    if conflict == 'config':
        assert store.settings.get_setting('rec_dim') == '8'
