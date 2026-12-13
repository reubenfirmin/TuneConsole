"""Temporary suppression expiry restores original rankings without refitting."""
import logging
from types import SimpleNamespace

import numpy as np
import pytest

from tests.genre_catalog_support import bound_catalog
from tests.prepared_fixture_support import prepared_template
from tests.recommendation_support import seed_publication_subjects
from tests.store_fixture_support import bounded_consumer_schema
from yt_playlist.composition.store import Store
from yt_playlist.rec import recording_ranking, embedding_training as embed
from yt_playlist.rec.rec_worker import RecWorker


def candidate(store, key):
    return next((row for row in store.recommendations.page('home', 'all', 'wheelhouse')
                 if row['key'] == key), None)


def no_fit(*args, **kwargs):
    pytest.fail('Feedback expiry must not refit models')


@pytest.fixture(scope='module')
def candidate_expiry_schema():
    with bounded_consumer_schema((('techno', 'Techno'), ('jazz', 'Jazz'), ('rock', 'Rock'))) as schema:
        yield schema


@pytest.fixture(scope='module')
def candidate_library_template(candidate_expiry_schema):
    """Expiry needs ranked subjects and fitted vectors, not mode discovery.

    Keep three genres, overlapping playlists and real saved vectors/ranks. The
    mode-discovery threshold and full model/pool comparison remain covered by
    test_model_refresh and test_ranking_playback_publication.
    """
    def build(store):
        with store._lock:
            account = store.accounts.upsert_account('Listener', None, True)
            # Expiry consumes completed catalog inputs. Keep all three subjects,
            # memberships and genres without provider delivery/artist inference.
            videos = ['v0', 'v1', 'v2']
            seed_publication_subjects(store, [
                {'key': f'expiry-{i}', 'title': f'Song {i}', 'artist': f'Artist {i}',
                 'video_id': video, 'genre': ('Techno', 'Jazz', 'Rock')[i]}
                for i, video in enumerate(videos)])
            entries = store.tracks.track_ids_for_videos(videos)
            tids = [entries[video] for video in videos]
            for i, members in enumerate((tids[:2], tids[1:])):
                playlist = store.playlists.upsert_playlist(account, f'p{i}', f'Playlist {i}', len(members), '', 1)
                store.playlists.set_playlist_tracks(playlist, members)
            store.history.import_play_events(account, [(f'expiry-{i}', f'v{i}', 1000 + i) for i in range(3)])
            # A completed fit is an input to expiry. Training itself is owned by
            # test_model_refresh; retain nonempty vectors so no-refit assertions
            # cannot pass merely because this fixture has no model.
            store.rec_model.replace_rec_vectors([
                (f'expiry-{i}', np.array([1., (i + 1) / 3], np.float32).tobytes())
                for i in range(3)])
        refresh(store)
        rows = store.recommendations.page('home', 'all', 'wheelhouse')
        assert rows
        return rows[0]['key']

    with prepared_template(candidate_expiry_schema, build) as template:
        yield template


@pytest.fixture
def store(candidate_library_template):
    # Every case consumes already ranked inputs. Clone those once, including
    # their genuine guards/files, instead of initializing and replacing an
    # empty consumer before restoring the same prepared inputs again.
    with candidate_library_template.open(':memory:') as consumer:
        yield consumer


def refresh(store, now=2000):
    recording_ranking.run_batch(store, now)


def snooze(store, key, until=3000.1, now=2100):
    store.rec_model.record_feedback('for_you', key, 'not_now', until=until, now=now)
    refresh(store, now)
    assert candidate(store, key) is None


def test_candidate_expiry_inputs_publish_a_ranked_wheelhouse(candidate_library_template):
    source = candidate_library_template.source
    with source._lock:
        assert candidate(source, candidate_library_template.result)
        assert {key for key, _vector in source.rec_model.get_rec_vectors()} == {'expiry-0', 'expiry-1', 'expiry-2'}
        assert len(source.rec_query.library_keys()) == 3
        assert source.rec_model.suppressed_keys('for_you', 2000) == set()
        assert source.recommendations.available('home')


def test_expiry_restores_candidate_without_source_edit_or_fitting(store, monkeypatch, candidate_library_template):
    key = candidate_library_template.result
    snooze(store, key)
    vectors = store.rec_model.get_rec_vectors()
    monkeypatch.setattr(embed, 'build_vectors_from_baskets', no_fit)
    refresh(store, 3000)
    assert not candidate(store, key)
    refresh(store, 3000.1)
    assert candidate(store, key)
    assert store.rec_model.get_rec_vectors() == vectors


@pytest.mark.parametrize('permanent', [False, True])
def test_old_deadline_respects_renewal_and_permanent_blocks(
        store, monkeypatch, permanent, candidate_library_template):
    key = candidate_library_template.result
    snooze(store, key)
    store.rec_model.record_feedback('for_you', key, 'dismiss' if permanent else 'not_now',
                                   until=None if permanent else 4000, now=2500)
    refresh(store, 2500)
    monkeypatch.setattr(embed, 'build_vectors_from_baskets', no_fit)
    refresh(store, 3100)
    assert candidate(store, key) is None
    refresh(store, 4000)
    assert bool(candidate(store, key)) == (not permanent)


def test_expiry_preserves_unavailable_source(store, monkeypatch, candidate_library_template):
    key = candidate_library_template.result
    snooze(store, key)
    track = store.rec_query.tracks_by_keys([key])[key]
    store.tracks.observe_track_entry(track['video_id'], track['title'], track['artist'], available=False)
    refresh(store, 2500)
    monkeypatch.setattr(embed, 'build_vectors_from_baskets', no_fit)
    refresh(store, 3100)
    assert candidate(store, key) is None


def test_expiry_preserves_removed_standalone_save(store, monkeypatch):
    key, video = 'standalone-save', 'standalone-video'
    seed_publication_subjects(store, [{
        'key': key, 'video_id': video, 'title': 'Standalone', 'artist': 'Saved only', 'genre': 'Rock',
    }])
    vectors = store.rec_model.get_rec_vectors()
    store.rec_model.replace_rec_vectors([*vectors, (key, np.array([1., 1.], np.float32).tobytes())])
    refresh(store)
    assert candidate(store, key)
    assert store.tracks.song_library_membership(video) == {'owned': True, 'retained': False}
    snooze(store, key)
    assert store.tracks.remove_song_library_membership(video) is True
    assert key not in store.rec_query.library_keys()
    refresh(store, 2500)
    monkeypatch.setattr(embed, 'build_vectors_from_baskets', no_fit)
    refresh(store, 3100)
    assert candidate(store, key) is None


def test_expiry_restores_playlist_owned_song_after_removal_attempt(
        store, monkeypatch, candidate_library_template):
    key = candidate_library_template.result
    video = store.rec_query.tracks_by_keys([key])[key]['video_id']
    assert store.tracks.song_library_membership(video) == {'owned': True, 'retained': True}
    snooze(store, key)
    assert store.tracks.remove_song_library_membership(video) is False
    assert key in store.rec_query.library_keys()
    monkeypatch.setattr(embed, 'build_vectors_from_baskets', no_fit)
    refresh(store, 3100)
    assert candidate(store, key)


def test_expiry_survives_restart(tmp_path, monkeypatch, candidate_library_template):
    # Reopen the actual snoozed file. Capturing and cloning a second snoozed
    # template repeats the same SQL/file copy without another expiry state.
    bound_catalog(monkeypatch, entries=(('techno', 'Techno'), ('jazz', 'Jazz'), ('rock', 'Rock')))
    path = tmp_path / 'expiry.db'
    key = candidate_library_template.result
    with candidate_library_template.source._lock:
        original_vectors = candidate_library_template.source.rec_model.get_rec_vectors()
    with candidate_library_template.open(path) as store, store._lock:
        vectors = store.rec_model.get_rec_vectors()
        assert vectors == original_vectors
        snooze(store, key)
        assert store.rec_model.get_rec_vectors() == vectors
    monkeypatch.setattr(embed, 'build_vectors_from_baskets', no_fit)
    store = Store(path)
    try:
        # Keep real startup admission and committed persistence across restart;
        # power-loss durability is outside this disposable fixture's contract.
        store.conn.execute('PRAGMA synchronous=OFF')
        store.conn.execute('PRAGMA wal_autocheckpoint=0')
        store.init_schema()
        with store.read_view() as reader:
            assert reader.rec_model.get_rec_vectors() == vectors
        refresh(store, 3100)
        with store.read_view() as reader:
            assert candidate(reader, key)
            assert reader.rec_model.get_rec_vectors() == vectors
    finally:
        store.conn.close()


def test_idle_worker_notices_expiry(store, monkeypatch, candidate_library_template):
    key = candidate_library_template.result
    snooze(store, key)
    worker = RecWorker(SimpleNamespace(store=store, now_fn=lambda: 3100,
        logger=logging.getLogger(__name__)))
    try:
        worker._rank_recordings()
        assert candidate(store, key)
    finally:
        worker.shutdown()
        worker.work.coordinator.shutdown()
        assert worker.work.coordinator.join(5)
