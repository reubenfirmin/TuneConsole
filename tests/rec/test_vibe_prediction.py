"""Vibe preparation serves sampled scores and artist evidence without a fit cycle."""
from dataclasses import replace
import time
from uuid import uuid4

import pytest

from tests.test_audio_vibes import sample
from tests.genre_catalog_support import bound_shipped_catalog
from tests.recommendation_support import seed_publication_subjects
from tests.store_fixture_support import (
    bounded_consumer_schema, initialize_consumer, mock_snapshot_coordinator,
    native_sql_calls, reuse_reporting_reader, without_query_timing,
)
from yt_playlist.core import schema_inspection, vibe_provenance
from yt_playlist.core.db_revisions import Revisions
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.store import Store
from yt_playlist.rec import musical_character, musical_preparation, vibe_preparation
from yt_playlist.rec.progressive import Budget, Preparation


pytestmark = pytest.mark.usefixtures('without_query_timing')


@pytest.fixture(autouse=True)
def controlled_measurements(monkeypatch):
    """Use known scores for lifecycle checks; specialist inference has its own tests."""
    from types import SimpleNamespace
    from yt_playlist.library import vibe_composition
    from experiments.audio_lab_tools.legacy import audio_vibe_prediction

    def predict(samples, **options):
        result = audio_vibe_prediction.predict(samples, use_model=False, **options)
        return {**result, 'suitability': {row['vibe']: row['score'] for row in result['ranking']}} if result else None

    monkeypatch.setattr(vibe_composition, 'prediction', lambda: SimpleNamespace(
        capture=lambda: SimpleNamespace(predict=predict, usable_samples=lambda samples: samples,
                                        input_identity=lambda: 'models/controlled-measurements')))


@pytest.fixture(scope='module')
def prediction_schema():
    with bounded_consumer_schema((), snapshot_guards=False) as schema:
        yield schema


@pytest.fixture
def prediction_input(prediction_schema, tmp_path, monkeypatch, native_sql_calls):
    from yt_playlist.repos import genre_identity
    bound_shipped_catalog(monkeypatch, ('psybient', 'detroit techno', 'electronic', 'techno', 'edm'))
    store = Store(tmp_path / 'predictions.db')
    try:
        store.conn.execute('PRAGMA synchronous=OFF')
        initialize_consumer(store, prediction_schema, snapshot_guards=False)
        store._snapshot_revisions = Revisions(store.conn)
        prediction_schema.capture_revisions(store._snapshot_revisions)
        store.conn.execute('PRAGMA wal_autocheckpoint=0')
        with store.conn:
            genre_identity.seed_catalog(store.conn)
        with schema_inspection.reuse_tables(store.conn):
            yield store
    finally:
        store.conn.close()


@pytest.fixture
def prediction_store(prediction_input, monkeypatch):
    with reuse_reporting_reader(prediction_input, monkeypatch):
        yield prediction_input


@pytest.fixture
def uncontended_prediction_store(prediction_input, monkeypatch):
    with mock_snapshot_coordinator(prediction_input, monkeypatch):
        yield prediction_input


@pytest.fixture
def individual_model_rollout():
    """Keep direct specialist lifecycle fixtures independent of artist estimates."""


@pytest.fixture
def relax_joint_channel():
    """Repository checks select the Relax channel in their SQL assertions."""


def track(store, name, genre='Psybient', artist='Shared artist'):
    tid = store.tracks.upsert_track(name, name, artist, '', 240)
    store.tracks.set_track_genre(tid, genre)
    return tid, store.tracks.identity_key_for_video(name)


def catalog_track(store, name, genre='Psybient', artist='Shared artist'):
    from yt_playlist.util.matching import identity_key
    key = identity_key(name, artist)
    with atomic_write(store):
        seed_publication_subjects(store, [{'key': key, 'video_id': name, 'title': name,
            'artist': artist, 'genre': genre, 'duration_s': 240}])
        tid = store.tracks.track_ids_for_videos([name])[name]
        store.artists.observe(tid, artist, source='fixture')
    return tid, key


def capture(store, video, *, calm=True, count=3, run=None, start=0):
    run = run or str(uuid4())
    now = 100 + store.conn.execute('SELECT COUNT(*) FROM sample_attributes').fetchone()[0]
    samples = []
    for point in ('thirty', 'middle', 'two_thirds')[start:start + count]:
        row = sample(run_id=run, point=point, relaxed=.95 if calm else .05, aggressive=.05 if calm else .95)
        row['video_id'] = video
        row['traits']['arousal']['score'] = 1.4 if calm else 8.6
        store.audio_vibes.save_sample(row, now)
        samples.append(row)
    return samples


def drain(store, batch=8):
    worker = Preparation(store, budget=replace(Budget(), batch=batch))
    started = time.monotonic()
    for _turn in range(500):
        if (not store.prepared_content.has_pending() and not musical_preparation.due(store)
                and not vibe_preparation.due(store)):
            return worker
        if time.monotonic() - started >= 120:
            break
        worker.capture(1000)
    pytest.fail('Prediction work did not converge')


def fits(store, key):
    return store.musical_profiles.by_keys([key])[key].get('vibes', {}).get('fits', {})


def prediction_row(store, key, vibe='relax'):
    return store.conn.execute('SELECT p.id,p.model_generation,p.interval90 FROM predictions p '
        'JOIN vibe_recording_fits v ON v.prediction_id=p.id '
        'JOIN recordings r ON r.id=v.recording_id WHERE r.identity_key=? AND v.vibe=?',
        (key, vibe)).fetchone()


def test_direct_audio_and_artist_estimates_have_exact_lineage(uncontended_prediction_store):
    store = uncontended_prediction_store
    _tid, measured = catalog_track(store, 'measured', 'Psybient', 'Artist A')
    _tid, other_style = catalog_track(store, 'other-style', 'Detroit Techno', 'Artist B')
    cases = {
        'exact': ('Psybient', 'Artist A', 'artist_genre'),
        'artist-only': (None, 'Artist A', 'artist'),
        'split': ('Detroit Techno', 'Artist A', 'artist'),
        'genre-only': ('Psybient', 'Artist C', None),
        'unrelated': ('Electronic', 'Artist C', None),
    }
    targets = [(catalog_track(store, name, genre, artist)[1], source)
               for name, (genre, artist, source) in cases.items()]
    capture(store, 'measured')
    capture(store, 'other-style', calm=False)
    drain(store).close()
    own, techno = fits(store, measured), fits(store, other_style)
    assert own['relax']['source'] == techno['relax']['source'] == 'audio_measurement'
    assert own['relax']['score'] > techno['relax']['score']
    for key, source in targets:
        fit = fits(store, key).get('relax')
        if source is None:
            assert fit is None
            assert not store.vibe_predictions.fit_scores([key], 'relax')
        else:
            assert fit['source'] == source and fit['recordings'] == 1
            pid, generation, interval = prediction_row(store, key)
            assert generation is None and interval is None
            lineage = vibe_provenance.read(store.conn, pid)
            assert len(lineage['inputs']) == 1 and lineage['artists']
    compact = musical_character.load(store, [measured, other_style])
    assert musical_character.intensity({'musical': compact[measured]}) < .2
    assert musical_character.intensity({'musical': compact[other_style]}) > .8


def test_new_evidence_revises_target_without_a_fit_cycle(uncontended_prediction_store):
    store = uncontended_prediction_store
    catalog_track(store, 'first')
    _tid, target = catalog_track(store, 'target')
    capture(store, 'first')
    drain(store).close()
    first = fits(store, target)['relax']
    first_pid = prediction_row(store, target)[0]
    catalog_track(store, 'second')
    capture(store, 'second', calm=False)
    drain(store).close()
    revised = fits(store, target)['relax']
    assert revised['recordings'] == 2
    assert revised['score'] < first['score']
    assert prediction_row(store, target)[0] != first_pid
    assert len(vibe_provenance.read(store.conn, prediction_row(store, target)[0])['inputs']) == 2
    capture(store, 'target', calm=False)
    drain(store).close()
    assert fits(store, target)['relax']['source'] == 'audio_measurement'


def test_upgrade_reprojection_replaces_estimates_and_preserves_measurements(
        uncontended_prediction_store, monkeypatch):
    from yt_playlist.core.migrations import vibe_estimate_refresh
    from yt_playlist.rec.vibe_heuristic import EvidenceIndex

    store = uncontended_prediction_store
    catalog_track(store, 'original')
    _tid, target = catalog_track(store, 'target')
    capture(store, 'original')
    drain(store).close()
    before = fits(store, target)['relax']['score']
    previous_id = prediction_row(store, target)[0]
    original_inputs = vibe_provenance.read(store.conn, previous_id)['inputs']
    measurements = list(map(tuple, store.conn.execute('SELECT * FROM measurements ORDER BY id')))
    versions = list(map(tuple, store.conn.execute('SELECT * FROM vibe_versions ORDER BY id')))

    # Simulate updated heuristic code without changing evidence or saving a
    # policy version. The real preparation worker must publish its new result.
    predict = EvidenceIndex.predict

    def updated_rule(self, *args, **kwargs):
        result = predict(self, *args, **kwargs)
        return {**result, 'score': result['score'] / 2} if result else None

    monkeypatch.setattr(EvidenceIndex, 'predict', updated_rule)
    with store.conn.atomic():
        vibe_estimate_refresh.install(store.conn, None)
    assert vibe_preparation.due(store)
    drain(store).close()

    assert fits(store, target)['relax']['score'] == pytest.approx(before / 2)
    current_id = prediction_row(store, target)[0]
    assert current_id != previous_id
    assert vibe_provenance.read(store.conn, current_id)['inputs'] == original_inputs
    assert store.conn.execute('SELECT score FROM predictions WHERE id=?',
                              (previous_id,)).fetchone()[0] == before
    assert list(map(tuple, store.conn.execute('SELECT * FROM measurements ORDER BY id'))) == measurements
    assert list(map(tuple, store.conn.execute('SELECT * FROM vibe_versions ORDER BY id'))) == versions
    assert not vibe_preparation.due(store)


def test_automatic_reprojection_publishes_with_normal_worker_turn_spacing(
        uncontended_prediction_store, monkeypatch, record_property):
    import logging
    from types import SimpleNamespace

    from yt_playlist.core.migrations import vibe_estimate_refresh
    from yt_playlist.rec import progressive, rec_worker
    from yt_playlist.rec.vibe_heuristic import EvidenceIndex
    from yt_playlist.rec.worker_queue import Job

    store = uncontended_prediction_store
    catalog_track(store, 'original')
    _tid, target = catalog_track(store, 'target')
    capture(store, 'original')
    drain(store).close()
    before = fits(store, target)['relax']['score']
    before_id = prediction_row(store, target)[0]
    predict = EvidenceIndex.predict

    def updated_rule(self, *args, **kwargs):
        result = predict(self, *args, **kwargs)
        return {**result, 'score': result['score'] / 2} if result else None

    monkeypatch.setattr(EvidenceIndex, 'predict', updated_rule)
    with store.conn.atomic():
        vibe_estimate_refresh.install(store.conn, None)
    clock = [1000.]
    controlled_time = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(progressive, 'time', controlled_time)
    monkeypatch.setattr(rec_worker, 'time', controlled_time)
    worker = rec_worker.RecWorker(SimpleNamespace(
        store=store, now_fn=lambda: clock[0], logger=logging.getLogger(__name__)))
    # Encoder fitting is independent of publishing updated recording scores.
    monkeypatch.setattr(worker.preparation, 'fit', lambda _now: False)
    state = worker.jobs.retry[Job.PREPARE]
    record_property('worker_minimum_interval', state.minimum_interval)
    record_property('capture_seconds', worker.preparation.budget.capture_seconds)
    captures_started = 0
    try:
        # Bound review resources while allowing all eight channels to finish.
        # Time advances by the production scheduler's own interval, not a new SLA.
        for _turn in range(64):
            worker._release_idle_preparation()
            worker._prepare_content()
            captures_started += worker.preparation._capturing is not None
            if prediction_row(store, target)[0] != before_id:
                break
            clock[0] += state.minimum_interval
        record_property('unfinished_recording_captures', captures_started)
        assert fits(store, target)['relax']['score'] == pytest.approx(before / 2)
        assert prediction_row(store, target)[0] != before_id
    finally:
        worker.preparation.close()


def test_removing_last_audio_sample_retracts_artist_estimate(prediction_store):
    store = prediction_store
    catalog_track(store, 'one')
    _tid, target = catalog_track(store, 'two')
    capture(store, 'one')
    drain(store).close()
    assert fits(store, target)['relax']['source'] == 'artist_genre'
    with store.conn:
        store.conn.execute('DELETE FROM sample_attributes')
    drain(store).close()
    assert 'relax' not in fits(store, target)
    assert store.conn.execute('SELECT 1 FROM measurements').fetchone()


def test_artist_evidence_index_is_reused_until_source_revision_changes(uncontended_prediction_store):
    from yt_playlist.rec import vibe_heuristic
    store = uncontended_prediction_store
    catalog_track(store, 'one')
    capture(store, 'one')
    drain(store).close()
    with store.read_snapshot() as captured:
        first = vibe_heuristic.evidence_index(captured.store, 'relax')
        assert vibe_heuristic.evidence_index(captured.store, 'relax') is first
    with store.conn:
        store.conn.execute('UPDATE rec_vibe_pending SET evidence_revision=evidence_revision+1 WHERE position=0')
    with store.read_snapshot() as captured:
        assert vibe_heuristic.evidence_index(captured.store, 'relax') is not first
