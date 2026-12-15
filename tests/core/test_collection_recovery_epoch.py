"""Track collection ownership changes across real database connections."""
from contextlib import closing
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.store_fixture_support import without_query_timing
from yt_playlist.repos import collection_recovery_epoch as epoch
from yt_playlist.core.migrations import migrate


pytestmark = pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')


def test_epoch_tracks_repository_external_writes_and_rollback(file_backed_store):
    store = file_backed_store
    assert store.sync.repository.state_facts()['attempt'] is None
    store.playlist_recipes.set_recipe('P', {'kept': True}, 1)
    filename = store.conn.execute("SELECT recipe_recovery_filename FROM playlist_scopes WHERE id='P'").fetchone()[0]
    revision = lambda: epoch.revision(store.conn)
    original = revision()
    with closing(sqlite3.connect(store._db_path)) as writer:
        writer.execute("UPDATE playlist_scopes SET recipe_recovery_filename=? WHERE id='P'", (filename + '.new',))
        assert revision() == original  # uncommitted ownership is not current
        writer.rollback()
        assert revision() == original
        with writer:
            writer.execute("UPDATE playlist_scopes SET recipe_recovery_filename=? WHERE id='P'", (filename,))
            writer.execute("INSERT INTO settings VALUES ('independent-write','kept')")
        assert revision() == original
        with writer:
            writer.execute("UPDATE playlist_scopes SET recipe_recovery_filename=? WHERE id='P'", (filename + '.new',))
            epoch.changed(writer)
        assert revision() == original + 1
        with writer:
            writer.execute("DELETE FROM playlist_scopes WHERE id='P'")
            epoch.changed(writer)
        assert revision() == original + 2


def test_restart_accepts_repository_owned_notifications(file_backed_store):
    store = file_backed_store
    with store.conn:
        store.conn.execute('UPDATE collection_file_writes SET ownership_revision=ownership_revision WHERE id=0')
    migrate(store.conn)
    assert not store.conn.execute("SELECT 1 FROM sqlite_schema WHERE name='collection_recovery_changed_playlist_scopes_update'").fetchone()
