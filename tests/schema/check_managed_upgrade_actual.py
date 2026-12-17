"""Compare library data and installed bodies across upgrade and restart."""
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.composition.store import Store
from yt_playlist.core import fao
from yt_playlist.core.migrations import schema_definition
from yt_playlist.repos.state_document_files import HISTORY
from yt_playlist.repos import sample_files


def _facts(conn):
    facts = {}
    for table, columns in (
        ('album_provider_ids', 'album_id,provider,provider_id'),
        ('saved_album_memberships', 'album_id,account_id,source,saved_at'),
        ('album_tracklists', 'id,album_id,provider,provider_id'),
        ('album_track_occurrences', '*'),
        ('track_sources', 'id,recording_id'),
        ('measurements', 'id,recording_id,vibe,score,support,source,input_digest,measured_at,used_by_model'),
        ('predictions', 'id,recording_id,vibe,score,support,kind,predicted_at'),
        ('recording_vibes', 'recording_id,vibe,score,support,source,measurement_id,prediction_id'),
        ('artist_credit_observations', 'id,entry_id,credit_id,source,is_selected,is_capture_head'),
    ):
        where = 'WHERE is_selected=1 OR is_capture_head=1' if table == 'artist_credit_observations' else ''
        digest, count = sha256(), 0
        order = '1,2,3' if table in ('album_provider_ids', 'saved_album_memberships') else '1,2'
        for row in conn.execute(f'SELECT {columns} FROM {table} {where} ORDER BY {order}'):
            digest.update(repr(tuple(row)).encode() + b'\n')
            count += 1
        facts[table] = count, digest.hexdigest()
    return facts


def _samples(conn):
    return {key: (Path(path), fao.read(path).digest) for key, path in conn.execute(
        "SELECT id,filename FROM sample_attributes WHERE file_status='ready'")}


def test_installed_library_survives_upgrade_and_restart():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private library snapshot')
    check_installed_library(path)


def check_installed_library(path):
    store = Store(path)
    with closing(store.conn) as conn:
        original_history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        archived = HISTORY.read(conn, 'previous')
        before = _facts(conn)
        originals = _samples(conn)
        print('Before upgrade', {key: value[0] for key, value in before.items()}, flush=True)
        store.init_schema()
        schema_definition.validate(conn)
        assert _facts(conn) == before
        current = _samples(conn)
        assert current.keys() == originals.keys()
        for key, (_, digest) in originals.items():
            target = sample_files.record_path(sample_files.directory(conn), key)
            assert current[key] == (target, digest)
            assert fao.read(target).info.compressed
        assert not conn.execute("SELECT 1 FROM album_provider_ids GROUP BY provider,album_id "
                                "HAVING SUM(is_primary)<>1").fetchone()
        assert not conn.execute("SELECT 1 FROM settings WHERE key='artist_credit_retention'").fetchone()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        ledger = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        assert ledger[:len(original_history)] == original_history
        assert HISTORY.read(conn, 'previous') == archived
        store.retention.close()
    restarted = Store(path)
    with closing(restarted.conn) as conn:
        restarted.init_schema()
        with closing(restarted.retention):
            assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version'))) == ledger
            assert HISTORY.read(conn, 'previous') == archived
            assert _facts(conn) == before
            assert _samples(conn) == current
