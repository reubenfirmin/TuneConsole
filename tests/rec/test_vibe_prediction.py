"""Vibe preparation serves sampled scores and artist evidence without a fit cycle."""
from dataclasses import replace
import time
from uuid import uuid4

import pytest

from tests.test_audio_vibes import legacy_sample
from tests.genre_catalog_support import bound_shipped_catalog
from tests.recommendation_support import seed_publication_subjects
from tests.store_fixture_support import (
    bounded_consumer_schema, initialize_consumer, mock_snapshot_coordinator,
    native_sql_calls, reuse_reporting_reader, without_query_timing,
)
from yt_playlist.composition import vibe_provenance
from yt_playlist.repos import schema_inspection
from yt_playlist.core.db_revisions import Revisions
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.composition.store import Store
from yt_playlist.rec import musical_character, musical_preparation, vibe_preparation
from yt_playlist.rec.progressive import Budget, Preparation


pytestmark = pytest.mark.usefixtures('without_query_timing')


@pytest.fixture(autouse=True)
def controlled_measurements(monkeypatch):
    """Use known scores for lifecycle checks; specialist inference has its own tests."""
    from types import SimpleNamespace
    from yt_playlist.composition import vibe_composition
    from experiments.audio_lab_tools.legacy import audio_vibe_prediction

    def predict(samples, **options):
        result = audio_vibe_prediction.predict(samples, use_model=False, **options)
        return {**result, 'suitability': {row['vibe']: row['score'] for row in result['ranking']}} if result else None

    monkeypatch.setattr(vibe_composition, 'prediction', lambda: SimpleNamespace(
        capture=lambda: SimpleNamespace(predict=predict, usable_samples=lambda samples: samples)))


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
        row = legacy_sample(run_id=run, point=point, relaxed=.95 if calm else .05, aggressive=.05 if calm else .95)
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
        'JOIN recording_vibes v ON v.prediction_id=p.id '
        'JOIN recordings r ON r.id=v.recording_id WHERE r.identity_key=? AND v.vibe=?',
        (key, vibe)).fetchone()


def label_saved_score(store, key):
    """Populate the optional fields as they arrive from an older installation."""
    conn = store.conn
    with conn.atomic():
        label = conn.execute('INSERT INTO vibe_versions(value) VALUES (?)', ('old-' + key,)).lastrowid
        row = conn.execute("SELECT v.* FROM recording_vibes v JOIN recordings r ON r.id=v.recording_id "
                           "WHERE r.identity_key=? AND v.vibe='relax'", (key,)).fetchone()
        mid = row['measurement_id']
        if mid is not None:
            copied = conn.execute('INSERT INTO measurements(recording_id,vibe,score,support,source,'
                'model_version_id,input_digest,measured_at) '
                'SELECT recording_id,vibe,score,support,source,?,input_digest,measured_at '
                'FROM measurements WHERE id=?', (label, mid)).lastrowid
            conn.execute('INSERT INTO measurement_samples SELECT ?,sample_id FROM measurement_samples '
                         'WHERE measurement_id=?', (copied, mid))
            mid = copied
        if row['prediction_id'] is not None:
            conn.execute('UPDATE predictions SET policy_version_id=? WHERE id=?', (label, row['prediction_id']))
        conn.execute('UPDATE recording_vibes SET inputs_version_id=?,measurement_id=? '
                     'WHERE recording_id=? AND vibe=?', (label, mid, row['recording_id'], 'relax'))
    return mid, row['prediction_id']


def test_groomer_recalculates_labeled_scores_and_reuses_unchanged_originals(
        uncontended_prediction_store, monkeypatch):
    from yt_playlist.rec import vibe_recording_rules

    store = uncontended_prediction_store
    _tid, original = catalog_track(store, 'original')
    _tid, target = catalog_track(store, 'target')
    capture(store, 'original')
    drain(store).close()
    mid, _ = label_saved_score(store, original)
    _, pid = label_saved_score(store, target)
    before = dict(store.vibe_predictions.fit_scores([original, target], 'relax'))
    count = store.conn.execute('SELECT count(*) FROM measurements').fetchone()[0]
    calls, measured = [], vibe_recording_rules.measured

    def observed(*args, **kwargs):
        calls.append(bool(args[0]['samples']))
        return measured(*args, **kwargs)

    monkeypatch.setattr(vibe_recording_rules, 'measured', observed)
    store._next_vibe_groom_at = float('inf')
    assert vibe_preparation.due(store)
    drain(store, batch=1).close()
    assert any(calls)
    assert store.vibe_predictions.fit_scores([original, target], 'relax') == before
    assert store.conn.execute('SELECT count(*) FROM measurements').fetchone()[0] == count
    assert store.conn.execute('SELECT model_version_id FROM measurements WHERE id=?', (mid,)).fetchone()[0] is None
    assert store.conn.execute('SELECT policy_version_id FROM predictions WHERE id=?', (pid,)).fetchone()[0] is None
    assert not store.conn.execute('SELECT 1 FROM recording_vibes WHERE inputs_version_id IS NOT NULL').fetchone()
    assert not store.conn.execute('SELECT 1 FROM vibe_versions').fetchone()


def test_missing_audio_keeps_labeled_score_while_later_recording_progresses(
        uncontended_prediction_store, monkeypatch):
    from pathlib import Path

    store = uncontended_prediction_store
    _tid, early = catalog_track(store, 'a-unavailable', artist='Artist A')
    _tid, later = catalog_track(store, 'z-available', artist='Artist Z')
    capture(store, 'a-unavailable')
    capture(store, 'z-available')
    drain(store).close()
    early_mid, _ = label_saved_score(store, early)
    later_mid, _ = label_saved_score(store, later)
    before = store.vibe_predictions.fit_scores([early], 'relax')[early]
    missing = [(Path(path), Path(path).read_bytes()) for path, in store.conn.execute(
        'SELECT s.filename FROM sample_attributes s JOIN measurement_samples m ON m.sample_id=s.id '
        'WHERE m.measurement_id=?', (early_mid,))]
    for path, _raw in missing:
        path.unlink()
    store._next_vibe_groom_at = float('inf')
    worker = Preparation(store, budget=replace(Budget(), batch=1))
    try:
        for _turn in range(80):
            worker.capture(1000)
            if store.conn.execute('SELECT model_version_id FROM measurements WHERE id=?',
                                   (later_mid,)).fetchone()[0] is None:
                break
        else:
            pytest.fail('Unavailable early recording blocked later score cleanup')
        assert store.vibe_predictions.fit_scores([early], 'relax')[early] == before
        assert store.conn.execute('SELECT model_version_id FROM measurements WHERE id=?', (early_mid,)).fetchone()[0]
    finally:
        worker.close()
        for path, raw in missing:
            path.write_bytes(raw)
    drain(store, batch=1).close()
    assert store.conn.execute('SELECT model_version_id FROM measurements WHERE id=?', (early_mid,)).fetchone()[0] is None


def test_label_queue_uses_shared_population_and_preserves_existing_work(uncontended_prediction_store):
    from yt_playlist.repos import content_work

    store = uncontended_prediction_store
    _tid, saved = catalog_track(store, 'saved')
    capture(store, 'saved')
    drain(store).close()
    label_saved_score(store, saved)
    with store.conn.atomic():
        outside = store.conn.execute("INSERT INTO recordings(identity_key,title,artist,acousticbrainz_estimates) "
            "VALUES ('outside','Outside','Artist','{\"relax\":[0.7,\"retired\"]}')").lastrowid
        content_work.acknowledge(store.conn, content_work.pending(store.conn, 32))
    assert store.vibe_predictions.labeled(32) == [saved]
    assert store.vibe_predictions.reprocess_labeled(1)
    first = content_work.pending(store.conn, 32)
    assert first and first[0][0] == saved
    assert store.vibe_predictions.labeled(32) == []
    assert not store.vibe_predictions.reprocess_labeled(1)
    assert content_work.pending(store.conn, 32) == first
    assert not store.conn.execute('SELECT has_saved_source OR has_eligible_listen OR in_collection_album '
                                  'OR discovery_entry_id IS NOT NULL FROM recordings WHERE id=?', (outside,)).fetchone()[0]


@pytest.mark.parametrize('via_rescore', [False, True])
def test_provider_labels_are_read_numerically_and_removed_by_reprocessing(
        uncontended_prediction_store, via_rescore):
    import json

    from tests.musical_support import record_acousticbrainz
    from yt_playlist.rec import acousticbrainz_vibes, acousticbrainz_vibe_preparation

    store = uncontended_prediction_store
    entry, target = catalog_track(store, 'provider-only')
    record_acousticbrainz(store, entry, {field: .2 for field in acousticbrainz_vibes.FIELDS})
    drain(store).close()
    recording = store.tracks.catalog_subject(entry)['recording_id']
    before = store.vibe_predictions.fit_scores([target], 'relax')[target]
    with store.conn.atomic():
        estimates = json.loads(store.conn.execute('SELECT acousticbrainz_estimates FROM recordings '
                                                   'WHERE id=?', (recording,)).fetchone()[0])
        store.conn.execute('UPDATE recordings SET acousticbrainz_estimates=? WHERE id=?',
                           (json.dumps({vibe: [score, 'old-provider'] for vibe, score in estimates.items()}), recording))
    assert store.vibe_predictions.fit_scores([target], 'relax')[target] == before
    if via_rescore:
        store.vibe_predictions.queue(['*acousticbrainz'])
        assert acousticbrainz_vibe_preparation.rescore(store, 32)
    else:
        drain(store, batch=1).close()
    assert json.loads(store.conn.execute('SELECT acousticbrainz_estimates FROM recordings '
                                         'WHERE id=?', (recording,)).fetchone()[0]) == estimates
    assert store.vibe_predictions.fit_scores([target], 'relax')[target] == before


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


@pytest.mark.parametrize('genre,source', [('Psybient', 'artist_genre'), (None, 'artist')])
def test_artist_prediction_replaces_acousticbrainz_fallback_then_yields_to_audio(
        uncontended_prediction_store, genre, source):
    import json

    from tests.musical_support import record_acousticbrainz
    from yt_playlist.rec import acousticbrainz_vibes

    store = uncontended_prediction_store
    catalog_track(store, 'original', 'Psybient', 'Artist A')
    entry, target = catalog_track(store, 'target', genre, 'Artist A')
    inputs = {field: .2 for field in acousticbrainz_vibes.FIELDS}
    record_acousticbrainz(store, entry, inputs)
    drain(store).close()
    fallback = fits(store, target)['relax']
    assert fallback['source'] == 'acousticbrainz_estimate'
    recording = store.tracks.catalog_subject(entry)['recording_id']

    capture(store, 'original')
    drain(store).close()
    predicted = fits(store, target)['relax']
    assert predicted['source'] == source and predicted['recordings'] == 1
    prediction = prediction_row(store, target)[0]
    lineage = vibe_provenance.read(store.conn, prediction)
    assert len(lineage['inputs']) == 1
    assert predicted['score'] == store.conn.execute(
        'SELECT score FROM predictions WHERE id=?', (prediction,)).fetchone()[0]
    saved_fallback = json.loads(store.conn.execute(
        'SELECT acousticbrainz_estimates FROM recordings WHERE id=?', (recording,)).fetchone()[0])
    assert saved_fallback['relax'] == fallback['score']
    assert store.vibe_predictions.fit_scores([target], 'relax')[target] == predicted['score']

    capture(store, 'target', calm=False)
    drain(store).close()
    assert fits(store, target)['relax']['source'] == 'audio_measurement'
    assert fits(store, target)['relax']['score'] < predicted['score']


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
    assert not store.conn.execute('SELECT 1 FROM vibe_versions').fetchone()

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
    assert not store.conn.execute('SELECT 1 FROM vibe_versions').fetchone()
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
