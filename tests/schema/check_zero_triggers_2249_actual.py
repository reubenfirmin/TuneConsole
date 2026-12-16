"""Actual-library upgrade verification that C374 reaches zero persistent SQLite triggers."""
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, remove_remaining_schema_triggers
from yt_playlist.repos import collection_file_writes, content_work


def test_actual_library_reaches_zero_persistent_triggers(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')

    boundary = next(
        i for i, change in enumerate(regular.CHANGES)
        if change.name == remove_remaining_schema_triggers.NAME
    )

    store = Store(path)
    try:
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(
                store.conn,
                prepare_change=lambda name, now: store._application.prepare_migration(store, name, now),
            )
        triggers_before = [
            row[0]
            for row in store.conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger' ORDER BY name")
        ]
        assert set(triggers_before) == set(remove_remaining_schema_triggers.NAMES)
        history_before = list(map(tuple, store.conn.execute('SELECT * FROM schema_changes ORDER BY version')))

        store.init_schema()

        triggers_after = [
            row[0]
            for row in store.conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger' ORDER BY name")
        ]
        assert triggers_after == []
        history_after = list(map(tuple, store.conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        assert history_after[:len(history_before)] == history_before
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()

        # Verify direct content_refresh_queue enqueue and receipt validation on the upgraded actual library.
        sample_rec = store.conn.execute('SELECT id, identity_key FROM recordings ORDER BY id LIMIT 1').fetchone()
        assert sample_rec is not None
        with store.conn:
            content_work.for_recording(store.conn, sample_rec['id'])
        assert store.conn.execute(
            'SELECT 1 FROM content_refreshes WHERE identity_key=?', (sample_rec['identity_key'],)
        ).fetchone() is not None
        collection_file_writes.validate_receipt('profile', 'recording', 128)

        report.update(
            triggers_before=triggers_before,
            triggers_after=triggers_after,
            triggers_remaining=len(triggers_after),
            direct_content_enqueue='passed',
            foreign_keys='passed',
        )
    finally:
        store.conn.close()

    report_file('zero-triggers-2249.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, sort_keys=True))
