"""Regression tests for #2682: sparse-page VACUUM must not break ReadSnapshot publication."""
from yt_playlist.composition.store import Store
from yt_playlist.core import sqlite_lifecycle
from yt_playlist.repos import managed_file_retention


def test_2682_reclaim_pages_refreshes_revision_schema_version_after_vacuum(tmp_path, monkeypatch):
    store = Store(tmp_path / 'state.db')
    try:
        store.init_schema()
        before_schema = sqlite_lifecycle.schema_version(store.conn)
        assert store._snapshot_revisions.schema_version == before_schema

        with store.conn:
            for index in range(40):
                store.conn.execute(
                    'INSERT INTO recordings(identity_key,title,artist) VALUES (?,?,?)',
                    (f'v-{index}', f'Track {index} ' + ('Y' * 2048), 'Artist'),
                )
            store.conn.execute("DELETE FROM recordings WHERE identity_key LIKE 'v-%'")

        # Force sparse-page VACUUM inside reclaim_pages and capture a pre-VACUUM snapshot first.
        orig_compact = managed_file_retention.compact_sparse_database
        monkeypatch.setattr(
            managed_file_retention,
            'compact_sparse_database',
            lambda conn: orig_compact(conn, min_reclaim_bytes=0, min_unused_ratio=0.0),
        )

        with store.read_snapshot() as stale_snapshot:
            reclaimed = store.retention.reclaim_database_pages(pages=0)
            assert reclaimed['compacted']['vacuumed'] is True
            after_schema = sqlite_lifecycle.schema_version(store.conn)
            assert after_schema > before_schema
            assert store._snapshot_revisions.schema_version == after_schema

            # A snapshot captured before VACUUM still defers safely once.
            def write_from_stale():
                store.conn.execute(
                    "INSERT INTO recordings(identity_key,title,artist) VALUES ('stale','S','A')"
                )
            assert stale_snapshot.publish(write_from_stale) is False

        # Snapshots captured after VACUUM see the refreshed baseline and publish normally.
        store.maintenance_diagnostics.reset() if hasattr(store.maintenance_diagnostics, 'reset') else None
        before_revs = store._snapshot_revisions.capture({('recordings', '')})
        with store.read_snapshot() as post_snapshot:
            assert post_snapshot.store.conn.execute('SELECT COUNT(*) FROM recordings').fetchone()[0] == 0

            def write_after_vacuum():
                store.conn.execute(
                    "INSERT INTO recordings(identity_key,title,artist) VALUES ('post','Post','Artist')"
                )

            assert post_snapshot.publish(write_after_vacuum) is True

        assert store.conn.execute(
            "SELECT title FROM recordings WHERE identity_key='post'"
        ).fetchone()[0] == 'Post'
        assert store.conn.execute(
            "SELECT title FROM recordings WHERE identity_key='stale'"
        ).fetchone() is None
        # TEMP revision triggers remain active across VACUUM.
        after_revs = store._snapshot_revisions.capture({('recordings', '')})
        assert after_revs != before_revs
    finally:
        store.conn.close()
