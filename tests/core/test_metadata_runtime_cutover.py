"""Installed evidence survives conversion to the compact runtime owners."""
import json
from yt_playlist.core import sqlite as sqlite3
import runpy
from pathlib import Path
import re
import pytest

from yt_playlist.core.migrations import metadata_file_layout, metadata_runtime_cutover, retire_metadata_evidence
from yt_playlist.core.migrations import migrate
from yt_playlist.core.migrations import regular, schema_bootstrap
from yt_playlist.core.migrations.runner import Context
from yt_playlist.composition.store import Store
from yt_playlist.core import destination_schema
from yt_playlist.repos import metadata_runtime_files
from yt_playlist.core.migrations.metadata_runtime_cutover import NATIVE_FORMAT
from yt_playlist.repos import metadata_runtime, metadata_native, track_sources
from yt_playlist.core.migrations import (
    legacy_metadata_attempts as metadata_attempts,
    legacy_metadata_evidence as metadata_evidence,
    legacy_metadata_conflicts as metadata_conflicts,
    legacy_metadata_delivery_storage as metadata_delivery_storage,
)
from yt_playlist.repos.metadata_observations import MetadataObservation
from tests.core.predecessor_catalog import seed_entry
from tests.core.test_metadata_runtime import entry as current_entry


def installed_metadata_entry(store, video='video'):
    identity = seed_entry(store.conn, video, 'Song', 'Artist', duration_s=200)
    return identity, store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?',
                                         (identity,)).fetchone()[0]


@pytest.fixture
def predecessor_store(tmp_path):
    store = Store(tmp_path / 'predecessor.db')
    try:
        with store.conn:
            store.conn.execute('BEGIN IMMEDIATE')
            schema_bootstrap.install_release(store.conn, 0.)
            for change in regular.CHANGES[destination_schema.RELEASE_CHANGE:275]:
                change.apply(store.conn, Context(0.))
                store.conn.execute('INSERT INTO schema_changes VALUES (?,?,?)',
                                   (change.version, change.name, 0.))
        store._bind_repositories()
        yield store
    finally:
        store.conn.close()


def predecessor(store):
    previous = destination_schema.release_definition()['statements']
    with store.conn:
        store.conn.execute('BEGIN IMMEDIATE')
        for name in ('enrichment_conflict', 'item_field_sources', 'recording_field_sources'):
            store.conn.execute('DROP VIEW ' + name)
            store.conn.execute(next(sql for sql in previous if sql.startswith('CREATE VIEW ' + name + ' ')))
        store.conn.execute("UPDATE settings SET value='0' WHERE key='metadata_runtime_active'")


def old_write(store, operation, *args, **kwargs):
    with store.conn:
        store.conn.execute('BEGIN IMMEDIATE')
        return operation(store.conn, *args, **kwargs)


def old_native(store, track, recording, *, run, at, value):
    payload = MetadataObservation('mood_party', value, 'recording', 'native-id', 'prediction',
                                  unit='classifier_probability').payload()
    delivery = metadata_delivery_storage.Delivery('native', run, 'recording', 'native-id', at,
        track, recording, 'video', response={'format': NATIVE_FORMAT, 'observations': [payload]})
    with store.conn:
        store.conn.execute('BEGIN IMMEDIATE')
        identity, = metadata_delivery_storage.record_many(store.conn, [delivery])
        observation = store.conn.execute('INSERT INTO native_metadata_observations('
            'delivery_id,position,field,kind,unit) VALUES (?,?,?,?,?)',
            (identity, 0, 'mood_party', 'prediction', 'classifier_probability')).lastrowid
        key = json.dumps(['native', 'recording', 'native-id'], separators=(',', ':'))
        store.conn.execute('INSERT INTO rec_musical_sources(source_key,provider,scope,entity_id,revision,selected_observations) '
            "VALUES (?,?,?,?,1,json_object('mood_party',?)) ON CONFLICT(source_key) DO UPDATE SET "
            'revision=revision+1,selected_observations=excluded.selected_observations',
            (key, 'native', 'recording', 'native-id', observation))
        store.conn.execute('INSERT INTO rec_musical_links(source_key,recording_id,delivery_id) VALUES (?,?,?) '
            'ON CONFLICT(source_key,recording_id) DO UPDATE SET delivery_id=excluded.delivery_id',
            (key, recording, run))


def _read_predecessor_file(conn, kind, owner, revision):
    reference = metadata_file_layout._legacy_reference(conn, kind, owner, revision)
    return metadata_runtime_files.RuntimeMetadataFiles(metadata_runtime_files.directory(conn)).read(
        kind, owner, revision, reference=reference)


def test_cutover_retains_provider_conflict_choice_and_native_provenance(predecessor_store):
    store = predecessor_store
    predecessor(store)
    track, recording = installed_metadata_entry(store)
    assert not metadata_runtime_cutover.runtime_active(store.conn)
    old_write(store, metadata_attempts.record, track, 'provider-a', {'genre': 'Rock'},
        cycle=0, now=100, run_id='first')
    old_write(store, metadata_attempts.record, track, 'provider-b', {'genre': 'Pop'},
        cycle=0, now=101, run_id='second')
    selected = store.conn.execute("SELECT id FROM metadata_observations WHERE entry_id=? AND field='genre' "
                                  "AND delivery_id IN (SELECT id FROM metadata_deliveries WHERE provider='provider-a')",
                                  (track,)).fetchone()[0]
    old_write(store, metadata_evidence.select, track, 'genre', selected, now=101)
    old_write(store, metadata_conflicts.upsert, track, 'genre', [
        {'provider': 'provider-a', 'value': 'Rock'},
        {'provider': 'provider-b', 'value': 'Pop'},
    ], now=102)
    old_write(store, metadata_evidence.choose, track, 'title', 'Chosen title', now=103)
    old_native(store, track, recording, run='native-earlier', at=103.5, value=.2)
    old_native(store, track, recording, run='native-first', at=104, value=.4)

    with store.conn:
        store.conn.execute('BEGIN IMMEDIATE')
        metadata_runtime_cutover.convert(store.conn)
    assert metadata_runtime_cutover.runtime_active(store.conn)
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
    conflicts = store.conn.execute('SELECT runtime_id,runtime_revision,status FROM metadata_conflicts').fetchall()
    assert len(conflicts) == 1 and conflicts[0]['status'] == 'unresolved'
    document = _read_predecessor_file(store.conn, 'conflicts', (conflicts[0]['runtime_id'],),
                                      conflicts[0]['runtime_revision'])
    assert {(item['provider'], item['value']) for item in document['candidates']} == {
        ('provider-a', 'Rock'), ('provider-b', 'Pop')}
    assert store.conn.execute('SELECT source FROM recording_field_sources WHERE recording_id=? AND field=?',
                              (recording, 'genre')).fetchone()[0] == 'provider-a'
    provider_id = metadata_runtime.provider_id(store.conn, 'provider-a', create=False)
    answer = _read_predecessor_file(store.conn, 'alternatives', (recording, provider_id), 100.0)
    assert answer['fields']['genre'] == 'Rock'
    choice = store.conn.execute('SELECT id,revision FROM current_runtime_choices WHERE entry_id=? AND field=?',
                                (track, metadata_runtime.code('title'))).fetchone()
    decision = _read_predecessor_file(store.conn, 'choices', (choice['id'],), choice['revision'])
    assert decision['value'] == 'Chosen title' and decision['source'] == 'user'
    source, revision = store.conn.execute('SELECT source_key,revision FROM rec_musical_sources').fetchone()
    native = _read_predecessor_file(store.conn, 'native', (source,), revision)
    assert native['observations']['mood_party']['value'] == .4
    assert native['history'] == [
        ['mood_party', .2, 'prediction', 'classifier_probability', 'native-earlier', 103.5,
         'native-earlier', 103.5, 1],
    ]


def test_cutover_keeps_item_answer_on_its_original_source(predecessor_store):
    store = predecessor_store
    predecessor(store)
    first, recording = installed_metadata_entry(store, 'first-video')
    second, _ = installed_metadata_entry(store, 'second-video')
    with store.conn:
        store.conn.execute('UPDATE track_sources SET recording_id=? WHERE id=?', (recording, second))
    old_write(store, metadata_attempts.record, second, 'provider-a', {'mb_year': '2001'},
        cycle=0, now=100, run_id='second-source')

    with store.conn:
        store.conn.execute('BEGIN IMMEDIATE')
        metadata_runtime_cutover.convert(store.conn)

    provider_id = metadata_runtime.provider_id(store.conn, 'provider-a', create=False)
    answer = _read_predecessor_file(store.conn, 'alternatives', (recording, provider_id), 100.0)
    assert answer['entry_id'] == second
    assert answer['input_video_id'] == 'second-video'
    store.init_schema()
    assert store.enrichment_state.enrichment_provider_state(
        recording, include_previous=True, entry_id=second)['provider-a']['fields'] == {'mb_year': '2001'}
    assert store.enrichment_state.enrichment_provider_state(
        recording, include_previous=True, entry_id=first)['provider-a']['fields'] == {}
    store.enrichment.reuse_provider_fields(first, 'provider-a', {'mb_year': '2001'}, now=101)
    store.enrichment.reuse_provider_fields(second, 'provider-a', {'mb_year': '2001'}, now=101)
    assert store.tracks.get_track_enrichment(first)[1] == ''
    assert store.tracks.get_track_enrichment(second)[1] == '2001'


def test_cutover_retains_each_fields_input_across_partial_source_updates(predecessor_store):
    store = predecessor_store
    predecessor(store)
    first, recording = installed_metadata_entry(store, 'first-video')
    second, _ = installed_metadata_entry(store, 'second-video')
    with store.conn:
        store.conn.execute('UPDATE track_sources SET recording_id=? WHERE id=?', (recording, second))
    old_write(store, metadata_attempts.record, first, 'provider-a', {'bpm': 120, 'mb_year': '1990'},
        cycle=0, now=100, run_id='first-source')
    old_write(store, metadata_attempts.record, second, 'provider-a', {'album': 'Second release'},
        cycle=0, now=200, run_id='second-source')

    with store.conn:
        store.conn.execute('BEGIN IMMEDIATE')
        metadata_runtime_cutover.convert(store.conn)

    provider_id = metadata_runtime.provider_id(store.conn, 'provider-a', create=False)
    answer = _read_predecessor_file(store.conn, 'alternatives', (recording, provider_id), 200.0)
    assert answer['entry_id'] == second
    assert answer['inputs']['mb_year'] == [first, 'first-video']
    assert answer['inputs']['album'] == [second, 'second-video']
    store.init_schema()
    assert store.enrichment_state.enrichment_provider_state(
        recording, include_previous=True, entry_id=first)['provider-a']['fields'] == {'bpm': 120, 'mb_year': '1990'}
    assert store.enrichment_state.enrichment_provider_state(
        recording, include_previous=True, entry_id=second)['provider-a']['fields'] == {
            'bpm': 120, 'album': 'Second release'}


@pytest.mark.parametrize('retry', [False, True])
def test_cutover_empty_check_does_not_move_retained_year_to_another_source(predecessor_store, retry):
    store = predecessor_store
    predecessor(store)
    first, recording = installed_metadata_entry(store, 'first-video')
    second, _ = installed_metadata_entry(store, 'second-video')
    with store.conn:
        store.conn.execute('UPDATE track_sources SET recording_id=? WHERE id=?', (recording, second))
    old_write(store, metadata_attempts.record, first, 'provider-a', {'mb_year': '1990'},
        cycle=0, now=100, run_id='first-source')
    old_write(store, metadata_attempts.record, second, 'provider-a', {},
        cycle=0, now=200, run_id='second-source', retry=retry)

    with store.conn:
        store.conn.execute('BEGIN IMMEDIATE')
        metadata_runtime_cutover.convert(store.conn)

    store.init_schema()
    assert store.enrichment_state.enrichment_provider_state(
        recording, include_previous=True, entry_id=first)['provider-a']['fields'] == {'mb_year': '1990'}
    assert store.enrichment_state.enrichment_provider_state(
        recording, include_previous=True, entry_id=second)['provider-a']['fields'] == {}


def test_cutover_keeps_a_chosen_conflict_resolved(predecessor_store):
    store = predecessor_store
    predecessor(store)
    track, recording = installed_metadata_entry(store)
    old_write(store, metadata_conflicts.upsert, track, 'genre', [
        {'provider': 'provider-a', 'value': 'Rock'},
        {'provider': 'provider-b', 'value': 'Pop'},
    ], now=100)
    chosen = store.conn.execute("SELECT CAST(key AS INTEGER) FROM metadata_conflicts,json_each(candidate_positions) "
        "WHERE value=0").fetchone()[0]
    old_write(store, metadata_conflicts.resolve, track, 'genre', chosen, now=101)
    old_write(store, metadata_evidence.choose, track, 'genre', 'Rock', source='conflict_resolution', now=101)

    with store.conn:
        store.conn.execute('BEGIN IMMEDIATE')
        metadata_runtime_cutover.convert(store.conn)

    assert store.conn.execute('SELECT status FROM metadata_conflicts').fetchone()[0] == 'user_resolved'
    assert store.conn.execute("SELECT count(*) FROM enrichment_conflict WHERE resolved=0").fetchone()[0] == 0
    conflict = store.conn.execute('SELECT runtime_id,runtime_revision FROM metadata_conflicts').fetchone()
    retained = _read_predecessor_file(store.conn, 'conflicts', (conflict['runtime_id'],),
                                      conflict['runtime_revision'])
    assert retained['resolution'] == ['provider-a', 'Rock', 101]
    choice = store.conn.execute('SELECT id,revision FROM current_runtime_choices WHERE entry_id=? AND field=?',
                                (track, metadata_runtime.code('genre'))).fetchone()
    decision = _read_predecessor_file(store.conn, 'choices', (choice['id'],), choice['revision'])
    assert decision['source'] == 'conflict_resolution' and decision['value'] == 'Rock'


def test_cutover_keeps_open_offer_after_provider_returns_no_metadata(predecessor_store):
    store = predecessor_store
    predecessor(store)
    track, recording = installed_metadata_entry(store)
    old_write(store, metadata_attempts.record, track, 'provider-a', {'genre': 'Rock'},
        cycle=0, now=100, run_id='first')
    old_write(store, metadata_conflicts.upsert, track, 'genre', [
        {'provider': 'provider-a', 'value': 'Rock'},
        {'provider': 'provider-b', 'value': 'Pop'},
    ], now=101)
    old_write(store, metadata_attempts.record, track, 'provider-a', {},
        cycle=0, now=200, run_id='empty')

    with store.conn:
        store.conn.execute('BEGIN IMMEDIATE')
        metadata_runtime_cutover.convert(store.conn)

    conflict = store.conn.execute('SELECT runtime_id,runtime_revision,status FROM metadata_conflicts').fetchone()
    assert conflict['status'] == 'unresolved'
    document = _read_predecessor_file(store.conn, 'conflicts', (conflict['runtime_id'],),
                                      conflict['runtime_revision'])
    assert {(item['provider'], item['value']) for item in document['candidates']} == {
        ('provider-a', 'Rock'), ('provider-b', 'Pop')}
    provider_id = metadata_runtime.provider_id(store.conn, 'provider-a', create=False)
    answer = _read_predecessor_file(store.conn, 'alternatives', (recording, provider_id), 200.0)
    assert answer['history'] == [['genre', 'Rock', 100, 100, 1]]


def test_retirement_removes_old_evidence_and_keeps_runtime_answers(predecessor_store):
    store = predecessor_store
    predecessor(store)
    track, recording = installed_metadata_entry(store)
    old_write(store, metadata_attempts.record, track, 'provider-a', {'genre': 'Rock'},
        cycle=0, now=100, run_id='first')
    old_write(store, metadata_conflicts.upsert, track, 'genre', [
        {'provider': 'provider-a', 'value': 'Rock'},
        {'provider': 'provider-b', 'value': 'Pop'},
    ], now=101)
    old_write(store, metadata_evidence.choose, track, 'title', 'Chosen title', now=102)
    old_native(store, track, recording, run='native-first', at=103, value=.4)
    with store.conn:
        store.conn.execute('INSERT INTO metadata_observations '
            '(entry_id,recording_id,input_video_id,field_scope,field,value_kind,text_value,origin,legacy_source) '
            "VALUES (?,?,?,'item','album','value','Historical album','selection_snapshot','import')",
            (track, recording, 'video'))
    old_count = store.conn.execute('SELECT count(*) FROM metadata_observations').fetchone()[0]
    with store.conn:
        store.conn.execute('BEGIN IMMEDIATE')
        metadata_runtime_cutover.convert(store.conn)
    store.conn.execute('PRAGMA foreign_keys=OFF')
    try:
        with store.conn:
            store.conn.execute('BEGIN IMMEDIATE')
            retire_metadata_evidence.install(store.conn, None)
    finally:
        store.conn.execute('PRAGMA foreign_keys=ON')
    retire_metadata_evidence.validate(store.conn)
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
    assert not store.conn.execute("SELECT 1 FROM sqlite_schema WHERE name IN "
        "('metadata_observations','native_metadata_observations','provider_attempts','metadata_deliveries')").fetchone()
    history = _read_predecessor_file(store.conn, 'history', (1,), 1)['rows']
    assert len(history) == old_count
    assert any(row[1] == 'selection_snapshot' and row[8] == 'Historical album' and row[15] == 'import'
               for row in history)
    assert store.conn.execute('SELECT status FROM metadata_conflicts').fetchone()[0] == 'unresolved'
    assert store.conn.execute('SELECT effective_title FROM recordings WHERE id=?', (recording,)).fetchone()[0] == 'Chosen title'
    source, revision = store.conn.execute('SELECT source_key,revision FROM rec_musical_sources').fetchone()
    assert _read_predecessor_file(store.conn, 'native', (source,), revision)['observations']['mood_party']['value'] == .4


def test_fresh_database_has_only_runtime_metadata_storage():
    with sqlite3.connect(':memory:') as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        migrate(conn, clock=lambda: 0.)
        retire_metadata_evidence.validate(conn)


def test_installed_predecessor_upgrades_through_regular_runner(predecessor_store):
    store = predecessor_store
    previous = [tuple(row) for row in store.conn.execute('SELECT * FROM schema_changes ORDER BY version')]
    assert previous[-1][0] == 275
    migrate(store.conn, clock=lambda: 1.)
    retire_metadata_evidence.validate(store.conn)
    applied = [tuple(row) for row in store.conn.execute('SELECT * FROM schema_changes ORDER BY version')]
    assert [row[:2] for row in applied] == [(change.version, change.name) for change in regular.CHANGES]
    assert applied[:len(previous)] == previous
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()


@pytest.mark.parametrize('installation', ['fresh', 'upgrade'])
def test_catalog_metadata_writes_after_install_or_upgrade(installation, request, tmp_path):
    store = request.getfixturevalue('predecessor_store') if installation == 'upgrade' else Store(tmp_path / 'fresh.db')
    try:
        store.init_schema()
        track, recording = current_entry(store)
        store.metadata_choices.choose(track, 'title', 'Listener title', now=10)
        store.metadata_choices.choose(track, 'album', 'Listener album', now=11)
        store.tracks.upsert_track('video', 'Provider title', 'Artist', 'Provider album', 210)
        assert tuple(store.conn.execute('SELECT title,album,duration_s '
            'FROM catalog_tracks WHERE id=?', (track,)).fetchone()) == ('Listener title', 'Listener album', 210)

        # Exercise recording refresh, source reassignment and source deletion
        # through the owning repository operations.
        with store.conn:
            metadata_runtime.select(store.conn, track, 'bpm', 120, 'provider-a', now=12)
        assert store.conn.execute('SELECT effective_bpm FROM recordings WHERE id=?', (recording,)).fetchone()[0] == 120
        _, other_recording = current_entry(store, 'other')
        with store.conn:
            other = track_sources.create(
                store.conn, other_recording, 'other-video', None, 'Other', 'Artist'
            )
            track_sources.reassign(store.conn, 'other-video', recording)
            track_sources.delete(store.conn, other)
        assert store.conn.execute('SELECT effective_title FROM recordings WHERE id=?', (recording,)).fetchone()[0] == 'Listener title'
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
    finally:
        if installation == 'fresh':
            store.conn.close()


def test_compiled_current_schema_matches_shipped_definition():
    compiler = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'scripts/export-current-schema.py'))
    expected = compiler['compile_definition']()
    old = destination_schema.definition()
    if expected != old:
        def names(statements):
            return {re.match(r'CREATE (?:UNIQUE )?(?:TABLE|VIEW|INDEX|TRIGGER)\s+"?([^\s"(]+)', sql)[1]: sql
                    for sql in statements}
        before, after = names(old['destination_statements']), names(expected['destination_statements'])
        print('SCHEMA_DELTA_SUMMARY', {
            'removed': sorted(before.keys() - after.keys()),
            'changed': sorted(name for name in before.keys() & after.keys() if before[name] != after[name]),
            'added': sorted(after.keys() - before.keys()),
            'seed_changes': [(index, old['destination_seeds'][index], sql)
                for index, sql in enumerate(expected['destination_seeds'])
                if index < len(old['destination_seeds']) and old['destination_seeds'][index] != sql][:3],
        })
        print('SCHEMA_DELTA_JSON', json.dumps({
            'removed': sorted(before.keys() - after.keys()),
            'changed': {name: after[name] for name in before.keys() & after.keys() if before[name] != after[name]},
            'seed': expected['destination_seeds'][0],
        }, separators=(',', ':')))
    assert expected == destination_schema.definition()
