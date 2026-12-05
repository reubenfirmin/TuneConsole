"""External attributes, normalized score history and current lineage integration."""
from pathlib import Path
from contextlib import closing
import hashlib
import json
import sqlite3
import time
from functools import partial

import pytest

from tests.audio_model_support import save_measured_vibe
from tests.genre_catalog_support import bound_catalog
from tests.rec.test_vibe_prediction import (
    capture, catalog_track, controlled_measurements, drain, fits, individual_model_rollout, relax_joint_channel, track,
)
from tests.store_fixture_support import (
    bounded_consumer_schema, initialize_consumer, mock_snapshot_coordinator, native_sql_calls, without_query_timing,
)
from tests.test_audio_vibes import sample
from yt_playlist.core import sample_files, profile_files, vibe_provenance
from yt_playlist.repos import vibe_versions
from yt_playlist.repos import prepared_inputs
from yt_playlist.repos import content_work
from yt_playlist.core.store import Store
from yt_playlist.rec import vibe_preparation
from yt_playlist.rec import vibe_score_versions
from yt_playlist.rec import audio_vibe_specialists
from yt_playlist.rec import home_vibe
from yt_playlist.rec import vibe_recording_rules
from yt_playlist.core.audio_vibe_contract import INTENSITY_CHANNELS, fit_family_prefix
from yt_playlist.rec.audio_vibe_specialists import SPECIALISTS
from yt_playlist.rec.progressive import Preparation
from yt_playlist.rec.vibe_presets import PRESETS


pytestmark = pytest.mark.usefixtures('without_query_timing')


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """Repository checks have no web application or periodic sync lifecycle."""
    yield


def test_sample_json_is_external_immutable_and_retains_interrupted_reservations(store, monkeypatch):
    value = sample()
    store.audio_vibes.save_sample(value, 12)
    row = store.conn.execute('SELECT * FROM sample_attributes').fetchone()
    assert sample_files.read(row['filename']) == value
    assert Path(row['filename']).stem == value['id']
    assert row['file_status'] == 'ready'
    assert row['captured_at'] == 12
    assert not {'payload', 'attributes', 'tags', 'traits'} & set(row.keys())
    assert store.audio_vibes.samples(value['run_id']) == [value]
    store.audio_vibes.save_sample(value, 99)
    assert store.conn.execute('SELECT COUNT(*) FROM sample_attributes').fetchone()[0] == 1
    changed = {**value, 'title': 'Conflicting sample'}
    with pytest.raises(ValueError, match='already been saved'):
        store.audio_vibes.save_sample(changed, 100)
    Path(row['filename']).unlink()
    store.audio_vibes.save_sample(value, 101)
    assert sample_files.read(row['filename']) == value
    assert store.conn.execute('SELECT captured_at FROM sample_attributes').fetchone()[0] == 12
    def unavailable(*args):
        raise OSError('disk unavailable')
    monkeypatch.setattr(store.audio_vibes.sample_files, 'publish_reserved', unavailable)
    fresh = sample()
    with pytest.raises(OSError, match='disk unavailable'):
        store.audio_vibes.save_sample(fresh, 102)
    incomplete = store.conn.execute('SELECT * FROM sample_attributes WHERE id=?', (fresh['id'],)).fetchone()
    assert incomplete['file_status'] == 'pending' and not Path(incomplete['filename']).exists()
    assert store.audio_vibes.sample_receipts(fresh['run_id']) == []


@pytest.fixture
def versioned_store(normalized_vibe_schema, tmp_path, monkeypatch):
    bound_catalog(monkeypatch, entries=(('psybient', 'Psybient'),))
    store = Store(tmp_path / 'vibe-scores.db')
    with closing(store.conn):
        store.conn.execute('PRAGMA synchronous=OFF')
        initialize_consumer(store, normalized_vibe_schema, snapshot_guards=False)
        with mock_snapshot_coordinator(store, monkeypatch):
            yield store


@pytest.fixture(scope='module')
def normalized_vibe_schema():
    with bounded_consumer_schema((('psybient', 'Psybient'),)) as schema:
        yield schema


def test_versioned_score_input_has_expected_storage_contract(versioned_store):
    conn = versioned_store.conn
    assert 'model_version_id' in {row[1] for row in conn.execute('PRAGMA table_info(measurements)')}
    assert 'used_by_model' in {row[1] for row in conn.execute('PRAGMA table_info(measurements)')}
    assert not conn.execute('PRAGMA foreign_key_check').fetchone()


def test_score_definitions_reject_unknown_names_and_keep_retired_lineage(versioned_store):
    conn = versioned_store.conn
    definitions = dict(conn.execute('SELECT vibe,kind FROM vibe_definitions'))
    assert {vibe for vibe, kind in definitions.items() if kind == 'specialist'} == set(home_vibe.PRESETS) == {
        vibe for vibe, _ in SPECIALISTS}
    assert {vibe for vibe, kind in definitions.items() if kind == 'intensity'} == set(INTENSITY_CHANNELS)
    assert {vibe for vibe, kind in definitions.items() if kind == 'retired'} == {'shared_energize', 'shared_release'}

    measurement = ('INSERT INTO measurements(id,recording_id,vibe,score,support,source,model_version_id,input_digest)'
                   " VALUES (1,1,?,.5,1,'provider_measurement',"
                   "(SELECT id FROM vibe_versions WHERE value='old-classifier'),'old-input')")
    prediction = ('INSERT INTO vibe_predictions(id,recording_id,vibe,score,support,kind,lineage_complete,policy_version)'
                  " VALUES (1,2,?,.5,1,'artist',0,'old-classifier')")
    current = ("INSERT INTO vibe_recording_fits(recording_id,vibe,score,support,source,inputs_version)"
               " VALUES (1,?,.5,1,'heuristic','old-classifier')")
    with conn:
        vibe_versions.intern(conn, 'old-classifier')
        conn.executemany('INSERT INTO recordings(id,identity_key,title,artist) VALUES (?,?,?,?)',
                         [(1, 'one', 'One', 'Artist'), (2, 'two', 'Two', 'Artist')])
    for insert in (measurement, prediction, current):
        with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'), conn:
            conn.execute(insert, ('unknown',))
    measured_fit = ("INSERT INTO vibe_recording_fits(recording_id,vibe,score,support,source,measurement_id,inputs_version)"
                    " VALUES (?,?,.5,1,'provider_measurement',1,'old-classifier')")
    predicted_fit = ("INSERT INTO vibe_recording_fits(recording_id,vibe,score,support,source,prediction_id,inputs_version)"
                     " VALUES (?,?,.5,1,'artist',1,'old-classifier')")
    with conn:
        conn.execute(measurement, ('shared_release',))
        conn.execute(prediction, ('shared_energize',))
    for insert, rid, vibe in ((measured_fit, 1, 'shared_energize'), (measured_fit, 2, 'shared_release'),
                              (predicted_fit, 2, 'shared_release'), (predicted_fit, 1, 'shared_energize')):
        with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'), conn:
            conn.execute(insert, (rid, vibe))
    with conn:
        conn.execute(measured_fit, (1, 'shared_release'))
        conn.execute(predicted_fit, (2, 'shared_energize'))
    assert [tuple(row) for row in conn.execute(
        'SELECT recording_id,vibe,measurement_id,prediction_id FROM recording_vibes ORDER BY recording_id'
    )] == [(1, 'shared_release', 1, None), (2, 'shared_energize', None, 1)]
    assert not conn.execute('PRAGMA foreign_key_check').fetchone()


@pytest.mark.usefixtures('native_sql_calls')
def test_vibe_summary_uses_library_and_discovery_and_counts_all_plays(versioned_store):
    store = versioned_store
    keys = {name: track(store, name)[1] for name in ('sampled', 'reference', 'predicted', 'unscored')}
    for name in ('heard', 'collection', 'discovery', 'cached'):
        entry = store.tracks.upsert_track(name, name, 'Shared artist', library=False)
        keys[name] = store.tracks.catalog_subject(entry)['identity_key']
    store.discovery.upsert_discovered_track(keys['discovery'], 'discovery', 'discovery', 'Shared artist',
        None, None, None, None, None, 1)
    store.collection.cache_album_tracklist('release', 'Release', 'Shared artist', None, [keys['collection']])
    store.collection.add_saved_album({'browse': 'release', 'title': 'Release', 'artist': 'Shared artist'})
    account = store.accounts.upsert_account('main', None, True)
    store.history.record_history_plays(account, 86400, [(keys['heard'], 'Today')], source_timezone='UTC')

    conn = store.conn
    ids = {name: conn.execute('SELECT id FROM recordings WHERE identity_key=?', (key,)).fetchone()[0]
           for name, key in keys.items()}
    with conn:
        policy = vibe_versions.intern(conn, 'prediction-current')
        for vibe in PRESETS:
            sample_score = {'relax': .60, 'concentrate': .18}.get(vibe, .5)
            low_score = {'relax': .55, 'concentrate': .14}.get(vibe, .4)
            save_measured_vibe(conn, ids['sampled'], vibe, sample_score, 'sample-current')
            save_measured_vibe(conn, ids['reference'], vibe, low_score, 'sample-current')
        estimates = [('predicted', vibe, score) for vibe, score in
                     {'relax': .55, 'concentrate': .19, 'energize': .7, 'cruise': .5, 'uplift': .4}.items()]
        estimates.extend((name, 'relax', score) for name, score in
                         {'heard': .8, 'collection': .75, 'discovery': .4, 'cached': .99}.items())
        for name, vibe, score in estimates:
            prediction = conn.execute(
                "INSERT INTO predictions(recording_id,vibe,score,support,kind,lineage_complete,policy_version_id)"
                " VALUES (?,?,?,.5,'artist',0,?)", (ids[name], vibe, score, policy)).lastrowid
            conn.execute("INSERT INTO vibe_recording_fits(recording_id,vibe,score,support,source,"
                         "prediction_id,inputs_version) VALUES (?,?,?,.5,'artist',?,'prediction-current')",
                         (ids[name], vibe, score, prediction))
        # Unknown historical confidence is not zero confidence. Cached catalog
        # references are outside this page even when they have valid estimates.
        for name, variance in [('predicted', 0), ('heard', .25), ('discovery', .05), ('cached', .01)]:
            conn.execute('UPDATE recording_vibes SET variance=? WHERE recording_id=?', (variance, ids[name]))

    store.playlists.upsert_playlist(account, 'generated', 'My mix', 1, 'mix', 1)
    store.playlists.mark_generated_playlist('generated')
    for name, at in [('sampled', 100), ('predicted', 400), ('unscored', 700), ('sampled', 1000)]:
        assert store.history.record_play_event(account, keys[name], name, at, source_timezone='UTC',
                                               playlist_ytm_id='generated' if name == 'predicted' else None)
    store.history.record_history_plays(account, 86400, [keys['sampled']], source_timezone='UTC')
    rows = {row['key']: row for row in store.vibe_predictions.training_coverage()}
    assert {(r['eligible_total'], r['sampled_total'], r['sampled_matches'], r['play_total'])
            for r in rows.values()} == {(7, 2, 1, 4)}
    assert {key: (r['predicted_total'], r['predicted_matches'], r['matching_plays'])
            for key, r in rows.items()} == {
        'relax': (4, 2, 2), 'concentrate': (1, 1, 3), 'energize': (1, 1, 3),
        'cruise': (1, 1, 3), 'uplift': (1, 0, 2), 'release': (0, 0, 2),
    }
    assert rows['relax']['sample_distribution'] == [0, 0, 0, 0, 0, 1, 1, 0, 0, 0]
    assert rows['relax']['predicted_distribution'] == [0, 0, 0, 0, 1, 1, 0, 1, 1, 0]
    assert rows['cruise']['predicted_distribution'] == [0, 0, 0, 0, 0, 1, 0, 0, 0, 0]
    assert rows['relax']['confidence_distribution'] == [1, 0, 0, 0, 1, 1, 0, 0, 0, 0]
    assert rows['cruise']['confidence_distribution'] == [0, 0, 0, 0, 0, 1, 0, 0, 0, 0]
    assert rows['release']['confidence_distribution'] == [0] * 10
    prediction = {'suitability': {'concentrate': .19, 'relax': .55, 'cruise': .5}}
    decision = store.vibe_predictions.categorize(prediction)
    assert decision['vibes'] == ['concentrate', 'cruise']
    assert decision['suitability'] == prediction['suitability']
    assert store.vibe_predictions.categorize({'suitability': {'relax': .55}})['label'] == 'No clear fit'
    store.collection.remove_saved_album('release')
    updated = store.vibe_predictions.training_coverage()[0]
    assert (updated['eligible_total'], updated['predicted_total'], updated['predicted_matches']) == (6, 3, 1)


@pytest.mark.usefixtures('native_sql_calls')
def test_vibe_cards_count_scoped_scores_across_stamps(versioned_store):
    store = versioned_store
    keys = {name: track(store, name)[1] for name in ('low', 'high', 'estimated', 'unscored')}
    outside = store.tracks.upsert_track('outside', 'outside', 'Artist', library=False)
    keys['outside'] = store.tracks.catalog_subject(outside)['identity_key']
    ids = {name: store.conn.execute('SELECT id FROM recordings WHERE identity_key=?', (key,)).fetchone()[0]
           for name, key in keys.items()}
    previous = fit_family_prefix() + 'previous-profile/previous-audio-model'
    with store.conn as conn:
        for name, score in (('low', .5), ('high', .8), ('outside', .99)):
            save_measured_vibe(conn, ids[name], 'relax', score, previous)
        policy = vibe_versions.intern(conn, previous)
        prediction = conn.execute(
                "INSERT INTO predictions(recording_id,vibe,score,support,kind,lineage_complete,policy_version_id) "
                "VALUES (?,'relax',.7,.5,'artist',0,?)",
            (ids['estimated'], policy)).lastrowid
        conn.execute("INSERT INTO vibe_recording_fits(recording_id,vibe,score,support,source,"
                     "prediction_id,inputs_version) VALUES (?,'relax',.7,.5,'artist',?,?)",
                     (ids['estimated'], prediction, previous))
    account = store.accounts.upsert_account('main', None, True)
    for name, at in (('high', 100), ('estimated', 200), ('unscored', 300)):
        store.history.record_play_event(account, keys[name], name, at, source_timezone='UTC')

    rows = {row['key']: row for row in store.vibe_predictions.training_coverage()}
    relax = rows['relax']
    assert all('using_previous_scores' not in row for row in rows.values())
    assert (relax['eligible_total'], relax['sampled_total'], relax['sampled_matches']) == (4, 2, 1)
    assert (relax['predicted_total'], relax['predicted_matches']) == (1, 1)
    assert relax['sample_distribution'] == [0, 0, 0, 0, 0, 1, 0, 0, 1, 0]
    assert relax['predicted_distribution'] == [0, 0, 0, 0, 0, 0, 0, 1, 0, 0]
    assert sum(relax['sample_distribution']) == relax['sampled_total']
    assert sum(relax['predicted_distribution']) == relax['predicted_total']
    assert all(sum(row['sample_distribution']) == row['sampled_total']
               and sum(row['predicted_distribution']) == row['predicted_total'] for row in rows.values())
    assert (relax['matching_plays'], relax['play_total']) == (2, 3)
    with store.conn as conn:
        save_measured_vibe(conn, ids['low'], 'relax', .5, vibe_score_versions.measurement_version())
    partial = {row['key']: row for row in store.vibe_predictions.training_coverage()}
    assert (partial['relax']['sampled_total'], partial['relax']['predicted_total']) == (2, 1)
    with store.conn:
        store.conn.execute('DELETE FROM recording_vibes WHERE recording_id<>?', (ids['outside'],))
    assert store.vibe_predictions.training_coverage()[0]['sampled_total'] == 0


def test_vibe_card_boundaries_reuse_one_response_and_refresh_after_scores_or_scope_change(file_backed_store, monkeypatch):
    from yt_playlist.rec import vibe_fit

    store = file_backed_store
    calls = []
    boundaries = vibe_fit.boundaries

    def count(rows):
        calls.append(len(rows))
        return boundaries(rows)

    monkeypatch.setattr(vibe_fit, 'boundaries', count)
    keys = {}
    recordings = {}
    for name, score, library in [('low', .55, True), ('high', .60, True), ('outside', .99, False)]:
        item = store.tracks.upsert_track(name, name, 'Artist', library=library)
        keys[name] = store.tracks.catalog_subject(item)['identity_key']
        with store.conn:
            recording_id = store.conn.execute('SELECT id FROM recordings WHERE identity_key=?', (keys[name],)).fetchone()[0]
            recordings[name] = recording_id
            save_measured_vibe(store.conn, recording_id, 'relax', score, 'sample-current')

    prediction = {'suitability': {'relax': .60}}
    with store.read_view(pinned=True) as reader:
        assert reader.vibe_predictions.categorize(prediction)['vibes'] == ['relax']
        assert reader.vibe_predictions.categorize(prediction)['vibes'] == ['relax']
        assert calls == [2]
    assert store.vibe_predictions.categorize(prediction)['vibes'] == ['relax']
    assert calls == [2, 2]
    with store.conn:
        save_measured_vibe(store.conn, recordings['high'], 'relax', .90, 'sample-updated')
    assert store.vibe_predictions.categorize(prediction)['vibes'] == []
    assert calls == [2, 2, 2]
    with store.conn:
        save_measured_vibe(store.conn, recordings['high'], 'relax', .60, 'sample-restored')
    assert store.vibe_predictions.categorize(prediction)['vibes'] == ['relax']
    assert calls == [2, 2, 2, 2]
    account = store.accounts.upsert_account('main', None, True)
    assert store.history.record_play_event(account, keys['outside'], 'outside', 100, source_timezone='UTC')
    assert store.vibe_predictions.categorize(prediction)['vibes'] == []
    assert calls == [2, 2, 2, 2, 3]


@pytest.mark.usefixtures('native_sql_calls', 'relax_joint_channel')
def test_current_scores_have_exact_original_inputs_and_no_json_score_copy(versioned_store, monkeypatch):
    store = versioned_store
    track(store, 'original')
    _tid, target = track(store, 'target')
    values = capture(store, 'original')
    drain(store)
    prediction = store.conn.execute("SELECT p.* FROM recording_vibes v JOIN predictions p ON p.id=v.prediction_id "
        "JOIN recordings r ON r.id=v.recording_id WHERE r.identity_key=? AND v.vibe='relax'", (target,)).fetchone()
    assert prediction['lineage_complete'] == 1 and prediction['kind'] == 'artist_genre'
    coverage = {row['label']: row for row in store.vibe_predictions.training_coverage()}
    assert set(coverage) == {'Relax', 'Focus', 'Cruise', 'Energize', 'Lift my mood', 'Let off steam'}
    relax = coverage['Relax']
    assert (relax['sampled_total'], relax['predicted_total'], relax['play_total']) == (1, 1, 0)
    assert not relax['has_reference']
    lineage = vibe_provenance.read(store.conn,prediction['id'])
    inputs = [store.conn.execute('SELECT * FROM measurements WHERE id=?',(mid,)).fetchone() for mid in lineage['inputs']]
    assert len(inputs) == 1 and inputs[0]['source'] == 'audio_measurement'
    assert inputs[0]['vibe'] == 'relax'
    assert {row[0] for row in store.conn.execute('SELECT sample_id FROM measurement_samples WHERE measurement_id=?',
                                                (inputs[0]['id'],))} == {value['id'] for value in values}
    assert lineage['artists']
    assert all('vibes' not in json.loads(profile_files.read(store.conn,'recording',key))
               for key, in store.conn.execute('SELECT identity_key FROM recordings WHERE musical_profile_version IS NOT NULL'))
    before = {table: list(map(tuple, store.conn.execute(f'SELECT * FROM {table}'))) for table in (
        'measurements', 'predictions', 'recording_vibes')}
    with store.conn:
        content_work.enqueue(store.conn, (target,))
    drain(store)
    for table, rows in before.items():
        assert list(map(tuple, store.conn.execute(f'SELECT * FROM {table}'))) == rows
    monkeypatch.setattr(audio_vibe_specialists, 'identity', lambda: 'new-model')
    relax = store.vibe_predictions.training_coverage()[0]
    assert (relax['sampled_total'], relax['predicted_total']) == (1, 1)
    drain(store)
    refreshed = list(map(tuple, store.conn.execute('SELECT * FROM measurements')))
    assert refreshed == before['measurements']
    current = store.conn.execute("SELECT p.* FROM recording_vibes v JOIN predictions p ON p.id=v.prediction_id "
        "JOIN recordings r ON r.id=v.recording_id WHERE r.identity_key=? AND v.vibe='relax'", (target,)).fetchone()
    assert (current['score'], current['support']) == (prediction['score'], prediction['support'])
    assert current['id'] == prediction['id']
    assert store.conn.execute('SELECT 1 FROM predictions WHERE id=?',
                              (prediction['id'],)).fetchone() is not None
    rid = store.conn.execute('SELECT id FROM recordings WHERE identity_key=?', (target,)).fetchone()[0]
    assert store.vibe_predictions._current(rid)['version'] == store.vibe_predictions.overlay(
        {target: {}})[target]['vibes']['inputs_version']
    with pytest.raises(sqlite3.IntegrityError, match='immutable'), store.conn:
        store.conn.execute("UPDATE vibe_versions SET value='changed' WHERE id=1")
    reopened = Store(store._db_path)
    try:
        reopened.conn.execute('PRAGMA synchronous=OFF')
        reopened.init_schema()
        assert reopened.vibe_predictions._current(rid)['version'] == store.vibe_predictions._current(rid)['version']
    finally:
        reopened.conn.close()
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
    plan = ' '.join(str(tuple(row)) for row in store.conn.execute(
        "EXPLAIN QUERY PLAN SELECT recording_id,score FROM recording_vibes WHERE vibe='relax' ORDER BY score DESC,recording_id LIMIT 10"))
    assert 'idx_recording_vibe_rank' in plan and 'TEMP B-TREE' not in plan


def test_old_scores_remain_served_without_remeasurement_when_only_stamp_changes(versioned_store, monkeypatch):
    store = versioned_store
    _tid, original = track(store, 'original')
    _tid, target = track(store, 'target')
    samples = capture(store, 'original')
    retired = 'recording-vibes-1/measured-vibes-2/subgenres-only-1/shared-classifier'
    with monkeypatch.context() as patch:
        patch.setattr(vibe_recording_rules, 'version', lambda: retired)
        patch.setattr(vibe_preparation, 'version', lambda: retired)
        drain(store, batch=1)
    before = {row[0] for row in store.conn.execute('SELECT id FROM measurements')}
    receipts = store.audio_vibes.sample_receipts(samples[0]['run_id'])
    assert before
    assert store.vibe_predictions.fit_scores([original, target], 'relax').keys() == {original, target}
    assert store.vibe_predictions.ranked('relax')
    embedded = {original: {'dimensions': {'kept': True},
        'vibes': {'inputs_version': retired, 'fits': {'relax': {'score': 1}}}}}
    assert store.vibe_predictions.overlay(embedded)[original]['vibes']['fits']['relax']['source'] == 'audio_measurement'
    assert store.vibe_predictions.joint_inputs('relax', 32)
    artist = store.conn.execute('SELECT artist_key FROM recording_vibes WHERE recording_id=? AND vibe=?',
                                (store.conn.execute('SELECT id FROM recordings WHERE identity_key=?',
                                                    (original,)).fetchone()[0], 'relax')).fetchone()[0]
    group = json.dumps(['artist', artist, None], separators=(',', ':'))
    assert store.vibe_predictions.groups([group])[group]['stats']

    # The ordinary worker need not recreate old measurements to serve them.
    assert not vibe_preparation.due(store)
    drain(store, batch=1)
    keys = [original, *(f'unknown-{index}' for index in range(512)), target, original]
    with store.read_view() as reader:
        queries = []
        reader.conn.set_trace_callback(queries.append)
        try:
            assert reader.vibe_predictions.fit_scores(keys, 'relax').keys() == {original, target}
        finally:
            reader.conn.set_trace_callback(None)
    [query] = [sql for sql in queries if sql.lstrip().startswith(('SELECT', 'WITH'))]
    assert 'recordings' in query and 'served_vibe_fits' in query
    profiles = store.vibe_predictions.overlay({original: {}, target: {}})
    for profile in profiles.values():
        assert profile['vibes']['fits']['relax']['score'] is not None
        assert set(profile['vibes']['intensity_fits']) == {'release', 'energize'}
    assert profiles[original]['vibes']['fits']['relax']['source'] == 'audio_measurement'
    assert profiles[target]['vibes']['fits']['relax']['source'] == 'artist_genre'
    after = {row[0] for row in store.conn.execute('SELECT id FROM measurements')}
    assert before == after
    assert store.audio_vibes.sample_receipts(samples[0]['run_id']) == receipts
    assert store.vibe_predictions.joint_inputs('relax', 32)
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()


def test_old_maintenance_stamp_is_adopted_without_replaying_samples(versioned_store):
    store = versioned_store
    track(store, 'original')
    capture(store, 'original')
    drain(store, batch=1)
    before = list(store.conn.execute('SELECT id,input_digest FROM measurements ORDER BY id'))
    with store.conn:
        store.conn.execute("UPDATE rec_vibe_pending SET cursor='old/code/labels' WHERE position=0")
    assert vibe_preparation.due(store)
    drain(store, batch=1)
    assert list(store.conn.execute('SELECT id,input_digest FROM measurements ORDER BY id')) == before
    assert not vibe_preparation.due(store)


def test_measurements_reject_wrong_recording_and_changes_to_original_evidence(store):
    _tid, one = track(store, 'one')
    _tid, two = track(store, 'two')
    capture(store, 'one')
    capture(store, 'two', calm=False)
    drain(store)
    own = store.conn.execute("SELECT m.* FROM measurements m JOIN recordings r ON r.id=m.recording_id "
                             "WHERE r.identity_key=? AND m.vibe='relax'", (one,)).fetchone()
    other_sample = store.conn.execute("SELECT s.id FROM sample_attributes s JOIN recordings r ON r.id=s.recording_id "
                                      'WHERE r.identity_key=? LIMIT 1', (two,)).fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError, match='another recording'), store.conn:
        store.conn.execute('INSERT INTO measurement_samples VALUES (?,?)', (own['id'], other_sample))
    with pytest.raises(sqlite3.IntegrityError, match='immutable'), store.conn:
        store.conn.execute("UPDATE measurements SET vibe='release' WHERE id=?", (own['id'],))
    with pytest.raises(sqlite3.IntegrityError, match='Retire measurement'), store.conn:
        store.conn.execute('UPDATE sample_attributes SET recording_id=? WHERE id=?', (own['recording_id'], other_sample))


def test_missing_or_misidentified_files_fall_back_and_can_be_recovered(store):
    _tid, original = track(store, 'original')
    _tid, target = track(store, 'target')
    first = capture(store, 'original')
    drain(store)
    before = fits(store, target)
    newer = capture(store, 'original', calm=False)
    row = store.conn.execute('SELECT filename FROM sample_attributes WHERE id=?', (newer[0]['id'],)).fetchone()
    Path(row[0]).unlink()
    drain(store)
    assert fits(store, target) == before
    # A valid content-addressed file from a different excerpt is still not this sample.
    wrong = store.conn.execute('SELECT filename FROM sample_attributes WHERE id=?', (newer[1]['id'],)).fetchone()[0]
    with store.conn:
        store.conn.execute('UPDATE sample_attributes SET filename=? WHERE id=?', (wrong, first[0]['id']))
    drain(store)
    assert fits(store, original)['relax']['support'] == pytest.approx(2. / 3.)
    assert 0. < fits(store, target)['relax']['support'] < before['relax']['support']
    admitted = store.conn.execute(
        "SELECT sample_id FROM measurement_samples s JOIN recording_vibes v ON v.measurement_id=s.measurement_id "
        "JOIN recordings r ON r.id=v.recording_id WHERE r.identity_key=? AND v.vibe='relax'", (original,))
    assert {row[0] for row in admitted} == {row['id'] for row in newer[1:]}
    assert len(store.audio_vibes.samples(first[0]['run_id'])) == 2


def test_exact_video_reassociation_retracts_old_vote_and_preserves_history(store):
    _tid, original = track(store, 'original')
    tid, canonical = track(store, 'canonical')
    _tid, target = track(store, 'target')
    capture(store, 'original')
    capture(store, 'canonical', calm=False)
    drain(store)
    old = list(map(tuple, store.conn.execute('SELECT * FROM measurements')))
    rid = store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (tid,)).fetchone()[0]
    store.tracks.associate_youtube_item(
        'original', rid, source='verified', evidence={'same': True}, now=300, same_recording=True)
    assert store.conn.execute("SELECT recording_id FROM sample_attributes WHERE video_id='original'").fetchone()[0] == rid
    drain(store, batch=1)
    assert fits(store, target)['relax']['recordings'] == 1
    assert set(old) <= set(map(tuple, store.conn.execute('SELECT * FROM measurements')))
    assert not store.conn.execute('SELECT 1 FROM recording_vibes v JOIN recordings r ON r.id=v.recording_id '
                                  'WHERE r.identity_key=?', (original,)).fetchone()
    assert fits(store, canonical)['relax']['source'] == 'audio_measurement'
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()


@pytest.fixture
def dense_cohort_store(tmp_path, monkeypatch, native_sql_calls, _pristine_current_schema):
    # This owner measures real cohort SQL, inference and exact persisted
    # lineage. Catalog curation and concurrent snapshot admission are below
    # its boundary; retain the full 2,000 donors and all relational guards.
    from yt_playlist.core.db_diagnostics import DiagnosticCursor
    from yt_playlist.util import genre_catalog

    # Keep native SQLite iteration beneath the repository; per-row diagnostic
    # clocks and handle admission do not establish cohort or lineage behavior.
    monkeypatch.setattr(DiagnosticCursor, '__next__', sqlite3.Cursor.__next__)
    bound_catalog(monkeypatch, entries=(('psybient', 'Psybient'),))
    stamp = vibe_score_versions.serving_prefix() + 'completed-cohort-models'
    monkeypatch.setattr(vibe_preparation, 'version', lambda: stamp)
    monkeypatch.setattr(vibe_recording_rules, 'version', lambda: stamp)
    store = Store(tmp_path / 'dense-cohort.db')
    try:
        store.conn.execute('PRAGMA synchronous=OFF')
        initialize_consumer(store, _pristine_current_schema, snapshot_guards=False)
        # The controlled input uses one genre and has no ancestry edges.
        monkeypatch.setattr(genre_catalog, '_parents', lambda: {})
        store.conn.execute('PRAGMA wal_autocheckpoint=0')
        with mock_snapshot_coordinator(store, monkeypatch):
            yield store
    finally:
        store.conn.close()


def test_dense_cohort_finishes_one_recording_with_exact_inputs(
        dense_cohort_store, relax_joint_channel, monkeypatch, _pristine_current_schema):
    """A common cohort must not permanently exceed a per-page row ceiling."""
    store = dense_cohort_store
    _tid, target = catalog_track(store, 'target')
    artist = store.vibe_predictions.inputs([target])[target]['artist']
    stamp = vibe_preparation.version()
    # Controlled density fixture: 2,000 measured Relax inputs shared by all
    # three cohorts. The regression is dense evidence for one prediction.
    # The worker captures the target normally. Donors are controlled accepted
    # inputs and original measurements, not an ingestion/provider-selection test.
    # Keep all 2,000 real SQL subjects without repeating metadata selection and
    # artist observation for each of the already-defined cohort contributors.
    first = store.conn.execute('SELECT coalesce(max(id),0)+1 FROM recordings').fetchone()[0]
    first_entry = store.conn.execute('SELECT coalesce(max(id),0)+1 FROM track_sources').fetchone()[0]
    donors = [(first+i, f'dense-{i}', f'Dense {i}') for i in range(2000)]
    donor_inputs = {'library': {'genre': 'Psybient', 'year': None, 'audio': {}}, 'discovered': None}
    donor_digest = hashlib.sha256(json.dumps(donor_inputs, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    accepted = (*prepared_inputs.flatten(donor_inputs), 1, donor_digest, 1)
    with store.conn:
        store.conn.executemany("INSERT INTO recordings(id,identity_key,title,artist) VALUES (?,?,?,'Shared artist')", donors)
        end = first + len(donors)
        store.conn.execute('INSERT INTO track_sources(id,recording_id,video_id,title,artist,library_origin,source_type) '
            "SELECT ?+id-?,id,identity_key,title,artist,'fixture','youtube' FROM recordings WHERE id>=? AND id<?",
            (first_entry, first, first, end))
        columns = ','.join(prepared_inputs.COLUMNS)
        store.conn.execute(f'INSERT INTO prepared_recording_inputs(recording_id,{columns}) SELECT id,'
            + ','.join('?' for _ in accepted) + ' FROM recordings WHERE id>=? AND id<?',
            (*accepted, first, end))
        store.conn.execute("INSERT OR IGNORE INTO genre_catalog(key,name,source) VALUES ('psybient','Psybient','custom')")
        version = 'model_version_id'
        stored_version = vibe_versions.intern(store.conn, stamp)
        first_measurement = store.conn.execute('SELECT coalesce(max(id),0)+1 FROM measurements').fetchone()[0]
        store.conn.execute(
            f'INSERT INTO measurements(id,recording_id,vibe,score,support,source,{version},input_digest,measured_at) '
            "SELECT ?+id-?,id,'relax',.8,1,'audio_measurement',?,'density',1 "
            'FROM recordings WHERE id>=? AND id<?',
            (first_measurement, first, stored_version, first, end))
        store.conn.execute('INSERT INTO recording_vibes '
            f"SELECT recording_id,vibe,score,support,source,id,NULL,{version},?,'psybient',NULL,NULL "
            'FROM measurements WHERE recording_id>=? AND recording_id<?', (artist, first, end))
        store.conn.execute('UPDATE rec_musical_sources SET pending_position=NULL,pending_cursor=NULL')
        store.conn.execute('DELETE FROM rec_vibe_pending WHERE position>0')
        store.conn.execute('UPDATE recordings SET content_pending_position=NULL,content_pending_revision=NULL '
                           'WHERE id>=? AND id<?', (first, end))
        content_work.enqueue(store.conn, (target,))
    # This bulk fixture has a dense artist cohort. Let SQLite select its
    # existing ordered index from the actual distribution. Statistics cost
    # is timed too.
    store.conn.execute('ANALYZE recording_vibes')
    assert not store.prepared_content.missing_unqueued(1)
    store._snapshot_revisions = _pristine_current_schema.bind_revisions(store.conn)
    # Dense originals are scored by the evidence rule without a fit cycle.
    started = time.monotonic()
    assert Preparation(store).capture(1000)
    elapsed = time.monotonic() - started
    assert fits(store, target)['relax']['recordings'] == 2000
    assert elapsed < 3., f'Dense one-recording scoring took {elapsed:.3f}s'
    pid = store.conn.execute("SELECT v.prediction_id FROM recording_vibes v JOIN recordings r ON r.id=v.recording_id "
                             "WHERE r.identity_key=? AND v.vibe='relax'", (target,)).fetchone()[0]
    assert vibe_provenance.read(store.conn, pid)['inputs'] == list(range(first_measurement, first_measurement + len(donors)))


def test_cohort_fanout_keeps_partial_evidence_and_model_refresh_visits_every_recording(dense_cohort_store):
    from yt_playlist.core.audio_vibe_contract import INTENSITY_CHANNELS
    from yt_playlist.rec import vibe_prediction

    store = dense_cohort_store
    keys = ('a-measured', 'b-partial', 'c-fallback', 'd-unrelated', 'e-unprepared')
    channels = (*home_vibe.PRESETS, *INTENSITY_CHANNELS)
    stamp = vibe_preparation.version()
    with store.conn:
        store.conn.executemany('INSERT INTO recordings(id,identity_key,title,artist) VALUES (?,?,?,?)',
                               [(index, key, key, 'Shared') for index, key in enumerate(keys, 1)])
        version = 'model_version_id'
        stored_version = vibe_versions.intern(store.conn, stamp)
        originals = [(index, 1, channel) for index, channel in enumerate(channels, 1)]
        originals.append((len(originals) + 1, 2, 'relax'))
        store.conn.executemany(f'INSERT INTO measurements(id,recording_id,vibe,score,support,source,{version},'
            "input_digest,measured_at) VALUES (?,?,?,.8,1,'provider_measurement',?,'fixture',1)",
            [(*row, stored_version) for row in originals])
        store.conn.executemany('INSERT INTO recording_vibes VALUES (?,?,.8,1,\'provider_measurement\',?,NULL,?, '
            '\'[1]\',\'psybient\',NULL,NULL)',
            [(rid, channel, mid, stored_version) for mid, rid, channel in originals])
        store.conn.executemany('INSERT INTO recording_vibes VALUES (?,?,.5,0,\'heuristic\',NULL,NULL,?, '
            '?,?,NULL,NULL)', [(2, 'energize', stored_version, '[1]', 'psybient'),
                              (3, 'relax', stored_version, '[1]', 'psybient'),
                              (4, 'relax', stored_version, '[2]', None)])
        content_work.acknowledge(store.conn, content_work.pending(store.conn, -1))
        store.conn.execute('DELETE FROM rec_vibe_pending WHERE position>0')

    def drain_pages():
        for _ in range(2 * len(keys) + 3):
            if not store.vibe_predictions.pending():
                return
            assert store.vibe_predictions.fanout(1)
        pytest.fail('Single-recording fanout pages did not finish')

    # Each dependency kind must retain partially measured and unmeasured
    # recipients, without reprocessing independent measured recordings.
    for group in vibe_prediction.groups('[1]', 'psybient'):
        store.vibe_predictions.repository.queue([group])
        drain_pages()
        assert {key for key, _ in content_work.pending(store.conn, 10)} == {
            'b-partial', 'c-fallback'}
        with store.conn:
            content_work.acknowledge(store.conn, content_work.pending(store.conn, -1))
    assert not store.vibe_predictions.pending()
    assert not content_work.pending(store.conn, 10)
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()


def test_model_refreshes_coalesce_without_rewinding_an_active_sweep(dense_cohort_store):
    store = dense_cohort_store
    repo = store.vibe_predictions.repository
    keys = ('a', 'b', 'c')
    with store.conn:
        store.conn.executemany('INSERT INTO recordings(identity_key,title,artist) VALUES (?,?,?)',
                               [(key, key, 'Shared') for key in keys])
        content_work.acknowledge(store.conn, content_work.pending(store.conn, -1))
    repo.queue(['*'])
    for cursor in keys:
        assert repo.fanout(1)
        assert repo.pending()['cursor'] == cursor
        repo.queue(['*'])
        assert repo.pending()['cursor'] == cursor
    first_sweep = dict(content_work.pending(store.conn, 10))
    assert store.conn.execute("SELECT count(*) FROM rec_vibe_pending WHERE group_key='*next'").fetchone()[0] == 1
    assert repo.fanout(1)
    assert repo.pending()['cursor'] == ''
    for cursor in keys:
        assert repo.fanout(1)
        assert repo.pending()['cursor'] == cursor
    assert repo.fanout(1)
    assert repo.pending() is None
    refreshed = content_work.pending(store.conn, 10)
    assert [key for key, _ in refreshed] == list(keys)
    assert all(revision > first_sweep[key] for key, revision in refreshed)


@pytest.mark.parametrize('scope', prepared_inputs.SCOPES)
def test_refresh_writes_prepared_inputs_without_schema_probes(versioned_store, scope):
    store = versioned_store
    _entry, recording = track(store, 'prepared-rollover')
    keys = recording, 'unresolved|artist'
    payload = dict.fromkeys(prepared_inputs.SCOPES)
    payload[scope] = {'genre': 'Psybient', 'year': None, 'audio': {'bpm': 118, 'mood_relaxed': .6}}
    with store.conn:
        content_work.acknowledge(store.conn, content_work.pending(store.conn, -1))
        for key in keys:
            prepared_inputs.upsert(store.conn, key, payload, '0' * 64, 1, 1)

    statements = []
    store.conn.set_trace_callback(statements.append)
    try:
        for turn in (2, 3):
            payload[scope]['audio']['bpm'] += 1
            with store.conn:
                content_work.enqueue(store.conn, keys, bump=False)
            pending = store.prepared_content.pending()
            assert {key for key, _rev in pending} == set(keys)
            assert store.prepared_content.publish_capture(
                [(key, rev, json.dumps(payload), str(turn) * 64, True) for key, rev in pending], turn) == 2
            assert not store.prepared_content.has_pending()
            accepted = store.conn.execute('SELECT * FROM prepared_recording_inputs').fetchall()
            assert len(accepted) == 2
            for row in accepted:
                assert prepared_inputs.payload(row) == payload
                assert row[f'{scope}_audio_fields'] == (prepared_inputs.AUDIO_BITS['bpm']
                                                         | prepared_inputs.AUDIO_BITS['mood_relaxed'])
                assert all(f'{cohort}_energy' not in row.keys() for cohort in prepared_inputs.SCOPES)
    finally:
        store.conn.set_trace_callback(None)
    assert not [sql for sql in statements if any(probe in sql.lower() for probe in
                ('table_info', 'table_xinfo', 'sqlite_schema', 'sqlite_master'))]
