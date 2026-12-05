"""Check generic proposal retirement on a private copy of the user's Library."""

from contextlib import closing
import hashlib
import sqlite3

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.core.store import Store


PRESERVED = (
    'rec_served_impressions', 'rec_response_events', 'recommendation_generations',
    'recommendation_pools', 'metadata_observations', 'rec_musical_sources',
    'collection_file_writes', 'discovery_sources',
)


def _fingerprint(conn, table):
    digest = hashlib.sha256()
    count = 0
    if table == 'collection_file_writes':
        # C253 strips only obsolete group roots from prepared home manifests.
        # Compare the normalized manifest while checking every other column.
        columns = [row[1] for row in conn.execute('PRAGMA table_info(collection_file_writes)')]
        columns = [
            ("CASE WHEN display_key GLOB 'prepared_home:*' "
             "AND json_type(display_manifest,'$.group_roots') IS NOT NULL "
             "THEN json_remove(display_manifest,'$.group_roots') ELSE display_manifest END")
            if column == 'display_manifest' else column for column in columns
        ]
        query = f"SELECT {', '.join(columns)} FROM {table} ORDER BY rowid"
    else:
        query = f'SELECT * FROM {table} ORDER BY rowid'
    for row in conn.execute(query):
        digest.update(repr(tuple(row)).encode())
        count += 1
    return count, digest.hexdigest()


def test_generic_proposal_retirement_preserves_current_evidence():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed Library snapshot')
    with closing(sqlite3.connect(path)) as conn:
        source_change = conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0]
        assert source_change < 255
        assert conn.execute('SELECT count(*) FROM rec_proposals').fetchone()[0] == 0
        before = {table: _fingerprint(conn, table) for table in PRESERVED}

    store = Store(path)
    try:
        store.init_schema()
    finally:
        store.conn.close()

    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == 257
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='rec_proposals'").fetchone()
        assert {table: _fingerprint(conn, table) for table in PRESERVED} == before
        assert not conn.execute("SELECT 1 FROM collection_file_writes WHERE display_key GLOB 'prepared_home:*' AND json_type(display_manifest,'$.group_roots') IS NOT NULL LIMIT 1").fetchone()
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()
    print({'source_change': source_change, 'preserved_rows': {table: before[table][0] for table in PRESERVED}})
