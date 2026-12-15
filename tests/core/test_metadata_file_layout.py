"""Upgrade installed file layouts while keeping every selected profile and decision."""
import hashlib
import json
from dataclasses import replace

import pytest

from yt_playlist.core import fao, metadata_file_contract as contract
from yt_playlist.core.metadata_contract import EXPIRY
from yt_playlist.core.migrations import (
    enrichment_results_and_musical_sources_cutover as enrichment_cutover,
    metadata_file_layout as layout,
)
from yt_playlist.core.native_metadata_policy import source_key as native_source_key
from yt_playlist.core.schema_contract import MigrationError
from tests import catalog_write_support as catalog_writes
from yt_playlist.repos import metadata_runtime_files, profile_files


def _installed_profile(conn, kind, table, owner, text):
    digest = hashlib.sha256(text.encode()).hexdigest()
    pack, = profile_files.ProfileFiles.describe(kind, [(str(owner), owner, text, 'v1', digest)])
    path = layout.profile_path(profile_files.directory(conn), kind, pack['digest'])
    fao.write(path, pack['raw'])
    conn.execute(f"UPDATE {table} SET musical_profile_version='v1',musical_profile_digest=?,"
                 "musical_profile_prepared_at=10,musical_profile_publication=?,musical_profile_size=?",
                 (digest, pack['digest'], len(text.encode())))
    return path


def test_profiles_history_and_mixed_decision_revisions_survive_rollback_and_retry(file_backed_store):
    store = file_backed_store
    track = store.tracks.upsert_track('v', 'Song', 'Artist', '', 180)
    conn = store.conn
    root = metadata_runtime_files.directory(conn)
    raw = '{ "tag": "café" }'
    native_owner = native_source_key('provider', 'recording', '1')
    with conn.atomic():
        conn.execute('DROP VIEW served_vibe_fits')
        conn.execute('DROP TABLE rec_musical_links')
        conn.execute('DROP TABLE rec_musical_sources')
        conn.execute(enrichment_cutover.OLD_REC_MUSICAL_SOURCES_SQL)
        conn.execute(enrichment_cutover.OLD_REC_MUSICAL_LINKS_SQL)
        conn.execute(enrichment_cutover.OLD_SERVED_VIBE_FITS_VIEW)
        for sql in layout.predecessor(()):
            conn.execute(sql)
        conn.execute('INSERT INTO settings(key,value) VALUES (?,?)',
                     (EXPIRY, json.dumps({'gc_shard': 4, 'gc_cursor': 3, 'gc_after': 0})))
        catalog_writes.choose_field(conn, track, 'bpm', 120)
        catalog_writes.choose_field(conn, track, 'bpm', 125)
        identity, = conn.execute('SELECT id FROM current_runtime_choices').fetchone()
        first = metadata_runtime_files.reference_path(conn, 'choices', (identity,), 1)
        second = metadata_runtime_files.reference_path(conn, 'choices', (identity,), 2)
        old_first = layout.metadata_path(root, 'choices', (identity,), 1)
        original = fao.read(first).bytes
        fao.write(old_first, original)
        conn.execute("DELETE FROM collection_file_writes WHERE kind='runtime-metadata' AND file_address=?",
                     (contract.record_id(first),))
        fao.delete(first)
        conn.execute("INSERT INTO rec_musical_sources(source_key,provider,scope,entity_id) "
                     "VALUES (?,'provider','recording','1')", (native_owner,))
        source = layout.metadata_path(root, 'native', (native_owner,), 1)
        fao.write(source, contract.encode('native', (native_owner,), 1, {'observations': {}}))
        archive = layout.metadata_path(root, 'history', (1,), 1)
        fao.write(archive, contract.encode('history', (1,), 1, {'rows': [[1]]}))
        recording, key = conn.execute('SELECT id,identity_key FROM recordings').fetchone()
        pack = _installed_profile(conn, 'recording', 'recordings', recording, raw)
        source_pack = _installed_profile(conn, 'source', 'rec_musical_sources', native_owner, raw)
        source_pack.write_bytes(fao.read(source_pack).bytes)
        archive.write_bytes(fao.read(archive).bytes)
    old = [pack, source_pack, source, archive, old_first]
    assert (archive, True) in layout.installed_metadata_paths(conn, metadata_runtime_files.references(conn))
    assert set(layout.installed_profile_paths(conn)) == {pack, source_pack}
    checkpoint = profile_files.directory(conn) / '.collection-v2.json'
    fao.write(checkpoint, b'{"prefix":3}')
    old.append(checkpoint)
    for path in (pack, source):
        content = fao.read(path)
        fao.write(path, fao.Content(content.bytes, metadata=replace(content.info,
            mtime_ns=1234000000000, ctime_ns=1233000000000)))
    fao.write(old_first, contract.encode('choices', (identity + 1,), 1, {}))
    with pytest.raises(ValueError, match='owner or checksum'), conn:
        conn.execute('BEGIN IMMEDIATE')
        layout.install(conn, None)
    assert all(path.is_file() for path in old)
    assert conn.execute("SELECT musical_profile_file_id FROM recordings").fetchone()[0] is None
    fao.write(old_first, original)
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        layout.install(conn, None)
        from yt_playlist.core.migrations import worker_document_files
        worker_document_files.install(conn, None)
        layout.validate(conn)
        assert all(path.is_file() for path in old)
    new_pack = next(path for path in profile_files.references(conn) if 'recording' in path.parts)
    fao.write(new_pack, b'{}')
    with pytest.raises(MigrationError, match='Changed profile replacement'):
        layout.cleanup(conn)
    assert pack.is_file()
    fao.write(new_pack, fao.read(pack))
    layout.cleanup(conn)
    layout.cleanup(conn)
    with conn.atomic():
        enrichment_cutover._migrate_musical_sources_and_links(conn)
    source_id, = conn.execute('SELECT id FROM rec_musical_sources').fetchone()
    assert all(not path.exists() for path in old)
    assert store.enrichment_state.repository.expiry_state() == {'gc_cursor': 3, 'gc_after': 0}
    assert store.musical_profiles.collect(10, limit=64) == 0
    assert profile_files.read(conn, 'recording', key) == raw
    assert profile_files.read(conn, 'source', source_id) == raw
    for path in (new_pack, metadata_runtime_files.reference_path(conn, 'native', (native_owner,), 1)):
        info = fao.read(path).info
        assert (info.mtime_ns, info.ctime_ns) == (1234000000000, 1233000000000)
    assert metadata_runtime_files.read(conn, 'native', (native_owner,), 1) == {'observations': {}}
    assert metadata_runtime_files.read(conn, 'history', (1,), 1) == {'rows': [[1]]}
    archived = metadata_runtime_files.reference_path(conn, 'history', (1,), 1)
    assert (archived, True) in layout.installed_metadata_paths(conn, metadata_runtime_files.references(conn))
    raw_choice = json.loads(original)
    expected_choice = raw_choice['body']['data'] if 'body' in raw_choice else raw_choice['data']
    assert metadata_runtime_files.read(conn, 'choices', (identity,), 1) == expected_choice
    assert metadata_runtime_files.reference_path(conn, 'choices', (identity,), 2) == second
    assert not conn.execute('PRAGMA foreign_key_check').fetchone()


def test_migration_rejects_redirected_profile_destination(file_backed_store, tmp_path):
    store = file_backed_store
    store.tracks.upsert_track('v', 'Song', 'Artist', '', 180)
    conn = store.conn
    with conn:
        conn.execute('DROP VIEW served_vibe_fits')
        conn.execute('DROP TABLE rec_musical_links')
        conn.execute('DROP TABLE rec_musical_sources')
        conn.execute(enrichment_cutover.OLD_REC_MUSICAL_SOURCES_SQL)
        conn.execute(enrichment_cutover.OLD_REC_MUSICAL_LINKS_SQL)
        conn.execute(enrichment_cutover.OLD_SERVED_VIBE_FITS_VIEW)
        for sql in layout.predecessor(()):
            conn.execute(sql)
        recording, = conn.execute('SELECT id FROM recordings').fetchone()
        old = _installed_profile(conn, 'recording', 'recordings', recording, '{}')
    redirected = tmp_path / 'unrelated'
    redirected.mkdir()
    (profile_files.directory(conn) / 'recording' / 'by-id').symlink_to(redirected, target_is_directory=True)
    with pytest.raises(MigrationError, match='Unexpected link'), conn:
        conn.execute('BEGIN IMMEDIATE')
        layout.install(conn, None)
    assert old.is_file()
    assert not list(redirected.iterdir())


def test_provider_answers_and_conflicts_keep_exact_revisions_and_optional_misses(file_backed_store):
    store = file_backed_store
    track = store.tracks.upsert_track('v', 'Song', 'Artist', '', 180)
    conn = store.conn
    root = metadata_runtime_files.directory(conn)
    for provider in ('first', 'missing'):
        store.enrichment_state.record_enrichment_attempt('song|artist', provider, {'bpm': 120},
                                                         now=100.25, video_id='v')
    store.enrichment.upsert_conflict(track, 'bpm', [{'provider': 'first', 'value': 120},
                                                    {'provider': 'second', 'value': 122}], now=101)
    missing, = conn.execute("SELECT metadata_provider_id FROM enrichment_provider_config "
                            "WHERE provider='missing'").fetchone()
    originals = {}
    with conn:
        conn.execute('DROP VIEW served_vibe_fits')
        conn.execute('DROP TABLE rec_musical_links')
        conn.execute('DROP TABLE rec_musical_sources')
        conn.execute(enrichment_cutover.OLD_REC_MUSICAL_SOURCES_SQL)
        conn.execute(enrichment_cutover.OLD_REC_MUSICAL_LINKS_SQL)
        conn.execute(enrichment_cutover.OLD_SERVED_VIBE_FITS_VIEW)
        for sql in layout.predecessor(()):
            conn.execute(sql)
        for kind, owner, revision, _ in metadata_runtime_files.references(conn):
            current = metadata_runtime_files.reference_path(conn, kind, owner, revision)
            if kind == 'conflicts' or owner[1] != missing:
                old = layout.metadata_path(root, kind, owner, revision)
                fao.write(old, fao.read(current))
                originals[kind, owner, revision] = fao.read(old).bytes
            fao.delete(current)
        conn.execute("DELETE FROM collection_file_writes WHERE kind='runtime-metadata'")
        layout.install(conn, None)
        layout.validate(conn)
    layout.cleanup(conn)
    assert {kind for kind, _, _ in originals} == {'alternatives', 'conflicts'}
    for (kind, owner, revision), raw in originals.items():
        assert fao.read(metadata_runtime_files.reference_path(conn, kind, owner, revision)).bytes == raw
        assert not layout.metadata_path(root, kind, owner, revision).exists()
    recording, = conn.execute("SELECT id FROM recordings").fetchone()
    assert metadata_runtime_files.read(conn, 'alternatives', (recording, missing), 100.25, missing=True) is None
