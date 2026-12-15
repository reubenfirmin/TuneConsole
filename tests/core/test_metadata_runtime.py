"""Runtime metadata keeps bounded facts and reads optional detail from JSON."""
import json
import time
from yt_playlist.core import sqlite as sqlite3
from contextlib import closing, contextmanager

import pytest
from tests.metadata_provenance_support import metadata_provenance

from yt_playlist.core import fao
from yt_playlist.repos import metadata_writes as metadata
from yt_playlist.repos import metadata_native
from tests import catalog_write_support as catalog
from yt_playlist.repos import metadata_runtime_files as files
from yt_playlist.repos import metadata_runtime as runtime
from yt_playlist.repos.metadata_observations import MetadataObservation
from yt_playlist.composition.store import Store
from yt_playlist.core.metadata_file_contract import record_path


@pytest.mark.parametrize('kind', ['choices', 'alternatives', 'native', 'conflicts'])
def test_native_file_interruption_preserves_head_and_recovers_after_restart(runtime_store, monkeypatch, kind):
    store = runtime_store
    track, recording = entry(store)
    now = time.time()

    def publish(current, revision):
        if kind == 'choices':
            current.metadata_choices.choose(track, 'bpm', 100 + revision, now=now + revision)
        elif kind == 'alternatives':
            current.enrichment_state.record_enrichment_attempt('song|artist', 'a', {'bpm': 100 + revision},
                now=now + revision, video_id='video', run_id=str(revision))
        elif kind == 'conflicts':
            current.enrichment.upsert_conflict(track, 'genre', [{'provider': 'a', 'value': str(revision)}], now=now + revision)
        else:
            current.enrichment_state.record_metadata_observations(track, 'native', [MetadataObservation(
                'mood_party', revision / 10, 'recording', 'native-id', 'prediction', unit='classifier_probability')],
                run_id=str(revision), now=now + revision)

    publish(store, 1)
    selected_receipts = ("SELECT file_address FROM collection_file_writes "
                         "WHERE kind='runtime-metadata' AND selected=1")
    status_receipts = ("SELECT file_address FROM collection_file_writes "
                       "WHERE kind='runtime-metadata' AND file_status=?")
    selected = tuple(store.conn.execute(selected_receipts).fetchone())
    observed = []

    @contextmanager
    def interrupted(path, *args, **kwargs):
        assert not store.conn.in_transaction
        with closing(sqlite3.connect(store._db_path)) as observer:
            pending = observer.execute(status_receipts + ' ORDER BY file_address DESC', ('pending',)).fetchone()[0]
        assert record_path(files.directory(store.conn), pending) == path
        observed.append(pending)
        raise OSError('file publication interrupted')
        yield

    with monkeypatch.context() as patch:
        patch.setattr(fao, 'prepare', interrupted)
        with pytest.raises(OSError, match='file publication interrupted'):
            publish(store, 2)
    assert tuple(store.conn.execute(selected_receipts).fetchone()) == selected
    assert not record_path(files.directory(store.conn), observed[0]).exists()
    store.conn.execute("CREATE TEMP TRIGGER fail_metadata_completion BEFORE UPDATE OF file_status ON collection_file_writes "
                       "WHEN NEW.kind='runtime-metadata' AND NEW.file_status='ready' "
                       "BEGIN SELECT RAISE(ABORT,'head interrupted'); END")
    with pytest.raises(sqlite3.IntegrityError, match='head interrupted'):
        publish(store, 3)
    store.conn.execute('DROP TRIGGER fail_metadata_completion')
    assert tuple(store.conn.execute(selected_receipts).fetchone()) == selected
    pending = [row[0] for row in store.conn.execute(status_receipts + ' ORDER BY file_address', ('pending',))]
    assert len(pending) == 2
    assert record_path(files.directory(store.conn), pending[-1]).is_file()
    path = store._db_path
    store.conn.close()
    reopened = Store(path)
    try:
        reopened.init_schema()
        assert tuple(reopened.conn.execute(selected_receipts).fetchone()) == selected
        publish(reopened, 4)
        latest = reopened.conn.execute(status_receipts + ' ORDER BY file_address DESC', ('ready',)).fetchone()[0]
        assert latest > max(pending)
        assert record_path(files.directory(reopened.conn), latest).is_file()
        assert not reopened.conn.execute('PRAGMA foreign_key_check').fetchone()
    finally:
        reopened.conn.close()


@pytest.fixture
def runtime_store(file_backed_store):
    return file_backed_store


def entry(store, video='video'):
    identity = store.tracks.upsert_track(video, 'Song', 'Artist', None, 200)
    recording = runtime.subject(store.conn, identity)[0]
    return identity, recording


def test_native_current_file_retains_source_of_each_field_after_partial_updates(runtime_store):
    store = runtime_store
    track, recording = entry(store)

    def record(run, at, bpm, party):
        store.enrichment_state.record_metadata_observations(track, 'native', [
            MetadataObservation('bpm', bpm, 'recording', 'native-id', 'measurement', unit='beats_per_minute'),
            MetadataObservation('mood_party', party, 'recording', 'native-id', 'prediction', unit='classifier_probability'),
        ], run_id=run, now=at)

    record('first', 100, 120, .3)
    record('second', 200, 130, .3)
    record('third', 300, 130, .7)
    from yt_playlist.core.native_metadata_policy import source_key as native_source_key
    provider, scope, entity, revision = store.conn.execute(
        'SELECT provider,scope,entity_id,revision FROM rec_musical_sources'
    ).fetchone()
    document = files.read(store.conn, 'native', (native_source_key(provider, scope, entity),), revision)
    assert document['field_sources'] == {'bpm': ['second', 200], 'mood_party': ['third', 300]}
    assert [item[:9] for item in document['history']] == [
        ['bpm', 120, 'measurement', 'beats_per_minute', 'first', 100, 'first', 100, 1],
        ['mood_party', .3, 'prediction', 'classifier_probability', 'first', 100, 'first', 100, 1],
    ]


def test_native_reader_retains_replaced_values_and_nonmodel_scopes(runtime_store):
    store = runtime_store
    track, _ = entry(store)
    def observation(value, scope='recording'):
        return MetadataObservation('mood_party', value, scope, 'native-id', 'prediction',
                                   unit='classifier_probability')

    store.enrichment_state.record_metadata_observations(track, 'native', [
        observation(.2), observation(.4, 'item')], run_id='first', now=100)
    store.enrichment_state.record_metadata_observations(track, 'native', [
        observation(.8)], run_id='second', now=200)

    pages, cursor = [], 0
    while page := store.enrichment_state.metadata_observations('song|artist', after_id=cursor, limit=1):
        pages.extend(page)
        cursor = page[-1]['id']
    assert [(row['value'], row['provenance']['scope'], row['provenance']['delivery_id'])
            for row in pages] == [(.2, 'recording', 'first'), (.8, 'recording', 'second'),
                                 (.4, 'item', 'first')]
    assert store.conn.execute("SELECT pending_position FROM rec_musical_sources WHERE scope='item'").fetchone()[0] is None


def test_repeated_provider_results_keep_current_facts_without_delivery_history(runtime_store):
    store = runtime_store
    track, recording = entry(store)
    at = time.time()
    for number in range(10):
        fields = {'genre': 'Jazz', 'bpm': 120+number, 'isrc': ['ONE']}
        captured, _ = store.enrichment_state.capture_provider_result(track, 'a', fields, run_id=str(number), now=at+number)
        for field, value in fields.items():
            store.enrichment_state.log_enrichment(track, str(number), 'a', field, value, delivery_id=captured)
        store.enrichment.apply_provider_fields(track, 'a', fields, providers=('a',), delivery_id=captured)
        store.enrichment_state.record_enrichment_attempt('song|artist', 'a', fields, video_id='video',
            run_id=str(number), delivery_id=captured, now=at+number)
    # Scalar provider capture retains its answer; genre selection happens
    # after the available providers have been compared.
    store.enrichment.refresh_genre(recording, {'a': 'Jazz'}, ('a',), source_tag='Jazz')
    assert store.conn.execute('SELECT bpm,genre FROM catalog_tracks WHERE id=?', (track,)).fetchone()[:] == (129, 'Jazz')
    assert store.conn.execute('SELECT count(*) FROM enrichment_provider_state').fetchone()[0] == 1
    assert store.conn.execute('SELECT count(*) FROM recording_field_sources').fetchone()[0] == 2
    assert store.conn.execute('SELECT count(*) FROM recording_identifiers').fetchone()[0] == 1
    for table in ('metadata_deliveries', 'metadata_observations', 'provider_attempts'):
        assert store.conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone() is None
    assert 'field_links' not in {row[1] for row in store.conn.execute('PRAGMA table_info(enrichment_provider_state)')}
    assert store.enrichment_state.enrichment_provider_state(recording)['a']['fields']['bpm'] == 129
    assert store.enrichment_reports.genre_provenance(track)['options'] == [{'value': 'Jazz', 'providers': ['a']}]
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()


def test_manual_null_blank_reset_and_rollback_orphan(runtime_store):
    store = runtime_store
    track, _ = entry(store)
    store.enrichment.apply_provider_fields(track, 'a', {'bpm': 120}, providers=('a',))
    with pytest.raises(RuntimeError):
        with store.conn:
            catalog.choose_field(store.conn, track, 'bpm', 999)
            raise RuntimeError('interrupted')
    with store.conn:
        catalog.choose_field(store.conn, track, 'bpm', None)
    assert store.conn.execute('SELECT bpm FROM catalog_tracks WHERE id=?', (track,)).fetchone()[0] is None
    store.enrichment.apply_provider_fields(track, 'a', {'bpm': 135}, providers=('a',))
    assert store.conn.execute('SELECT bpm FROM catalog_tracks WHERE id=?', (track,)).fetchone()[0] is None
    with store.conn:
        catalog.choose_field(store.conn, track, 'bpm', '')
    assert store.conn.execute('SELECT bpm FROM catalog_tracks WHERE id=?', (track,)).fetchone()[0] == ''
    with store.conn:
        catalog.withdraw_choice(store.conn, track, 'bpm')
    assert store.conn.execute('SELECT bpm FROM catalog_tracks WHERE id=?', (track,)).fetchone()[0] == 135
    decisions = metadata_provenance(store, track)['decisions']
    assert [json.loads(row['value_json']) for row in decisions] == [None, '', None]
    assert decisions[-1]['withdrawn']
    assert [tuple(row) for row in store.conn.execute("SELECT operation,value FROM recording_metadata_history "
        "WHERE entry_id=? AND field='bpm' ORDER BY id", (track,))] == [
        ('edit', None), ('edit', ''), ('reset', 135)]


def test_old_provider_answer_and_model_inputs_survive_collection(runtime_store):
    store = runtime_store
    track, recording = entry(store)
    now = time.time()
    old = now-8*86400
    store.enrichment.apply_provider_fields(track, 'a', {'genre': 'Jazz'}, providers=('a',))
    store.enrichment_state.record_enrichment_attempt('song|artist', 'a', {'genre': 'Jazz'}, now=old, video_id='video')
    store.enrichment.refresh_genre(recording, {'a': 'Jazz'}, ('a',), source_tag='Jazz')
    observation = MetadataObservation('mood_party', .8, 'recording', 'native-id', 'prediction', unit='classifier_probability')
    store.enrichment_state.record_metadata_observations(track, 'native', [observation], run_id='native', now=old)
    key = store.conn.execute('SELECT id FROM rec_musical_sources').fetchone()[0]
    before = metadata_native.source_values(store.conn, key)
    with store.conn:
        assert store.enrichment_state.expire_provider_alternatives(now) == 0
    assert runtime.alternatives(store.conn, recording, 'a', now=now)['fields'] == {'genre': 'Jazz'}
    assert store.enrichment_state.enrichment_provider_state(recording)['a']['status'] == 'found'
    assert store.conn.execute('SELECT genre FROM catalog_tracks WHERE id=?', (track,)).fetchone()[0] == 'Jazz'
    assert metadata_native.source_values(store.conn, key) == before
    dependencies, references = store.musical_profiles.source_dependencies(key)
    assert references[0] == 'runtime'
    assert store.musical_profiles.source_input(key, observation_ids=references)[0]['observations'] == before


def test_provider_rechecks_keep_compact_value_provenance(runtime_store):
    store = runtime_store
    _, recording = entry(store)
    at = time.time()
    for offset, fields in enumerate(({'genre': 'Jazz'}, {'genre': 'Rock'}, {})):
        store.enrichment_state.record_enrichment_attempt('song|artist', 'a', fields,
            now=at+offset, video_id='video')
    answer = runtime.alternatives(store.conn, recording, 'a')
    assert answer['fields'] == {}
    assert answer['history'] == [['genre', 'Jazz', at, at, 1], ['genre', 'Rock', at+1, at+1, 1]]


def test_repeated_same_provider_answer_keeps_replaced_value_provenance(runtime_store):
    store = runtime_store
    _, recording = entry(store)
    at = time.time()
    store.enrichment_state.record_enrichment_attempt('song|artist', 'a', {'genre': 'Jazz'},
        now=at, video_id='video')
    store.enrichment_state.record_enrichment_attempt('song|artist', 'a', {'genre': 'Jazz'},
        now=at + 1, video_id='video')
    # Unchanged re-checks keep current fields without duplicating them into history.
    assert runtime.alternatives(store.conn, recording, 'a').get('history', []) == []
    store.enrichment_state.record_enrichment_attempt('song|artist', 'a', {},
        now=at + 2, video_id='video')
    answer = runtime.alternatives(store.conn, recording, 'a')
    assert answer['fields'] == {}
    assert answer['history'] == [['genre', 'Jazz', at + 1, at + 1, 1]]


def test_missing_provider_value_does_not_erase_unresolved_conflict(runtime_store):
    store = runtime_store
    track, _ = entry(store)
    store.enrichment.upsert_conflict(track, 'genre', [
        {'provider': 'a', 'value': 'Jazz'}, {'provider': 'b', 'value': 'Rock'}])
    store.enrichment.upsert_conflict(track, 'genre', [
        {'provider': 'a', 'value': 'Blues'}, {'provider': 'b', 'value': 'Rock'}],
        refreshed_providers={'a'})
    store.enrichment.upsert_conflict(track, 'genre', [], refreshed_providers={'a'})
    row = runtime.conflict(store.conn, track, 'genre')
    document = runtime.conflict_details(store.conn, row)
    assert row['status'] == 0
    assert [(c['provider'], c['value']) for c in document['candidates']] == [
        ('a', 'Blues'), ('b', 'Rock')]
    assert {(item[0], item[1]) for item in document['history']} == {('a', 'Jazz')}


def test_conflict_candidates_are_read_from_files_and_chosen_resolution_stays_settled(runtime_store):
    store = runtime_store
    track, _ = entry(store)
    store.enrichment.apply_provider_fields(track, 'a', {'genre': 'Jazz'}, providers=('a','b'))
    candidates = [{'provider':'a','value':'Jazz'},{'provider':'b','value':'Rock'}]
    store.enrichment.upsert_conflict(track, 'genre', candidates)
    columns = [row['name'] for row in store.conn.execute('PRAGMA table_info(enrichment_conflict)').fetchall()]
    assert 'candidates' not in columns
    detail = store.enrichment_reports.enrichment_conflict_detail(track, 'genre')
    assert {option['value'] for option in detail['options']} == {'', 'Jazz', 'Rock'}
    assert store.enrichment.resolve_enrichment_candidate(track, 'genre', 'Rock')
    assert store.conn.execute('SELECT resolved FROM enrichment_conflict').fetchone()[0] == 1
    chosen = runtime.conflict_details(store.conn, runtime.conflict(store.conn, track, 'genre'))
    assert chosen['resolution'][:2] == ['conflict_resolution', 'Rock']
    store.enrichment.upsert_conflict(track, 'genre', [{'provider':'a','value':'Blues'},{'provider':'b','value':'Rock'}])
    assert store.conn.execute('SELECT resolved FROM enrichment_conflict').fetchone()[0] == 1
    refreshed = runtime.conflict_details(store.conn, runtime.conflict(store.conn, track, 'genre'))
    assert refreshed['resolution'] == chosen['resolution']
    store.enrichment.retire_agreed_conflicts(track, {'genre': {'a':'Rock','b':'Rock'}})
    assert store.conn.execute('SELECT resolved FROM enrichment_conflict').fetchone()[0] == 1


def test_reopen_uses_derived_paths(runtime_store):
    store = runtime_store
    track, _ = entry(store)
    with store.conn:
        catalog.choose_field(store.conn, track, 'genre', 'Jazz')
    target = Store(store._db_path)
    try:
        target.init_schema()
        assert target.conn.execute('SELECT genre FROM catalog_tracks WHERE id=?', (track,)).fetchone()[0] == 'Jazz'
        assert metadata_provenance(target, track)['decisions'][0]['source'] == 'user'
        for table in ('current_metadata_selections', 'metadata_conflicts'):
            columns = [row[1] for row in target.conn.execute(f'PRAGMA table_info({table})')]
            assert columns
            assert not any('filename' in name or 'digest' in name for name in columns)
    finally:
        target.conn.close()


def test_waterfall_keeps_pre_rank_genre_answers_without_age_expiry(runtime_store, monkeypatch):
    from tests.test_waterfall import FakeProv, _cfg
    from yt_playlist.providers.waterfall import run_waterfall
    store = runtime_store
    track, recording = entry(store)
    now = [time.time()]
    monkeypatch.setattr(runtime.time, 'time', lambda: now[0])
    a = FakeProv('a', {'Song': {'genre':'Jazz'}})
    b = FakeProv('b', {'Song': {'genre':'Rock'}})
    configuration = _cfg(('a', True), ('b', True))
    registry = {'a': a, 'b': b}
    def run():
        current = dict(store.tracks.track_for_waterfall(track))
        return run_waterfall(store, [current], configuration, lambda event: None, registry=registry,
                             run_id=str(now[0]), now_fn=lambda: now[0], reuse_completed=True)
    run()
    assert a.calls == b.calls == ['Song']
    before = store.enrichment_state.enrichment_provider_state(recording)['a']['fields']
    now[0] += 8*86400
    store.enrichment_state.expire_provider_alternatives(now[0])
    run()
    assert a.calls == b.calls == ['Song']
    assert store.enrichment_state.enrichment_provider_state(recording)['a']['fields'] == {'genre': 'Jazz'}
    assert store.tracks.get_track_enrichment(track)[0] == 'Jazz'
    assert store.enrichment_state.enrichment_provider_state(recording)['a']['fields'] == before


def test_file_integrity_failure_and_reader_fence(runtime_store):
    from yt_playlist.core.file_collection import retained_reader
    store = runtime_store
    track, recording = entry(store)
    at = time.time()
    store.enrichment_state.record_enrichment_attempt('song|artist','a',{'genre':'Jazz'}, now=at, video_id='video')
    with retained_reader(files.directory(store.conn)):
        assert store.enrichment_state.expire_provider_alternatives(at+8*86400) == 0
        assert runtime.alternatives(store.conn, recording, 'a', now=at)['fields']['genre'] == 'Jazz'
    with store.conn:
        catalog.choose_field(store.conn, track, 'genre', 'Jazz')
    head = store.conn.execute('SELECT id,revision FROM current_runtime_choices').fetchone()
    path = files.reference_path(store.conn, 'choices', (head['id'],), head['revision'])
    fao.write(path, b'{}')
    with pytest.raises(ValueError, match='SQL receipt'):
        metadata_provenance(store, track)


def test_partial_retry_cannot_reassign_another_items_fields(runtime_store):
    store = runtime_store
    first, recording = entry(store, 'first')
    second, _ = entry(store, 'second')
    store.tracks.associate_youtube_item('second', recording, source='verified',
        evidence={'same_recording':True}, same_recording=True, now=time.time())
    now = time.time()
    store.enrichment_state.record_enrichment_attempt('song|artist', 'a',
        {'genre':'Jazz', 'year':'1995'}, video_id='first', now=now, retry=True)
    assert store.enrichment_state.enrichment_provider_state(recording, entry_id=first)['a']['fields']['year'] == '1995'
    assert 'year' not in store.enrichment_state.enrichment_provider_state(recording, entry_id=second)['a']['fields']
    store.enrichment_state.record_enrichment_attempt('song|artist', 'a',
        {'bpm':120}, video_id='second', now=now+1, retry=True)
    current = store.enrichment_state.enrichment_provider_state(recording, entry_id=second)['a']
    assert current['fields'] == {'genre':'Jazz', 'bpm':120}
    assert current['failures'] == 2


@pytest.mark.parametrize('fields', [{'bpm':'120'}, {'bpm':True}, {'energy':2}, {'year':'1995','mb_year':'2000'}])
def test_invalid_provider_capture_does_not_mark_work_complete(runtime_store, fields):
    store = runtime_store
    entry(store)
    with pytest.raises(ValueError):
        store.enrichment_state.record_enrichment_attempt('song|artist', 'a', fields, video_id='video')
    assert store.conn.execute('SELECT count(*) FROM enrichment_provider_state').fetchone()[0] == 0
    assert not list(files.directory(store.conn).rglob('*.json'))


def test_expiry_collects_deleted_subjects_and_is_bounded(runtime_store, monkeypatch):
    from types import SimpleNamespace
    from yt_playlist.controllers import enrichment_state

    store = runtime_store
    track, recording = entry(store)
    now = time.time()
    with store.conn:
        store.conn.execute('BEGIN IMMEDIATE')
        for revision in range(257):
            files.publish(store.conn, 'alternatives', (recording, 999), float(now+revision), {'fields':{}})
        store.conn.execute("UPDATE collection_file_writes SET selected=0 WHERE kind='runtime-metadata'")
    root = files.directory(store.conn)
    before = len(list(root.rglob('*.json')))
    assert before == 257
    # No SQL provider owns these files: failed publications/configuration changes
    # and deleted inputs must not leave expired alternatives indefinitely.
    with store.conn, monkeypatch.context() as patch:
        # Exhaust the time slice after the first page of expired receipts.
        patch.setattr(enrichment_state, 'time', SimpleNamespace(monotonic=iter((0, 1)).__next__))
        removed = store.enrichment_state.expire_provider_alternatives(now+9*86400)
    assert removed == 256 and store.enrichment_state.pending_expiry
    for _ in range(4):
        with store.conn:
            store.enrichment_state.expire_provider_alternatives(now+9*86400)
    assert not list(root.rglob('*.json'))
    assert len(store.conn._close_callbacks) <= 1


def test_reopen_reads_current_native_inputs_alternatives_and_conflicts(runtime_store):
    store = runtime_store
    track, recording = entry(store)
    now = time.time()
    store.enrichment_state.record_enrichment_attempt('song|artist','a',{'genre':'Jazz'}, now=now, video_id='video')
    store.enrichment.upsert_conflict(track,'genre',[{'provider':'a','value':'Jazz'},{'provider':'b','value':'Rock'}])
    store.enrichment_state.record_metadata_observations(track, 'native', [MetadataObservation('mood_party', .8,
        'recording', 'native-id', 'prediction', unit='classifier_probability')], run_id='native', now=now)
    from yt_playlist.core.native_metadata_policy import source_key as native_source_key
    source, provider, scope, entity = store.conn.execute(
        'SELECT id,provider,scope,entity_id FROM rec_musical_sources'
    ).fetchone()
    file_key = native_source_key(provider, scope, entity)
    native = metadata_native.source_values(store.conn, source)
    with store.conn:
        catalog.choose_field(store.conn, track, 'bpm', None)
        catalog.choose_field(store.conn, track, 'bpm', '')
    decisions = metadata_provenance(store, track)['decisions']
    store.enrichment_state.record_enrichment_attempt('song|artist', 'b', {'genre': 'Rock'},
        now=now-8*86400, video_id='video')
    moved = Store(store._db_path)
    try:
        moved.init_schema()
        assert metadata_native.source_values(moved.conn, source) == native
        assert moved.enrichment_state.enrichment_provider_state(recording)['a']['fields'] == {'genre':'Jazz'}
        assert moved.enrichment_state.enrichment_provider_state(recording)['b']['fields'] == {'genre': 'Rock'}
        assert metadata_provenance(moved, track)['decisions'] == decisions
        assert moved.enrichment.resolve_enrichment_candidate(track,'genre','Rock')
        assert moved.tracks.get_track_enrichment(track)[0] == 'Rock'
        row = moved.conn.execute('SELECT revision FROM rec_musical_sources WHERE id=?',(source,)).fetchone()
        path = files.reference_path(moved.conn, 'native', (file_key,), row[0])
        path.unlink()
        with pytest.raises(ValueError, match='Missing runtime metadata document'):
            metadata_native.source_values(moved.conn, source)
    finally:
        moved.conn.close()


def test_worker_retry_reopens_without_repeating_successful_providers(runtime_store, monkeypatch):
    from tests.test_enrichment_retries import Provider, worker, tracks
    store = runtime_store
    clock = [time.time()]
    monkeypatch.setattr(runtime.time, 'time', lambda: clock[0])
    tracks(store, 3)
    def fail(track):
        if track['title'] == 'Song 0':
            raise ValueError('malformed response')
    broken, healthy = Provider('musicbrainz', fail), Provider('deezer')
    current = worker(store, clock, [broken, healthy])
    current.drain_once(limit=3)
    assert len(healthy.calls) == 3
    path = store._db_path
    store.conn.close()
    reopened = Store(path)
    try:
        reopened.init_schema()
        broken.fail = None
        clock[0] += 3600
        worker(reopened, clock, [broken, healthy]).drain_once(limit=3)
        assert len(healthy.calls) == 3
        assert reopened.enrichment_reports.queue_remaining() == 0
        assert reopened.conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='provider_attempts'").fetchone() is None
    finally:
        reopened.conn.close()




def test_model_input_guards_ignore_collection_progress_but_keep_manual_choices(runtime_store):
    store = runtime_store
    track, recording = entry(store)
    with store.conn:
        catalog.choose_field(store.conn, track, 'bpm', 130)
        catalog.choose_field(store.conn, track, 'genre', 'Jazz')
    _, choices, _ = store.musical_profiles.recording_inputs(['song|artist'])['song|artist']
    assert choices == {'bpm': 130, 'genre': 'Jazz'}
    with store.read_snapshot() as snapshot:
        assert snapshot.store.conn.execute("SELECT 1 FROM sqlite_schema WHERE name='metadata_deliveries'").fetchone() is None
        store.enrichment_state.repository.store_expiry_cursor(1, 10)
        assert snapshot.publish(lambda: None, validate_inputs=True)
    with store.read_snapshot() as snapshot:
        pending = snapshot.store.prepared_content.pending()
        assert snapshot.store.prepared_content.capture(pending)
        dependencies = snapshot.store._snapshot_reads.dependencies
        assert ('track_sources', f'key:{recording}') in dependencies
        assert ('recordings', 'key:song|artist') in dependencies
        with store.conn:
            catalog.choose_field(store.conn, track, 'bpm', 140)
        assert not snapshot.publish(lambda: pytest.fail('Published stale manual input'), validate_inputs=True)


def test_c385_upgrade_retires_enrichment_conflict_candidates_placeholder(tmp_path, monkeypatch):
    from yt_playlist.core.migrations import (
        regular,
        retire_enrichment_conflict_candidates_placeholder as c385,
        schema_bootstrap,
        schema_definition,
    )

    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path / 'home'))
    path = tmp_path / 'pre-c385.db'
    store = Store(path)
    try:
        with store.conn.atomic():
            schema_bootstrap.install_release(store.conn, 1.)
        idx = next(i for i, change in enumerate(regular.CHANGES) if change.name == c385.NAME)
        with monkeypatch.context() as previous:
            previous.setattr(regular, 'CHANGES', regular.CHANGES[:idx])
            store.init_schema()
        assert 'candidates' in [row[1] for row in store.conn.execute('PRAGMA table_info(enrichment_conflict)')]
        schema_definition.validate(store.conn)
        regular.migrate(store.conn, clock=lambda: 2.0)
        regular.validate(store.conn)
        schema_definition.validate(store.conn)
        assert 'candidates' not in [row[1] for row in store.conn.execute('PRAGMA table_info(enrichment_conflict)')]
    finally:
        store.conn.close()
