"""Read-only reports preserve calculation identity and compare actual scores."""
from contextlib import closing
import json
import shutil

from experiments.audio_lab_tools.support import evidence_audit
from experiments.audio_lab_tools.training import emotify_input_comparison as comparison
from tests.audio_model_support import save_measured_vibe
from tests.rec.test_vibe_prediction import capture, controlled_measurements, drain, fits, track
from tests.repos.test_recording_vibes import normalized_vibe_schema, versioned_store
from yt_playlist.composition import vibe_models, vibe_provenance
from yt_playlist.core import sqlite
from yt_playlist.repos import profile_files
from experiments.audio_lab_tools.legacy import audio_vibe_model
from yt_playlist.core.audio_vibe_contract import INTENSITY_CHANNELS


def test_readonly_reports_preserve_calculations_and_saved_state(
        versioned_store, tmp_path, monkeypatch):
    store = versioned_store
    # The comparison's inference is controlled; this does not qualify a model.
    model = tmp_path / 'controlled-model.json'
    model.write_text(json.dumps({'labels': list(comparison.VIBES)}))
    monkeypatch.setattr(audio_vibe_model, 'DEFAULT_PATH', model)
    _entry, original = track(store, 'original')
    track(store, 'target')
    samples = capture(store, 'original')
    drain(store)
    expected_scores = {vibe: fit['score'] for vibe, fit in fits(store, original).items()}
    database = tmp_path / 'readonly.db'
    with closing(sqlite.connect(database)) as copy:
        store.conn.backup(copy)
        for owner in (profile_files, vibe_provenance, vibe_models):
            shutil.copytree(owner.directory(store.conn), owner.directory(copy))
    before = database.read_bytes()

    audit = tmp_path / 'audit'
    evidence_audit.snapshot(database, audit)
    report = json.loads((audit / 'snapshot.json').read_text())
    measured = report['cases']['vibe:audio_measurement']['current_vibes']
    expected_channels = set(comparison.VIBES) | set(INTENSITY_CHANNELS)
    assert {row['vibe'] for row in measured} == expected_channels
    assert len(measured) == 8  # Six purpose scores plus activation and force.
    assert all(not {'inputs_version', 'model_version'} & row.keys()
               and row.get('inputs_version_id') is None for row in measured)
    assert {sample_id for row in measured for sample_id in row['sample_ids']} == {
        sample['id'] for sample in samples}
    predicted = report['cases']['vibe:artist_genre']['current_vibes']
    assert {row['vibe'] for row in predicted} == expected_channels
    assert all('policy_version' not in row and row.get('inputs_version_id') is None for row in predicted)
    assert {row['measurement_id'] for row in measured} == {
        input_['id'] for fit in predicted for input_ in fit['contributors']}

    output = tmp_path / 'comparison'
    output.mkdir()
    monkeypatch.setattr(comparison, 'OUT', output)
    frozen = tmp_path / 'gold.json'
    frozen.write_text(json.dumps({'gold': [{
        'video_id': 'original', 'labels': ['relax'],
        'baseline': {vibe: .5 for vibe in comparison.VIBES},
        'values': [None] * len(audio_vibe_model.FEATURES),
    }]}))
    monkeypatch.setattr(comparison, 'SNAPSHOT', frozen)
    (output / 'emotify-input-comparison.report.json').write_text(json.dumps({'limitations': []}))
    (output / 'emotify-input-comparison.predictions.json').write_text(json.dumps({
        'video_ids': ['original'], 'predictions': {
            name: [[.5] * len(comparison.VIBES)] for name in (
                'transfer:provider_shared', 'direct_gold:provider_shared')},
    }))
    # Saved trial ranking is outside this schema check; exercise the actual
    # read-only library queries and complete-capture score comparison.
    monkeypatch.setattr(comparison, 'add_ranking_metrics', lambda *args, **kwargs: {})
    inferred = []

    def scores(_model, values):
        assert {row['id'] for row in values} == {row['id'] for row in samples}
        inferred.append(True)
        return expected_scores

    monkeypatch.setattr(comparison.audio_vibe_external, 'scores', scores)
    comparison.summarize(database)
    actual = json.loads((output / 'emotify-input-comparison.report.json').read_text())['actual_library']
    assert actual['library_recordings_with_video'] == 2
    assert actual['prepared_source_counts']['audio_measurement'] == 1
    assert actual['complete_capture_recordings'] == 1
    assert actual['compatible_capture_recordings'] == 1
    assert actual['prepared_current_model_matches'] == 1
    assert actual['prepared_stale_or_missing'] == 0
    assert actual['maximum_current_model_score_error'] == 0
    assert inferred == [True]
    assert database.read_bytes() == before

    # One differing required score prevents a match despite complete coverage.
    with store.conn:
        recording = store.conn.execute('SELECT id FROM recordings WHERE identity_key=?', (original,)).fetchone()[0]
        save_measured_vibe(store.conn, recording, 'relax', 1 - expected_scores['relax'])
    stale = tmp_path / 'stale.db'
    with closing(sqlite.connect(stale)) as copy:
        store.conn.backup(copy)
    stale_before = stale.read_bytes()
    comparison.summarize(stale)
    actual = json.loads((output / 'emotify-input-comparison.report.json').read_text())['actual_library']
    assert actual['prepared_source_counts']['audio_measurement'] == 1
    assert actual['prepared_current_model_matches'] == 0
    assert actual['prepared_stale_or_missing'] == 1
    assert inferred == [True, True]
    assert stale.read_bytes() == stale_before
