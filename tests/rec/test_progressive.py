"""Progress without a quiet catalog, using guarded, resumable inputs."""
from dataclasses import replace
from tests.enrichment_support import seed_enrichment
import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from tests.conftest import seed_catalog_track
from tests.recommendation_support import seed_publication_subjects
from tests.store_fixture_support import (
    bounded_consumer_schema, file_consumer_store as svd_cache_store,
    initialize_consumer, mock_snapshot_coordinator, native_sql_calls,
    reuse_reporting_reader, without_query_timing,
)
from yt_playlist.repos.model_state import ArtistModelUpdate, RecordingModelUpdate
from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing
from yt_playlist.core.store import Store
from yt_playlist.rec import artist_model, content_model, embedding_training, embedding_vectors, mode_discovery, model_refresh, rec_params
from yt_playlist.rec import musical_preparation, vibe_preparation
from yt_playlist.rec.progressive import BASIS_STATE, Budget, Preparation
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.rec.worker_queue import Job
from yt_playlist.controllers.prepared_content import PreparedContent
from yt_playlist.controllers.vibe_predictions import VibePredictions


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema((('techno', 'Techno'), ('jazz', 'Jazz'),
                                 ('rock', 'Rock'), ('folk', 'Folk'),
                                 ('classical', 'Classical'))) as schema:
        yield schema


@pytest.fixture
def grouping_schedule_store(svd_cache_store, monkeypatch):
    # Successful snapshot admission is a lower input to scheduling. The case
    # still uses a separate SQL reader and actual content-file publications.
    with mock_snapshot_coordinator(svd_cache_store, monkeypatch):
        yield svd_cache_store


@pytest.fixture
def live_metadata_library(native_sql_calls, svd_cache_store, monkeypatch):
    from tests.genre_catalog_support import bound_catalog

    # Keep all 96 recordings and the real fit/publication race on private WAL.
    # Reporting setup and unrelated taxonomy are below accepted-input fitting.
    entries = (('techno', 'Techno'), ('jazz', 'Jazz'), ('rock', 'Rock'),
               ('folk', 'Folk'), ('classical', 'Classical'))
    bound_catalog(monkeypatch, entries=entries)
    # test_vibe_prediction's ordinary qualified-release case owns joint-audio
    # fitting; this case owns the content basis while metadata keeps changing.
    return svd_cache_store


def catalog(store, n=12):
    # Preparation consumes selected catalog inputs. Provider observations and
    # per-field reconciliation have their own owners; retain every recording,
    # artist credit and audio value without repeating that ingestion workflow.
    items = [dict(key=f'song {i:04}|artist {i}', title=f'Song {i:04}',
                  artist=f'Artist {i}', video_id=f'v{i}',
                  genre=('Techno', 'Jazz', 'Rock')[i % 3]) for i in range(n)]
    recordings = seed_publication_subjects(store, items)
    ids = [recordings[item['key']] for item in items]
    first_artist = store.conn.execute('SELECT coalesce(max(id),0)+1 FROM artists').fetchone()[0]
    with store.conn:
        store.conn.executemany('UPDATE recordings SET bpm=?,danceability=?,music_key=? WHERE id=?',
                               [(80 + i, (i % 10) / 10, ('C', 'D')[i % 2], rid)
                                for i, rid in enumerate(ids)])
        store.conn.executemany('INSERT INTO artists(id,name,provisional) VALUES (?,?,1)',
                               [(first_artist + i, item['artist']) for i, item in enumerate(items)])
        store.conn.executemany("INSERT INTO artist_aliases VALUES (?,?,'fixture')",
                               [(first_artist + i, item['artist'].lower()) for i, item in enumerate(items)])
        store.conn.executemany("INSERT INTO entry_artists VALUES (?,0,?,?,'fixture')",
                               [(rid, first_artist + i, items[i]['artist']) for i, rid in enumerate(ids)])
    entries = store.tracks.track_ids_for_videos(item['video_id'] for item in items)
    return [entries[item['video_id']] for item in items]


def audio(store, tid, bpm):
    store.metadata_choices.select(tid, 'bpm', bpm, 'acousticbrainz', now=1001)


def drain(preparation, now=1000):
    store = preparation.store
    for _ in range(500):
        if (not store.prepared_content.has_pending() and not musical_preparation.due(store)
                and not vibe_preparation.due(store)):
            return
        assert preparation.capture(now)
    pytest.fail('Input preparation did not drain')


def test_empty_then_single_recording_can_prepare_without_coverage_gate(store):
    p = Preparation(store)
    drain(p)  # Complete version/queue bootstrap before checking an idle library.
    assert not p.due(1000) and not p.fit(1000)
    tid = store.tracks.upsert_track('one', 'One', 'Artist', None, None)
    assert p.capture(1000)
    assert not p.fit(1000)
    assert not store.rec_model.recording_encoder()
    store.tracks.set_track_genre(tid, 'Techno')
    assert p.capture(1060) and p.fit(1060)
    assert p.status()['library_vectors'] == 1
    assert not store.modes.list_modes(active_only=True)


def test_unrelated_enrichment_does_not_discard_captured_batch(store, monkeypatch):
    ids = catalog(store)
    p = Preparation(store, budget=replace(Budget(), batch=3))
    capture = PreparedContent.capture_with_previous

    def write_elsewhere(repo, pending):
        rows = capture(repo, pending)
        audio(store, ids[-1], 200)
        return rows

    monkeypatch.setattr(PreparedContent, 'capture_with_previous', write_elsewhere)
    assert p.capture(1000)
    assert p.status()['prepared'] == 3
    assert p.status()['pending'] == 9


def test_hot_recording_publishes_then_revisits_its_newer_pending_revision(store, monkeypatch):
    ids = catalog(store, 3)
    p = Preparation(store, budget=replace(Budget(), batch=1))
    capture = PreparedContent.capture_with_previous

    def write_same(repo, pending):
        rows = capture(repo, pending)
        audio(store, ids[0], 200)
        return rows

    with monkeypatch.context() as patch:
        patch.setattr(PreparedContent, 'capture_with_previous', write_same)
        assert p.capture(1000)
    key = store.tracks.identity_key_for_video('v0')
    assert p.status()['prepared'] == 1 and p.status()['pending'] == 3
    payloads = {key: payload for key, payload, _digest in store.prepared_content.corpus(10)}
    assert payloads[key]['library']['audio']['bpm'] == 80
    drain(p)
    assert p.status()['prepared'] == 3
    payloads = {key: payload for key, payload, _digest in store.prepared_content.corpus(10)}
    assert payloads[key]['library']['audio']['bpm'] == 200


def test_completed_content_capture_is_published_before_later_metadata(store, monkeypatch):
    ids = catalog(store, 3)
    p = Preparation(store)
    original_ids = list(store.conn.execute('SELECT id,identity_key FROM recordings ORDER BY id'))
    capture = PreparedContent.capture_with_previous
    changed = []

    def newer_metadata(repo, pending):
        rows = capture(repo, pending)
        if not changed:
            audio(store, ids[0], 200)
            changed.append(ids[0])
        return rows

    with monkeypatch.context() as patch:
        patch.setattr(PreparedContent, 'capture_with_previous', newer_metadata)
        assert p.capture(1000), 'Completed captured work must publish before the next evidence pass'
    assert list(store.conn.execute('SELECT id,identity_key FROM recordings ORDER BY id')) == original_ids
    assert p.status()['prepared'] == 3
    assert store.prepared_content.has_pending(), 'The newer input must remain queued for its next pass'
    drain(p, 1001)
    assert not store.prepared_content.has_pending()


def test_capture_does_not_publish_into_a_redirected_recording(store, monkeypatch):
    catalog(store, 2)
    p = Preparation(store)
    keys = [key for key, _revision in store.prepared_content.pending()]
    owners = store.prepared_content.recording_owners(keys)
    capture = PreparedContent.capture_with_previous

    def redirected(repo, pending):
        rows = capture(repo, pending)
        with store.conn:
            store.conn.execute("UPDATE recordings SET redirect_recording_id=?,"
                               "redirect_source='fixture',redirect_evidence='{}' WHERE id=?",
                               (owners[keys[1]], owners[keys[0]]))
        return rows

    monkeypatch.setattr(PreparedContent, 'capture_with_previous', redirected)
    assert not p.capture(1000)
    assert p.status()['prepared'] == 0
    assert store.prepared_content.has_pending()
    assert store.conn.execute('SELECT COUNT(*) FROM recordings '
        'WHERE musical_profile_prepared_at IS NOT NULL').fetchone()[0] == 0


def test_capture_accepts_inputs_without_replacing_a_newer_encoder(store, monkeypatch):
    ids = catalog(store)
    p = Preparation(store)
    drain(p)
    assert p.fit(1000)
    before = store.rec_model.content_generation()
    audio(store, ids[0], 200)
    prepare = VibePredictions.prepare_publication

    def replaced(controller, *args):
        plan = prepare(controller, *args)
        # A simultaneous model reset invalidates these vectors, but the
        # completed evidence still belongs in the accepted input corpus.
        store.rec_model.publish_model_state(recording=RecordingModelUpdate(
            encoder=None, generation='replacement'))
        return plan

    monkeypatch.setattr(VibePredictions, 'prepare_publication', replaced)
    assert p.capture(1001)
    assert store.rec_model.recording_encoder() is None
    assert store.rec_model.recording_state().generation == 'replacement'
    assert store.rec_model.get_rec_content_vectors() == before['library']
    key = store.tracks.identity_key_for_video('v0')
    payloads = {key: payload for key, payload, _digest in store.prepared_content.corpus(20)}
    assert payloads[key]['library']['audio']['bpm'] == 200
    assert not store.prepared_content.has_pending()


def test_repeated_unrelated_enrichment_keeps_advancing_bounded_batches(store, monkeypatch):
    p = Preparation(store, budget=replace(Budget(), batch=3))
    drain(p)  # Finish version bootstrap/fanout before measuring recording batches.
    ids = catalog(store)
    capture = PreparedContent.capture_with_previous
    writes = []

    def write_elsewhere(repo, pending):
        rows = capture(repo, pending)
        assert store.tracks.identity_key_for_video('v11') not in {key for key, _revision in pending}
        writes.append(True)
        audio(store, ids[-1], 200 + len(writes))
        return rows

    with monkeypatch.context() as patch:
        patch.setattr(PreparedContent, 'capture_with_previous', write_elsewhere)
        for prepared in (3, 6, 9):
            assert p.capture(1000)
            assert p.status()['prepared'] == prepared
            assert p.status()['pending'] == 12 - prepared
    assert len(writes) == 3
    drain(p)
    assert p.status()['prepared'] == 12 and p.status()['pending'] == 0


def test_basis_publishes_accepted_inputs_while_live_metadata_keeps_changing(live_metadata_library, monkeypatch):
    store = live_metadata_library
    ids = catalog(store, 96)
    p = Preparation(store)
    drain(p)
    build = content_model.build_library_content
    writes = []

    def enrich_during_fit(inputs, *, genre_axes=None):
        for i, entry in enumerate(ids):
            store.metadata_choices.select(entry, 'music_key', ('D', 'C')[i % 2], 'acousticbrainz', now=1001)
            writes.append(entry)
        return build(inputs,genre_axes=genre_axes)

    monkeypatch.setattr(content_model, 'build_library_content', enrich_during_fit)
    assert p.fit(1000)
    assert len(writes) == 96 and p.status()['pending'] == 96
    assert p.status()['library_vectors'] == 96
    assert not store.modes.list_modes(active_only=True)
    generation = store.rec_model.content_generation()
    model = json.loads(generation['model'])
    vector = np.frombuffer(dict(generation['library'])['song 0000|artist 0'], np.float32)
    original = content_model.encode_content(model, 'Techno', None, {'music_key': 'C'})
    changed = content_model.encode_content(model, 'Techno', None, {'music_key': 'D'})
    np.testing.assert_array_equal(vector, original)
    assert not np.array_equal(vector, changed)


def test_delta_uses_exact_published_basis_and_preserves_other_vectors(store, monkeypatch):
    from yt_playlist.core import fao
    ids = catalog(store, 20)
    p = Preparation(store)
    drain(p)
    assert p.fit(1000)
    before = store.rec_model.content_generation()
    key = store.tracks.identity_key_for_video('v0')
    store.metadata_choices.select(ids[0], 'music_key', 'D', 'acousticbrainz', now=1001)
    writes, prepare = [], fao.prepare

    def off_lock(path, *args, **kwargs):
        if path.suffix == '.bin':
            assert not store._lock.held_by_current_thread
            assert not store.conn.in_transaction
            writes.append(path)
        return prepare(path, *args, **kwargs)

    monkeypatch.setattr(fao, 'prepare', off_lock)
    assert p.capture(1001)
    assert writes
    after = store.rec_model.content_generation()
    assert after['model'] == before['model']
    assert after['generation'] != before['generation']
    assert not after['inputs']
    old, new = dict(before['library']), dict(after['library'])
    assert {k: v for k, v in old.items() if k != key} == {k: v for k, v in new.items() if k != key}
    expected = content_model.encode_content(json.loads(after['model']), 'Techno', None,
                                           {'music_key': 'D'})
    np.testing.assert_array_equal(np.frombuffer(new[key], np.float32), expected)


@pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')
def test_pending_and_accepted_work_survive_restart_and_timestamp_only_reenrichment(
        tmp_path, _pristine_current_schema, monkeypatch):
    path = tmp_path / 'library.db'
    store = Store(path)
    store.conn.execute('PRAGMA synchronous=OFF')
    initialize_consumer(store, _pristine_current_schema)
    ids = catalog(store, 6)
    p = Preparation(store, budget=replace(Budget(), batch=2))
    assert p.capture(1000)
    before = p.status()
    store.conn.close()
    store = Store(path)
    store.conn.execute('PRAGMA synchronous=OFF')
    store.init_schema()
    try:
        with reuse_reporting_reader(store, monkeypatch):
            p = Preparation(store)
            assert p.status()['pending'] == before['pending'] == 4
            assert p.status()['prepared'] == before['prepared'] == 2
            drain(p)
            assert p.fit(1000)
            generation = store.rec_model.content_generation()
            recordings = [store.tracks.catalog_subject(entry)['recording_id'] for entry in ids]
            store.enrichment_queue.mark_recordings_enriched(recordings, 1100)
            assert not p.due(1100)
            assert store.rec_model.content_generation() == generation
            # A provider re-read with the same values retains every accepted row.
            seed_enrichment(store, ids[0], 'Techno', None)
            assert not p.due(1101)
    finally:
        store.conn.close()


def test_drain_does_not_swallow_deferred_fit_or_aged_small_update(store, monkeypatch):
    ids = catalog(store, 20)
    p = Preparation(store)
    drain(p)
    build = content_model.build_library_content
    monkeypatch.setattr(content_model, 'build_library_content',
                        lambda _, **kwargs: (_ for _ in ()).throw(WorkBudgetExceeded()))
    assert not p.fit(1000) and not p.due(1059)
    monkeypatch.setattr(content_model, 'build_library_content', build)
    assert p.due(1060) and p.fit(1060)
    store.tracks.set_track_genre(ids[0], 'Folk')
    assert p.capture(1061)
    assert not p.due(1120)
    from yt_playlist.rec.progressive import AGED_EVIDENCE_SECONDS
    aged = 1060 + AGED_EVIDENCE_SECONDS
    assert p.due(aged) and p.fit(aged)
    assert json.loads(store.settings.get_setting(BASIS_STATE))['reason'] == 'aged-evidence'


@pytest.mark.parametrize('failure', ['time', 'memory', 'cancel', 'competing-publisher'])
def test_deferred_or_cancelled_fit_keeps_last_good_generation(store, monkeypatch, failure):
    ids = catalog(store)
    p = Preparation(store)
    drain(p)
    assert p.fit(1000)
    for tid in ids[:4]:
        store.tracks.set_track_genre(tid, 'Classical')
    drain(p)
    before = store.rec_model.content_generation()
    build = content_model.build_library_content
    if failure == 'memory':
        p.budget = replace(p.budget, memory_bytes=1)
    else:
        def fail(inputs, *, genre_axes=None):
            if failure == 'competing-publisher':
                store.rec_model.publish_model_state(recording=RecordingModelUpdate(generation='newer'))
                return build(inputs,genre_axes=genre_axes)
            raise WorkBudgetExceeded() if failure == 'time' else WorkClosing()
        monkeypatch.setattr(content_model, 'build_library_content', fail)
    if failure == 'cancel':
        with pytest.raises(WorkClosing):
            p.fit(1060)
    else:
        assert not p.fit(1060)
    after = store.rec_model.content_generation()
    if failure == 'competing-publisher':
        before['generation'] = 'newer'
    assert after == before


@pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')
def test_larger_fit_waits_for_accumulated_changes_or_aged_evidence(svd_cache_store):
    store = svd_cache_store
    ids = catalog(store, 20)
    p = Preparation(store)
    drain(p)
    assert model_refresh.rebuild(store, 1000)
    p.completed_full(p.full_checkpoint(1000))
    assert not p.full_due(1000)
    for _ in range(5):
        audio(store, ids[0], 200 + _)
        assert p.capture(1001)
    assert not p.full_due(1001)  # five writes to one entity are still one changed entity
    assert not p.full_due(1900)
    from yt_playlist.rec.progressive import AGED_EVIDENCE_SECONDS
    assert p.full_due(1000 + AGED_EVIDENCE_SECONDS)
    for tid in ids[1:4]:
        store.tracks.set_track_genre(tid, 'Classical')
    drain(p)
    assert p.full_due(1002)


def test_scheduled_grooming_retries_basis_without_new_writes(store, monkeypatch):
    catalog(store, 1)
    worker = RecWorker(SimpleNamespace(store=store, now_fn=lambda: 1060,
                                      logger=logging.getLogger(__name__)))
    drain(worker.preparation)
    scheduled = []
    monkeypatch.setattr(worker, '_schedule', lambda **kwargs: scheduled.append(kwargs))
    worker._groom()
    assert len(scheduled) == 1 and scheduled[0]['prepare']
    assert worker.jobs.retry[Job.PREPARE].minimum_interval == 5


@pytest.mark.parametrize('repair', ['model', 'genre-revision'])
def test_stable_corpus_can_repair_missing_or_obsolete_encoder(store, repair):
    catalog(store)
    p = Preparation(store)
    drain(p)
    assert p.fit(1000)
    update = RecordingModelUpdate(encoder=None) if repair == 'model' else RecordingModelUpdate(genre_revision=None)
    store.rec_model.publish_model_state(recording=update)
    assert p.due(1060) and p.fit(1060)
    assert p.status()['library_vectors'] == 12


@pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')
def test_bootstrap_never_replaces_a_larger_published_cohort_with_partial_inputs(svd_cache_store):
    store = svd_cache_store
    catalog(store, 12)
    assert model_refresh.rebuild(store, 1000)
    before = store.rec_model.content_generation()
    p = Preparation(store, budget=replace(Budget(), batch=2))
    assert p.capture(1000)
    assert not p.fit(1000)
    assert store.rec_model.content_generation() == before
    drain(p)
    assert p.fit(1060)
    assert p.status()['library_vectors'] == 12


def test_removed_library_membership_retracts_its_content_vector(store):
    catalog(store, 12)
    p = Preparation(store)
    drain(p)
    assert p.fit(1000)
    key = store.tracks.identity_key_for_video('v0')
    assert store.tracks.remove_song_library_membership('v0')
    assert p.capture(1001)
    assert key not in dict(store.rec_model.content_generation()['library'])


def test_external_metadata_writer_does_not_discard_completed_capture(tmp_path, monkeypatch):
    import sqlite3
    store = Store(tmp_path / 'external.db')
    store.init_schema()
    store.conn.execute('PRAGMA journal_mode=WAL')
    catalog(store, 2)
    capture = PreparedContent.capture_with_previous
    def external(repo, pending):
        rows = capture(repo, pending)
        with sqlite3.connect(store._db_path) as writer:
            writer.execute("UPDATE recordings SET bpm=200 WHERE identity_key='song 0001|artist 1'")
        return rows
    monkeypatch.setattr(PreparedContent, 'capture_with_previous', external)
    try:
        assert Preparation(store).capture(1000)
        assert store.prepared_content.progress()['prepared'] == 2
    finally:
        store.conn.close()


def test_full_fit_memory_limit_preserves_previous_publication_and_pending_work(store):
    ids = catalog(store, 96)
    assert model_refresh.rebuild(store, 1000)
    before = store.rec_model.content_generation()
    store.tracks.set_track_genre(ids[0], 'Classical')
    with pytest.raises(model_refresh.MemoryBudgetExceeded):
        model_refresh.rebuild(store, 1001, memory_bytes=1)
    assert store.rec_model.content_generation() == before
    assert store.rec_refresh.has_pending_changes()


@pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')
def test_legacy_grouping_settings_do_not_trigger_content_fits(
        grouping_schedule_store, monkeypatch, _pristine_current_schema):
    store = grouping_schedule_store
    assert _pristine_current_schema.execute('PRAGMA query_only').fetchone()[0] == 1
    assert _pristine_current_schema._revision_script
    assert not _pristine_current_schema.execute('PRAGMA foreign_key_check').fetchone()
    # Joint audio-model qualification is independent of grouping scheduling.
    clustering = Mock(side_effect=AssertionError('fixed-mode fit'))
    monkeypatch.setattr(mode_discovery, 'discover_from_inputs', clustering)
    catalog(store, 96)
    p = Preparation(store)
    drain(p)
    assert p.fit(1000)
    # The full-model producer owns its numerical rebuild. This scheduling
    # input says both completed fits are present; the checkpoint remains real.
    store.rec_model.publish_model_state(recording=RecordingModelUpdate(fit_fingerprint='completed-track-fit'),
                                        artist=ArtistModelUpdate(fit_fingerprint='completed-artist-fit'))
    p.completed_full(p.full_checkpoint(1000))
    assert not p.due(1060) and not p.full_due(1060)
    rec_params.set_param(store, 'modes_k', 2)
    assert not p.due(1060) and not p.full_due(1060)
    clustering.assert_not_called()


@pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')
def test_deferred_full_fit_reuses_exact_svd_inputs_then_retrains_on_changed_baskets(svd_cache_store, monkeypatch):
    from tests.model_refresh_support import seed
    store = svd_cache_store
    ids = seed(store)
    # This case owns the track SVD cache, content-input conflicts and changed
    # track baskets. Independent artist fitting and mode clustering are lower
    # collaborators; retain the full catalog and actual track/content fits.
    profiles = Mock(return_value={})
    discoveries = Mock(return_value={})
    baskets = Mock(return_value=[])
    clustering = Mock(return_value=[])
    monkeypatch.setattr(artist_model, 'profiles_from_tracks', profiles)
    monkeypatch.setattr(artist_model, '_discovered_artist_profiles', discoveries)
    monkeypatch.setattr(artist_model, 'artist_baskets_from_tracks', baskets)
    monkeypatch.setattr(mode_discovery, 'discover_from_inputs', clustering)
    cache = model_refresh.FitCache()
    train = embedding_training.build_vectors_from_baskets
    build = content_model.build_library_content
    calls = []
    def counted(*args, **kwargs):
        calls.append(kwargs['method'])
        return train(*args, **kwargs)
    restore_run = store.model_selection.start_selection(
        900, {'status': 'applied', 'previous': {'method': 'svd', 'dim': 16},
              'selected': {'method': 'svd', 'dim': 16}, 'grid': []})
    def changed_after_svd(inputs, *, genre_axes=None):
        audio(store, ids[0], 300 + len(calls))
        store.settings.set_setting('rec_selection_restore', str(restore_run))
        return build(inputs,genre_axes=genre_axes)
    monkeypatch.setattr(embedding_training, 'build_vectors_from_baskets', counted)
    with monkeypatch.context() as patch:
        patch.setattr(content_model, 'build_library_content', changed_after_svd)
        assert model_refresh.rebuild(store, 1000, fit_cache=cache) is None
        store.settings.delete_setting('rec_selection_restore')
        audio(store, ids[0], 400)
        assert model_refresh.rebuild(store, 1001, fit_cache=cache) is None
        store.settings.delete_setting('rec_selection_restore')
    assert calls == ['svd']
    assert model_refresh.rebuild(store, 1002, fit_cache=cache)
    assert calls == ['svd']
    store.tracks.set_track_genre(ids[0], 'Classical')
    assert model_refresh.rebuild(store, 1003, fit_cache=cache)
    assert calls == ['svd', 'svd']
    assert store.rec_model.rec_vectors_count() == len(ids)
    assert profiles.call_count == discoveries.call_count == baskets.call_count == 4
    clustering.assert_not_called()


def test_unresolved_metadata_capture_notifies_full_models_without_eager_rebuild(store):
    tid = seed_catalog_track(store, 'song|artist', 'Song', 'Artist', genre='Techno')
    p = Preparation(store)
    drain(p)
    assert model_refresh.rebuild(store, 1000)
    p.completed_full(p.full_checkpoint(1000))
    store.metadata_choices.select(tid, 'mb_year', '1995', 'musicbrainz', now=1001)
    assert not store.rec_refresh.has_pending_changes()
    assert p.capture(1001)
    assert store.rec_refresh.has_pending_changes()
    from yt_playlist.rec.progressive import AGED_EVIDENCE_SECONDS
    assert not p.full_due(1001) and p.full_due(1000 + AGED_EVIDENCE_SECONDS)


def test_reassociation_retracts_old_identity_and_matches_full_recording_aggregation(store):
    ids = catalog(store, 2)
    p = Preparation(store)
    drain(p)
    assert p.fit(1000)
    old, target = [store.tracks.identity_key_for_video(f'v{i}') for i in range(2)]
    rid = store.tracks.catalog_subject(ids[1])['recording_id']
    store.tracks.associate_youtube_item('v0', rid, source='verified', evidence={'review': 'same recording'}, now=1001)
    # The sources share the recording's genre and keep their respective dates.
    store.tracks.set_track_year(ids[0], '1985')
    store.tracks.set_track_year(ids[1], '1995')
    drain(p, 1001)
    current = dict(store.rec_model.content_generation()['library'])
    assert old not in current and target in current
    assert p.fit(1060)
    expected = content_model.build_library_content(embedding_vectors.content_inputs(store))
    assert store.rec_model.content_generation()['library'] == [
        (key, expected.matrix[i].tobytes()) for i, key in enumerate(expected.keys)]


def test_discovery_delta_preserves_separate_pool_provenance(store):
    catalog(store, 12)
    p = Preparation(store)
    drain(p)
    assert p.fit(1000)
    before = dict(store.rec_model.content_generation()['library'])
    key = store.discovery.upsert_discovered_track('guest|guest', 'guest', 'Guest', 'Guest', '', None,
                                                 'Techno', None, None, 1001)
    store.tracks.set_track_genre(store.tracks.track_ids_for_videos(['guest'])['guest'], 'Techno')
    drain(p, 1001)
    generation = store.rec_model.content_generation()
    assert key in dict(generation['discovered']) and key not in dict(generation['library'])
    assert dict(generation['library']) == before
    with store.conn:
        store.discovery.repository.delete_pool_entries([], [], [key])
    drain(p, 1002)
    assert key not in dict(store.rec_model.content_generation()['discovered'])
    assert dict(store.rec_model.content_generation()['library']) == before
