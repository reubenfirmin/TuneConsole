"""Opt-in actual-library verification of storage and file retention."""
from contextlib import closing
from pathlib import Path
import time

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.core import sqlite_lifecycle
from yt_playlist.core.migrations import schema_definition
from yt_playlist.repos.state_document_files import COMMANDS
from tests.library_image.fixtures import managed_database
from tests.schema.actual_library import copy_readonly_library


def test_actual_library_upgrade_retention_and_wal_truncate(request, tmp_path, monkeypatch):
    option = request.config.getoption('--schema-source-db')
    if not option:
        pytest.skip('Supply --schema-source-db for an isolated actual-library check')
    path = Path(option).resolve(strict=True)
    destination = copy_readonly_library(path, tmp_path / 'state.db', monkeypatch, {})

    store = Store(destination)
    try:
        store.init_schema()
        schema_definition.validate(store.conn)

        # 1. WAL journal_size_limit and TRUNCATE checkpointing (#2374)
        assert store.conn.execute('PRAGMA journal_size_limit').fetchone()[0] == sqlite_lifecycle.JOURNAL_SIZE_LIMIT_BYTES
        wal_result = sqlite_lifecycle.truncate_wal_checkpoint(store.conn, threshold_bytes=1, busy_timeout_ms=100)
        assert wal_result['busy'] == 0
        assert wal_result['wal_bytes'] == 0

        # 2. C301 retention indexes exist and queries use indexed order without temp B-trees (#2373)
        from yt_playlist.core.migrations import storage_retention_and_trigger_fixes
        storage_retention_and_trigger_fixes.validate(store.conn)
        for sql, expected_indexes in (
            ("SELECT id FROM collection_file_writes WHERE file_status='pending' AND id>0 ORDER BY id LIMIT 10",
             ('ix_collection_file_writes_pending',)),
            ("SELECT file_address FROM collection_file_writes WHERE kind='runtime-metadata' AND selected=0 AND file_status='ready' ORDER BY file_address LIMIT 10",
             ('ix_collection_file_writes_unselected_ready', 'ix_collection_file_address')),
            ("SELECT id,file_address FROM collection_file_writes WHERE kind='recommendation-output' AND file_status='ready' AND display_key IS NULL AND file_address>0 ORDER BY file_address LIMIT 10",
             ('ix_collection_file_writes_detached_rec', 'ix_collection_file_address')),
        ):
            plan = ' '.join(r[3] for r in store.conn.execute('EXPLAIN QUERY PLAN ' + sql).fetchall())
            assert any(ix in plan for ix in expected_indexes), f'Expected one of {expected_indexes} in plan: {plan}'
            assert 'TEMP B-TREE' not in plan.upper(), f'Unexpected temp B-tree in plan: {plan}'

        # 3. Retention actively drains files & dead receipts on the real snapshot without shard livelock (#2373)
        future = time.time() + 7200
        cfw_before = store.conn.execute('SELECT COUNT(*) FROM collection_file_writes').fetchone()[0]
        # Set pending watermark & advance past grace so pending cleanup also exercises live rows
        store.retention.maintain_managed_files(future - 4000)
        managed_removed = store.retention.maintain_managed_files(future)
        emb_removed = store.embeddings.collect(future, max_seconds=1.0)
        prof_removed = store.musical_profiles.collect(future, max_seconds=1.0)
        vibe_removed = store.vibe_models.collect(future, max_seconds=1.0)
        cfw_after = store.conn.execute('SELECT COUNT(*) FROM collection_file_writes').fetchone()[0]

        assert (managed_removed + emb_removed + prof_removed + vibe_removed > 0) or (cfw_after < cfw_before), (
            f'Expected active draining: managed={managed_removed} emb={emb_removed} '
            f'prof={prof_removed} vibe={vibe_removed} cfw={cfw_before}->{cfw_after}'
        )
    finally:
        if hasattr(store, 'retention'):
            store.retention.close()
        store.conn.close()


def test_saved_commands_survive_reader_cleanup_and_restart():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private actual-library snapshot')

    now = time.time()
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        with closing(store.retention), store.read_view(pinned=True) as reader:
            saved = COMMANDS.read(reader.conn, 'definitions')
            if not saved:
                pytest.skip('No stored commands in this snapshot')
            store.retention.maintain_managed_files(now)
            assert COMMANDS.read(reader.conn, 'definitions') == saved

    restarted = Store(path)
    with closing(restarted.conn):
        restarted.init_schema()
        with closing(restarted.retention):
            restarted.retention.maintain_managed_files(now + 7200)
            assert COMMANDS.read(restarted.conn, 'definitions') == saved
