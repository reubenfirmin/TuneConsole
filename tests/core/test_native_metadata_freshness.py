"""Accepted deliveries advance independently of native model-input revisions."""
from dataclasses import replace
from contextlib import contextmanager
import json

import pytest

from tests.core.test_metadata_runtime import entry, runtime_store
from tests.test_audio_vibes import sample
from yt_playlist.repos import metadata_runtime_files as files
from yt_playlist.core import native_metadata_policy
from yt_playlist.repos import metadata_native
from yt_playlist.repos import content_work
from yt_playlist.repos.metadata_observations import MetadataObservation
from yt_playlist.composition.store import Store


def observation(value=.8, **changes):
    return replace(MetadataObservation('mood_party', value, 'recording', 'native-id', 'prediction',
        unit='classifier_probability', model_version='classifier-1'), **changes)


def record(store, track, values, run, at, provider='native'):
    store.enrichment_state.record_metadata_observations(track, provider, values, run_id=run, now=at)


def source(provider='native', scope='recording', entity='native-id'):
    return (provider, scope, entity)


def source_id(store, provider='native', scope='recording', entity='native-id'):
    return store.conn.execute(
        'SELECT id FROM rec_musical_sources WHERE provider=? AND scope=? AND entity_id=?',
        (provider, scope, entity),
    ).fetchone()[0]


def inputs(store, key=None):
    return metadata_native.source_values(store.conn, key or source())


def test_vibe_capture_guards_source_file_without_blocking_its_own_provenance(runtime_store):
    store = runtime_store
    track, _ = entry(store)
    store.audio_vibes.save_sample({**sample(), 'video_id': 'video'}, 10)
    record(store, track, [observation()], 'first', 10)

    with store.read_snapshot() as snapshot:
        facts = snapshot.store.vibe_predictions.repository.input_facts(['song|artist'])
        assert facts['song|artist']['sources']['video']['sources'][0]['file']
        store.vibe_predictions.repository.reserve_provenance([{'digest': bytes(32), 'size': 1}])
        assert snapshot.publish(lambda: None, validate_inputs=True)

    with store.read_snapshot() as snapshot:
        snapshot.store.vibe_predictions.repository.input_facts(['song|artist'])
        record(store, track, [observation(.1)], 'second', 20)
        assert not snapshot.publish(lambda: pytest.fail('Published stale source file'), validate_inputs=True)


def test_newer_identical_delivery_blocks_older_changes_and_changed_replay(runtime_store):
    store = runtime_store
    track, _ = entry(store)
    record(store, track, [observation()], 'first', 10)
    record(store, track, [observation()], 'newest', 30)
    record(store, track, [observation(.1)], 'late', 20)
    assert inputs(store)['mood_party']['value'] == .8
    with pytest.raises(ValueError, match='cannot change its result'):
        record(store, track, [observation(.2)], 'newest', 30)
    assert inputs(store)['mood_party']['value'] == .8


def test_identical_deliveries_keep_input_revision_files_and_work_unchanged(runtime_store):
    store = runtime_store
    track, _ = entry(store)
    record(store, track, [observation()], 'first', 10)
    before = inputs(store)
    work = ('SELECT id,pending_position,pending_cursor FROM rec_musical_sources ORDER BY id',
            'SELECT identity_key,position,revision FROM content_refreshes ORDER BY identity_key')
    rows = [list(map(tuple, store.conn.execute(sql))) for sql in work]
    revision = store.conn.execute('SELECT revision FROM rec_musical_sources').fetchone()[0]
    paths = {path: path.read_bytes() for path in files.directory(store.conn).rglob('*.json')}
    for number in range(20):
        record(store, track, [observation()], 'unchanged-'+str(number), 30+number)
    assert inputs(store) == before
    assert rows == [list(map(tuple, store.conn.execute(sql))) for sql in work]
    assert tuple(store.conn.execute('SELECT revision,accepted_run,accepted_at FROM rec_musical_sources').fetchone()) == (
        revision, 'unchanged-19', 49)
    assert paths == {path: path.read_bytes() for path in files.directory(store.conn).rglob('*.json')}
    for table in ('metadata_deliveries', 'native_metadata_observations'):
        assert not store.conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone()


def test_equal_time_first_delivery_wins_and_replay_does_not_renew_its_time(runtime_store):
    store = runtime_store
    track, _ = entry(store)
    record(store, track, [observation()], 'first', 10)
    record(store, track, [observation(.1)], 'tie', 10)
    assert inputs(store)['mood_party']['value'] == .8
    record(store, track, [observation()], 'first', 100)
    record(store, track, [observation(.3)], 'next', 20)
    assert inputs(store)['mood_party']['value'] == .3


def test_partial_deliveries_keep_other_fields_and_exact_run_result(runtime_store):
    store = runtime_store
    track, _ = entry(store)
    mood, dance = observation(), observation(.4, field='danceability')
    record(store, track, [mood, dance], 'initial', 10)
    record(store, track, [mood], 'partial', 30)
    record(store, track, [observation(.1, field='danceability')], 'late', 20)
    assert {key: value['value'] for key, value in inputs(store).items()} == {'mood_party': .8, 'danceability': .4}
    with pytest.raises(ValueError, match='cannot change its result'):
        record(store, track, [mood, dance], 'partial', 30)
    record(store, track, [observation(.6, field='danceability')], 'new-danceability', 40)
    assert {key: value['value'] for key, value in inputs(store).items()} == {'mood_party': .8, 'danceability': .6}
    assert inputs(store)['mood_party']['provenance']['model_version'] == 'classifier-1'


def test_first_partial_update_keeps_attribution_from_an_existing_raw_document():
    payload = observation(match_evidence={'recording_mbid': 'original-recording',
                                          'input_title': 'Original title'}).payload()
    previous = {'observations': {'mood_party': native_metadata_policy.profile_value(payload)},
                'field_sources': {'mood_party': ['original', 10]},
                'raw': [payload], 'run_id': 'original', 'at': 10}

    partial = native_metadata_policy.fold_observations(
        previous, [observation(.4, field='danceability').payload()], 'partial', 20)
    assert partial['attributions']['mood_party']['match_evidence'] == payload['match_evidence']
    replaced = native_metadata_policy.fold_observations(
        partial, [observation(.1, match_evidence={'recording_mbid': 'replacement'}).payload()], 'changed', 30)
    historical = next(item for item in replaced['history'] if item[0] == 'mood_party')
    assert historical[4:6] == ['original', 10]
    assert historical[9]['match_evidence'] == payload['match_evidence']
    assert replaced['attributions']['mood_party']['match_evidence'] == {'recording_mbid': 'replacement'}


def test_new_model_provenance_is_a_real_input_change(runtime_store):
    store = runtime_store
    track, _ = entry(store)
    record(store, track, [observation()], 'first', 10)
    revision = store.conn.execute('SELECT revision FROM rec_musical_sources').fetchone()[0]
    with store.conn:
        store.conn.execute('UPDATE rec_musical_sources SET pending_position=NULL,pending_cursor=NULL')
    record(store, track, [observation(model_version='classifier-2')], 'new-model', 30)
    sid = source_id(store)
    dependencies, references = store.musical_profiles.source_dependencies(sid)
    values, pending, _ = store.musical_profiles.source_input(sid, observation_ids=references)
    assert values['observations']['mood_party']['value'] == .8
    assert values['observations']['mood_party']['provenance']['model_version'] == 'classifier-2'
    assert pending[0] == revision+1


def test_same_run_shared_source_can_link_another_recording(runtime_store):
    store = runtime_store
    first, _ = entry(store, 'first')
    second, _ = entry(store, 'second')
    record(store, first, [observation(scope='artist', match_evidence={'input_title': 'First'})], 'shared', 10)
    record(store, second, [observation(scope='artist', match_evidence={'input_title': 'Second'})], 'shared', 10)
    assert store.conn.execute('SELECT count(*) FROM rec_musical_links').fetchone()[0] == 2
    with pytest.raises(ValueError, match='cannot change its result'):
        record(store, second, [observation(scope='artist', model_version='different')], 'shared', 10)


def test_identical_acceptance_during_profile_calculation_keeps_publication(runtime_store, monkeypatch):
    from yt_playlist.rec import musical_preparation, musical_profiles
    store = runtime_store
    track, _ = entry(store)
    record(store, track, [observation()], 'first', 10)
    calculate = musical_profiles.source_profile

    def accept_unchanged(values):
        result = calculate(values)
        record(store, track, [observation()], 'newest', 30)
        return result

    monkeypatch.setattr(musical_profiles, 'source_profile', accept_unchanged)
    assert musical_preparation.source_step(store, 40)
    assert not store.musical_profiles.pending()
    assert store.conn.execute('SELECT count(musical_profile_version) FROM rec_musical_sources').fetchone()[0] == 1


def test_changed_link_during_profile_calculation_still_prevents_publication(runtime_store, monkeypatch):
    from yt_playlist.rec import musical_preparation, musical_profiles
    store = runtime_store
    track, _ = entry(store)
    record(store, track, [observation()], 'first', 10)
    calculate = musical_profiles.source_profile

    def unlink(values):
        result = calculate(values)
        with store.conn:
            store.conn.execute('DELETE FROM rec_musical_links')
        return result

    monkeypatch.setattr(musical_profiles, 'source_profile', unlink)
    assert not musical_preparation.source_step(store, 40)
    assert store.conn.execute('SELECT count(musical_profile_version) FROM rec_musical_sources').fetchone()[0] == 0


def test_a_reader_consuming_the_delivery_token_still_guards_it(runtime_store):
    from yt_playlist.core.db_revisions import keyed_reads
    store = runtime_store
    track, _ = entry(store)
    record(store, track, [observation()], 'first', 10)
    sid = source_id(store)
    with store.read_snapshot() as snapshot:
        with keyed_reads(snapshot.store, 'rec_musical_links', [sid], column='source_id'):
            row = snapshot.store.conn.execute('SELECT delivery_id FROM rec_musical_links WHERE source_id=?',
                                              (sid,)).fetchone()
        assert row[0] == 'first'
        record(store, track, [observation()], 'newest', 30)
        assert not snapshot.publish(lambda: pytest.fail('Published stale delivery bookkeeping'), validate_inputs=True)


@pytest.mark.parametrize('change', [dict(provider='other'), dict(scope='artist'), dict(entity_id='other-id')])
def test_acceptance_is_scoped_to_provider_and_source_entity(runtime_store, change):
    store = runtime_store
    track, _ = entry(store)
    record(store, track, [observation()], 'same-run', 30)
    provider = change.get('provider', 'native')
    value = observation(.1, **{key: value for key, value in change.items() if key != 'provider'})
    record(store, track, [value], 'same-run', 10, provider)
    key = source(provider, value.scope, value.entity_id)
    assert inputs(store, key)['mood_party']['value'] == .1
    assert inputs(store)['mood_party']['value'] == .8


def test_freshness_survives_reopen(runtime_store):
    store = runtime_store
    track, _ = entry(store)
    record(store, track, [observation()], 'first', 10)
    record(store, track, [observation()], 'newest', 30)
    moved = Store(store._db_path)
    try:
        moved.init_schema()
        record(moved, track, [observation(.1)], 'late', 20)
        assert inputs(moved)['mood_party']['value'] == .8
        with pytest.raises(ValueError, match='cannot change its result'):
            record(moved, track, [observation(.1)], 'newest', 30)
        assert not moved.conn.execute('PRAGMA foreign_key_check').fetchone()
    finally:
        moved.conn.close()


def test_failed_publication_rolls_back_freshness_and_allows_retry(runtime_store, monkeypatch):
    store = runtime_store
    track, _ = entry(store)
    record(store, track, [observation()], 'first', 10)
    record(store, track, [observation()], 'newest', 30)
    def selected():
        rows = {'sources': list(map(tuple, store.conn.execute('SELECT * FROM rec_musical_sources'))),
                'work': content_work.pending(store.conn, -1)}
        rows['selected_files'] = list(map(tuple, store.conn.execute("SELECT * FROM collection_file_writes "
                                                                  "WHERE kind='runtime-metadata' AND selected=1")))
        return rows
    before = selected()
    publish = store.enrichment_state.files.write_reserved
    interrupted = []

    @contextmanager
    def interrupt(*args, **kwargs):
        assert not store.conn.in_transaction
        with publish(*args, **kwargs):
            interrupted.extend(args[0])
            raise RuntimeError('interrupted publication')
            yield

    monkeypatch.setattr(store.enrichment_state.files, 'write_reserved', interrupt)
    with pytest.raises(RuntimeError, match='interrupted publication'):
        record(store, track, [observation(.2)], 'failed', 40)
    assert selected() == before
    assert inputs(store)['mood_party']['value'] == .8
    assert not store.conn.in_transaction
    assert len(interrupted) == 1
    pending = store.conn.execute("SELECT file_status FROM collection_file_writes "
                                 "WHERE kind='runtime-metadata' AND file_address=?",
                                 (interrupted[0]['file_id'],)).fetchone()
    assert tuple(pending) == ('pending',)
    monkeypatch.setattr(store.enrichment_state.files, 'write_reserved', publish)
    record(store, track, [observation(.3)], 'retry', 40)
    record(store, track, [observation(.1)], 'late', 35)
    assert inputs(store)['mood_party']['value'] == .3


def test_unchanged_delivery_freshness_is_rolled_back_with_its_caller(runtime_store):
    from yt_playlist.repos import metadata_observations
    store = runtime_store
    track, _ = entry(store)
    record(store, track, [observation()], 'first', 10)
    before = list(store.conn.iterdump())
    with pytest.raises(RuntimeError, match='caller rollback'):
        with store.conn:
            metadata_observations.record(store.conn, track, 'native', [observation()], run_id='failed', now=50)
            raise RuntimeError('caller rollback')
    assert list(store.conn.iterdump()) == before
    record(store, track, [observation(.2)], 'next', 40)
    assert inputs(store)['mood_party']['value'] == .2


