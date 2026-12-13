"""Musical-profile SQL detaches file heads and owns only its own writes."""
import hashlib

import pytest

from yt_playlist.core import fao
from yt_playlist.repos.metadata_observations import MetadataObservation
from yt_playlist.rec import musical_preparation
from yt_playlist.repos import catalog_writes, metadata_runtime, prepared_inputs
from yt_playlist.repos.track_sources import save_to_library


def seed_source(store):
    entry = store.tracks.upsert_track('video', 'Song', 'Artist', None, 200)
    observation = MetadataObservation('mood_party', .7, 'recording', 'recording', 'prediction',
                                      unit='classifier_probability')
    store.enrichment_state.record_metadata_observations(entry, 'native', [observation], run_id='one', now=20)
    return store.musical_profiles.pending()


def test_profile_repository_reads_detach_references_without_files_or_begin(store, monkeypatch):
    source = seed_source(store)
    assert musical_preparation.source_step(store, 30)
    body = '{"version":"v","dimensions":{}}'
    digest = hashlib.sha256(body.encode()).hexdigest()
    store.musical_profiles.publish_recordings([('song|artist', body, 'v', digest)], 31)
    statements = []
    monkeypatch.setattr(fao, 'read', lambda *args, **kwargs: pytest.fail('Repository opened a file'))
    monkeypatch.setattr(fao, 'write', lambda *args, **kwargs: pytest.fail('Repository wrote a file'))
    repository = store.musical_profiles.repository
    store.conn.set_trace_callback(statements.append)
    try:
        facts = repository.recording_facts(['song|artist'])['song|artist']
        assert facts[0][0][0] == source
        refs = repository.profile_references(['song|artist'])
        assert refs[0][1] == '' and refs[0][5] is not None
        source_digest = facts[0][0][3]
        assert repository.provenance_references('song|artist', [source_digest])[0][0] == source
    finally:
        store.conn.set_trace_callback(None)
    assert not any(sql.lstrip().upper().startswith('BEGIN') for sql in statements)
    assert not store.conn.in_transaction


def test_profile_files_are_written_before_the_repository_transaction(store, monkeypatch):
    source = seed_source(store)
    prepare, published = fao.prepare, []

    def outside_transaction(path, *args, **kwargs):
        assert not store.conn.in_transaction
        published.append(path)
        return prepare(path, *args, **kwargs)

    monkeypatch.setattr(fao, 'prepare', outside_transaction)
    assert musical_preparation.source_step(store, 30)
    assert not store.conn.execute('SELECT 1 FROM rec_musical_sources WHERE id=? AND pending_position IS NOT NULL',
                                  (source,)).fetchone()
    body = '{"version":"v","dimensions":{}}'
    digest = hashlib.sha256(body.encode()).hexdigest()
    store.musical_profiles.publish_recordings([('song|artist', body, 'v', digest)], 31)
    assert len(published) >= 2
    assert store.musical_profiles.by_keys(['song|artist'])['song|artist']['version'] == 'v'
    assert not store.conn.in_transaction


@pytest.mark.parametrize('runtime', [False, True])
def test_library_facts_match_recording_facts_with_missing_heads_and_corrections(store, runtime):
    if runtime:
        with store.conn:
            metadata_runtime.activate(store.conn)
    source = seed_source(store)
    assert musical_preparation.source_step(store, 30)
    key = 'song|artist'
    entry = store.conn.execute('SELECT id FROM track_sources WHERE video_id=?', ('video',)).fetchone()[0]
    rid = store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (entry,)).fetchone()[0]
    with store.conn:
        save_to_library(store.conn, [entry], None, origin='fixture')
        prepared_inputs.upsert(store.conn, key,
            {'library': {'genre': None, 'year': None, 'audio': {}}, 'discovered': None}, 'd' * 64, 1, 1)
        catalog_writes.choose_field(store.conn, entry, 'bpm', 130)
        catalog_writes.choose_field(store.conn, entry, 'genre', None)
        # A prepared catalog row outside Library must not leak into grooming.
        store.conn.execute("INSERT INTO recordings(identity_key) VALUES ('outside')")
        prepared_inputs.upsert(store.conn, 'outside',
            {'library': {'genre': None, 'year': None, 'audio': {}}, 'discovered': None}, 'd' * 64, 1, 1)
        # An unprepared source sorts before the published source and must still
        # occupy the first slot when the caller admits only one source.
        blocked_id = store.conn.execute(
            "INSERT INTO rec_musical_sources(provider,scope,entity_id) "
            "VALUES ('!fixture','recording','not-prepared')"
        ).lastrowid
        store.conn.execute('INSERT INTO rec_musical_links(source_id,recording_id,delivery_id) VALUES (?,?,?)',
                           (blocked_id, rid, ''))
    repository = store.musical_profiles.repository
    assert repository.library_recording_facts() == repository.recording_facts([key])
    assert repository.library_recording_facts(max_sources=1) == repository.recording_facts([key], max_sources=1)
    refs, _choices, truncated = repository.library_recording_facts(max_sources=1)[key]
    assert refs == [] and truncated
    assert store.musical_profiles.library_recording_inputs()[key][1] == {'bpm': 130, 'genre': None}


def test_unchanged_recording_profile_staging_and_publication_skip_file_writes(store, monkeypatch):
    seed_source(store)
    body = '{"dimensions":{},"version":"v"}'
    digest = hashlib.sha256(body.encode()).hexdigest()
    rows = [('song|artist', body, 'v', digest)]
    store.musical_profiles.publish_recordings(rows, 31)
    receipts_before = store.conn.execute(
        "SELECT count(*) FROM collection_file_writes WHERE kind='profile'").fetchone()[0]
    writes = []
    original_prepare = fao.prepare

    def track_writes(path, *args, **kwargs):
        writes.append(path)
        return original_prepare(path, *args, **kwargs)

    monkeypatch.setattr(fao, 'prepare', track_writes)
    with store.read_snapshot() as snapshot:
        snapshot.store.musical_profiles.stage_recordings(rows, target=store.musical_profiles)
        assert snapshot.publish_ordered(lambda: store.musical_profiles.publish_recordings(rows, 32))
    assert writes == []
    assert store.conn.execute(
        "SELECT count(*) FROM collection_file_writes WHERE kind='profile'").fetchone()[0] == receipts_before

    updated = '{"dimensions":{"bpm":124},"version":"v"}'
    updated_rows = [('song|artist', updated, 'v', hashlib.sha256(updated.encode()).hexdigest())]
    with store.read_snapshot() as snapshot:
        snapshot.store.musical_profiles.stage_recordings(updated_rows, target=store.musical_profiles)
        assert snapshot.publish_ordered(lambda: store.musical_profiles.publish_recordings(updated_rows, 33))
    assert len(writes) == 1
    assert store.musical_profiles.by_keys(['song|artist'])['song|artist']['dimensions'] == {'bpm': 124}
