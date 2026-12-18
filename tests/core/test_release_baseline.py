"""Exercise startup and offline recovery on the released SQLite layout."""
from contextlib import closing
import hashlib
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.core import destination_schema
from yt_playlist.core.migrations import MigrationError, migrate, registry, regular, schema_bootstrap
from yt_playlist.composition.store import Store
from yt_playlist.repos.state_document_files import HISTORY


def test_release_upgrade_retains_rows_and_applied_history(tmp_path):
    assert hashlib.sha256(destination_schema.RELEASE_DEFINITION.read_bytes()).hexdigest() == (
        '7f7e37a0adc39827c0e9cca50c16bc041e387cb00e14ff465c0f4fff6d01057b')
    path = tmp_path / 'released.db'
    archive = {'installed_numbered_history': [[m.version, m.name, m.version + .5] for m in registry.MIGRATIONS]}
    with closing(Store(path).conn) as conn:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            schema_bootstrap.install_release(conn, 1.)
            conn.execute('UPDATE schema_changes SET applied_at=version+0.25')
            conn.execute("INSERT INTO accounts(id,label,is_master) VALUES (1,'Main',1)")
            HISTORY.write(conn, 'previous', archive)
        original = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        assert len(original) == destination_schema.RELEASE_CHANGE == 387
    for _ in range(2):
        store = Store(path)
        with closing(store.conn) as conn:
            store.init_schema()
            history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
            assert history[:len(original)] == original
            assert len(history) == len(regular.CHANGES)
            assert HISTORY.read(conn, 'previous') == archive
            assert conn.execute('SELECT label FROM accounts WHERE id=1').fetchone()[0] == 'Main'
            assert not conn.execute('PRAGMA foreign_key_check').fetchone()
            assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='schema_migrations'").fetchone()


def test_populated_release_keeps_catalog_files_and_preferences(tmp_path):
    from tests.schema.check_managed_upgrade_actual import check_installed_library
    from tests.schema.check_preference_storage_actual import check_preferences
    from tests.schema.check_runtime_cutover_actual import check_retained_data
    from yt_playlist.providers import enrichment

    path = tmp_path / 'populated.db'
    store = Store(path)
    with closing(store.conn) as conn:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            schema_bootstrap.install_release(conn, 1.)
        store.init_schema()
        store.accounts.upsert_account('Main', None, True)
        store.tracks.upsert_track('first', 'First', 'Artist', 'Album', 180)
        enrichment.save_config(store, [{'name': 'lastfm', 'enabled': False}])
        recipe = store.road_trip.save_road_trip_recipe(None, 'Trip', 50, [], [], 60, 1)
        store.road_trip.save_road_trip_draft(recipe, {'revision': 'initial', 'picks': ['first']}, 2)
    check_installed_library(path)
    check_retained_data(path)
    check_preferences(path, {})


def test_pending_change_commits_with_its_history_and_retries_after_failure(monkeypatch):
    with closing(sqlite3.connect(':memory:')) as conn:
        migrate(conn)
        original = conn.execute('SELECT * FROM schema_changes ORDER BY version').fetchall()
        fail = True

        def apply(connection, context):
            connection.execute("INSERT INTO accounts(id,label,is_master) VALUES (1,'Main',1)")

        def validate(connection):
            assert connection.execute('SELECT label FROM accounts WHERE id=1').fetchone()[0] == 'Main'
            if fail:
                raise MigrationError('injected failure')

        version = len(original) + 1
        change = regular.Change(version, 'pending', apply, validate)
        monkeypatch.setattr(regular, 'CHANGES', (*regular.CHANGES, change))
        with pytest.raises(MigrationError, match='injected failure'):
            regular.migrate(conn)
        assert not conn.in_transaction
        assert not conn.execute('SELECT * FROM accounts').fetchall()
        assert conn.execute('SELECT * FROM schema_changes ORDER BY version').fetchall() == original

        fail = False
        regular.migrate(conn, clock=lambda: 42.)
        regular.migrate(conn, clock=lambda: 99.)
        assert conn.execute('SELECT * FROM schema_changes ORDER BY version').fetchall() == [
            *original, (version, 'pending', 42.),
        ]


def test_startup_checks_the_live_schema_when_reusing_a_connection(tmp_path):
    store = Store(tmp_path / 'validation.db')
    with closing(store.conn):
        store.init_schema()
        store.init_schema()
        with store.conn.atomic():
            store.conn.execute('DROP VIEW active_playlists')

        with pytest.raises(MigrationError, match='Missing current view: active_playlists'):
            store.init_schema()


@pytest.mark.parametrize('version', [228, 301, 386])
def test_older_regular_history_is_rejected_before_writing(version):
    with closing(sqlite3.connect(':memory:')) as conn:
        with conn:
            conn.execute(regular.HISTORY_SQL)
            conn.executemany('INSERT INTO schema_changes VALUES (?,?,1)',
                             destination_schema.release_definition()['regular_history'][:version])
        before = list(conn.iterdump())
        for upgrade in (migrate, regular.migrate):
            with pytest.raises(MigrationError, match='predates the v0.1.23'):
                upgrade(conn)
            assert not conn.in_transaction
            assert list(conn.iterdump()) == before


def test_older_database_is_rejected_without_reinitializing_its_data():
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.execute('CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY,name TEXT NOT NULL,applied_at REAL NOT NULL)')
        original = [[item.version, item.name, item.version + 0.25] for item in registry.MIGRATIONS[:33]]
        conn.executemany('INSERT INTO schema_migrations VALUES (?,?,?)', original)
        conn.commit()

        before = list(conn.iterdump())
        with pytest.raises(MigrationError, match='predates the v0.1.23 schema baseline'):
            migrate(conn)
        assert list(conn.iterdump()) == before
