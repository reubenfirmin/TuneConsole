"""Verify metadata evidence retirement on a private actual-library snapshot."""
from contextlib import closing
import sqlite3

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.core.store import Store
from yt_playlist.core import metadata_runtime_files
from yt_playlist.core.migrations import legacy_metadata_attempts
from yt_playlist.repos import metadata_runtime


def test_metadata_retirement_on_actual_library():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as source:
        before = {name: source.execute(f'SELECT COUNT(*) FROM {name}').fetchone()[0]
                  for name in ('metadata_deliveries', 'metadata_observations',
                               'provider_attempts', 'metadata_conflicts')}
    store = Store(path)
    try:
        store.init_schema()
        assert store.conn.execute('SELECT MAX(version) FROM schema_changes').fetchone()[0] == 276
        assert store.conn.execute('PRAGMA foreign_key_check').fetchone() is None
        old_tables = ('metadata_deliveries', 'metadata_observations',
                      'native_metadata_observations', 'provider_attempts')
        assert not store.conn.execute('SELECT name FROM sqlite_schema WHERE type=\'table\' '
            f'AND name IN ({",".join("?" for _ in old_tables)})', old_tables).fetchall()
        conflicts = store.conn.execute('SELECT COUNT(*) FROM metadata_conflicts').fetchone()[0]
        assert conflicts == before['metadata_conflicts']
        retained = 0
        for row in store.conn.execute('SELECT runtime_id,runtime_revision FROM metadata_conflicts '
                                      'WHERE runtime_id IS NOT NULL ORDER BY runtime_id'):
            document = metadata_runtime_files.read(store.conn, 'conflicts', (row[0],), row[1])
            assert isinstance(document, dict)
            retained += 1
        assert retained == conflicts
        print({'source_counts': before, 'retained_conflicts': conflicts,
               'retired_tables': old_tables, 'schema': 276})
    finally:
        store.conn.close()


def test_item_answers_keep_their_actual_catalog_source_during_cutover():
    """Replay known provider responses on two real YouTube videos in a private snapshot."""
    path = managed_database()
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    store = Store(path)
    try:
        pair = store.conn.execute(
            'SELECT a.id first_id,b.id second_id,a.video_id first_video,b.video_id second_video,'
            'a.recording_id FROM track_sources a JOIN track_sources b '
            'ON b.recording_id=a.recording_id AND b.id>a.id '
            "WHERE a.source_type='youtube' AND b.source_type='youtube' ORDER BY a.id,b.id LIMIT 1").fetchone()
        assert pair is not None, 'Actual catalog has no recording with two videos'
        first, second, recording = pair['first_id'], pair['second_id'], pair['recording_id']
        provider = 'cutover-source-check'
        already_active = metadata_runtime.active(store.conn)
        if already_active:
            # Installed compact-file libraries must keep using that format while
            # the remaining old SQL tables are retired. Do not manufacture an
            # impossible mix of current files and new predecessor-only writes.
            store._bind_repositories()
            key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (recording,)).fetchone()[0]
            store.enrichment_state.record_enrichment_attempt(key, provider, {'bpm': 120},
                video_id=pair['first_video'], now=100, run_id='first-source')
            store.enrichment_state.record_enrichment_attempt(key, provider, {'mb_year': '2001'},
                video_id=pair['second_video'], now=200, run_id='second-source')
        else:
            with store.conn:
                store.conn.execute('BEGIN IMMEDIATE')
                legacy_metadata_attempts.record(store.conn, first, provider, {'bpm': 120},
                    cycle=0, now=100, run_id='first-source')
                legacy_metadata_attempts.record(store.conn, second, provider, {'mb_year': '2001'},
                    cycle=0, now=200, run_id='second-source')
        store.init_schema()
        assert store.conn.execute('PRAGMA foreign_key_check').fetchone() is None
        first_fields = store.enrichment_state.enrichment_provider_state(
            recording, include_previous=True, entry_id=first)[provider]['fields']
        second_fields = store.enrichment_state.enrichment_provider_state(
            recording, include_previous=True, entry_id=second)[provider]['fields']
        assert first_fields == {'bpm': 120}
        assert second_fields == {'bpm': 120, 'mb_year': '2001'}
        print({'recording_id': recording, 'inputs': dict(pair), 'first_fields': first_fields,
               'second_fields': second_fields, 'provider_responses': 'controlled replay',
               'compact_files_already_active': already_active,
               'schema': store.conn.execute('SELECT MAX(version) FROM schema_changes').fetchone()[0]})
    finally:
        store.conn.close()
