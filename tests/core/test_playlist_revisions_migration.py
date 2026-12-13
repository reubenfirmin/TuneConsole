"""Playlist scope cutover retires the 14 JSON revision triggers while preserving predecessor checks."""
from contextlib import closing

import pytest

from tests.core.test_repository_publication_guards_2249 import install_publication_predecessor
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import MigrationError, playlist_scope_state_cutover as change, regular


def test_current_schema_retires_revision_triggers_and_predecessor_checks_them(tmp_path):
    store = Store(tmp_path / 'predecessor.db')
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
    with closing(store.conn) as conn:
        install_publication_predecessor(store, boundary)
        with conn:
            conn.execute('DROP TRIGGER playlist_revision_playlist_items_insert')
        with pytest.raises(MigrationError, match='playlist_revision_playlist_items_insert'):
            store.init_schema()

    current = Store(tmp_path / 'current.db')
    with closing(current.conn) as conn:
        current.init_schema()
        triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        assert not (set(change.REVISION_TRIGGERS) & triggers)
        assert 'library_revisions' not in {row[1] for row in conn.execute('PRAGMA table_info(playlist_scopes)')}
