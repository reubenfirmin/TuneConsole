"""Real file-backed Store regression tests for #2107 model publication under intervening evidence."""
import numpy as np
import pytest

from yt_playlist.composition.store import Store
from yt_playlist.composition import model_composition
from yt_playlist.rec import daily_model_selection as daily, model_calculations, model_setup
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


@pytest.mark.parametrize('conflict', ['config', 'restore', 'basis'])
def test_full_model_rebuild_defers_on_concrete_destination_change(file_backed_store, monkeypatch, conflict):
    store = file_backed_store
    db_path = store._db_path
    _, track_ids = _seed_library_corpus(store)
    store.settings.set_setting('rec_dim', '4')
    initial = model_composition.preparation(store).rebuild(20_000.0)
    assert initial is not None
    initial_gen = store.rec_model.recording_state().generation
    restore_run = None
    if conflict == 'restore':
        restore_run = store.model_selection.start_selection(
            19_000.0, {'status': 'applied', 'previous': {'method': 'svd', 'dim': 4},
                       'selected': {'method': 'svd', 'dim': 4}, 'grid': []})
    store.tracks.set_track_genre(track_ids[0], 'Classical')

    original_prepare = model_calculations.calculate

    def prepare_then_conflict(captured, now, **options):
        prepared = original_prepare(captured, now, **options)
        external = Store.open_current(db_path)
        try:
            if conflict == 'config':
                external.settings.set_setting('rec_dim', '8')
            elif conflict == 'restore':
                external.settings.set_setting('rec_selection_restore', str(restore_run))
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
    elif conflict == 'restore':
        assert store.settings.get_setting('rec_selection_restore') == str(restore_run)


def test_daily_selection_final_fit_publishes_after_cross_connection_metadata_update(file_backed_store, monkeypatch):
    store = file_backed_store
    db_path = store._db_path
    now = 200 * daily.DAY
    account = store.accounts.upsert_account('Main', None, True)
    keys = []
    track_ids = []
    for i in range(160):
        tid = store.tracks.upsert_track(
            str(i), f'Song {i}', f'Artist {i % 20}', f'Album {i % 20}', 200, 1,
            created_at=now - 120 * daily.DAY,
        )
        store.tracks.set_track_genre(tid, 'Jazz')
        store.tracks.set_track_year(tid, '2000')
        track_ids.append(tid)
        keys.append(f'song {i}|artist {i % 20}')
    for offset in (0, 80):
        pid = store.playlists.upsert_playlist(account, f'PL{offset}', f'List {offset}', 80, f'h{offset}',
                                              now - 120 * daily.DAY)
        store.playlists.set_playlist_tracks(pid, track_ids[offset:offset + 80])
    for i in range(20):
        store.history.record_play_event(account, keys[i], str(i), now - 100 * daily.DAY)
    for i in range(20, 80):
        day = (i - 20) // 2
        store.history.record_play_event(account, keys[i], str(i), now - 30 * daily.DAY + day * daily.DAY + 100)
    original = [(key, np.array([1.0, 0.5], dtype=np.float32).tobytes()) for key in keys]
    store.settings.set_setting('rec_embed_method', 'svd')
    store.settings.set_setting('rec_dim', '2')
    store.rec_model.replace_rec_vectors(original)
    monkeypatch.setattr(model_setup, 'CONFIGS', [('svd', 2), ('svd', 3)])

    # Step 1 & Step 2 evaluate baseline + candidate
    r1 = daily.maintain(store, now)
    assert r1['status'] == 'running'
    r2 = daily.maintain(store, now + 5)
    assert r2['status'] == 'running'

    # Step 3 runs the final current-library fit; another connection updates source 41's year mid-fit
    real_fit = daily.training.build_vectors_from_baskets
    external_rev = []

    def fit_then_edit(*args, **kwargs):
        out = real_fit(*args, **kwargs)
        external = Store.open_current(db_path)
        try:
            external.tracks.set_track_year(track_ids[41], '2001')
            external_rev.append(external.rec_refresh.revision())
        finally:
            external.conn.close()
        return out

    monkeypatch.setattr(daily.training, 'build_vectors_from_baskets', fit_then_edit)
    final = daily.maintain(store, now + 10)
    assert len(external_rev) == 1
    assert final['status'] in ('applied', 'retained')
    assert final['published_vectors'] is True

    reopened = Store.open_current(db_path)
    try:
        saved = reopened.model_selection.latest_daily_selection()
        assert saved['status'] in ('applied', 'retained')
        assert reopened.rec_model.rec_vectors_count() == 160
        assert reopened.rec_refresh.has_pending_changes()
        assert reopened.rec_refresh.revision() == external_rev[0]
    finally:
        reopened.conn.close()
