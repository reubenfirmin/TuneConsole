"""Verify actual-library upgrade through C370 (64 -> 26 persistent triggers)."""
from contextlib import closing
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, remove_domain_integrity_guards as change


def test_installed_library_drops_38_domain_guards_and_reopens(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    store = Store(path)
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
    tables = (
        'albums',
        'audio_annotations',
        'genre_catalog',
        'metadata_conflicts',
        'play_events',
        'playlist_scopes',
        'playlists',
        'playlist_items',
        'prepared_recording_inputs',
        'radio_sessions',
        'radio_queue_items',
        'recording_relationships',
        'recording_vibes',
        'sample_attributes',
        'settings',
        'taste_axes',
    )
    with closing(store.conn) as conn:
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, prepare_change=lambda name, now: store._application.prepare_migration(store, name, now))

        counts_before = {
            table: conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            for table in tables
        }
        triggers_before = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        assert triggers_before == 64

        with monkeypatch.context() as c370:
            c370.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
            store.init_schema()
        store._bind_repositories()

        triggers_after = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        assert triggers_after == 26
        present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        assert not (set(change.NAMES) & present)
        counts_after = {
            table: conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            for table in tables
        }
        assert counts_after == counts_before
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()

        report.update(
            triggers_before=triggers_before,
            triggers_after=triggers_after,
            remaining_triggers=sorted(present),
            table_counts=counts_after,
        )

    reopened = Store(path)
    with closing(reopened.conn) as conn:
        with monkeypatch.context() as c370:
            c370.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
            reopened.init_schema()
        assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == 26
        report['schema_changes'] = conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0]
    report_file('domain-integrity-guards-2249.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, sort_keys=True))
