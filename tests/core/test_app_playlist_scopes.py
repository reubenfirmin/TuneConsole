"""App-owned playlists retain their members and use the normal playlist metadata."""
from contextlib import closing
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.genre_catalog_support import bound_catalog
from tests.core.predecessor_catalog import seed_entry
from yt_playlist.core.migrations import regular, schema_bootstrap
from yt_playlist.composition.store import Store


def test_installed_app_playlist_gets_scope_without_changing_members(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    database = Store(tmp_path / 'installed.db')
    with closing(database.conn) as conn:
        # Start at the shipped predecessor, where app playlists had no scope.
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1)
        with monkeypatch.context() as previous:
            previous.setattr(regular, 'CHANGES', regular.CHANGES[:244])
            database.init_schema()
        source = seed_entry(conn, 'video', 'Song', 'Artist', duration_s=180)
        recording = database.tracks.track_detail('video')['recording_id']
        with conn.atomic():
            playlist = conn.execute(
                'INSERT INTO playlists(title,track_count,content_hash,first_seen,last_seen,last_changed,'
                'allow_multiple_versions,device_generated) VALUES (?,1,?,1,1,1,1,1) RETURNING id',
                ('Saved playlist', 'unchanged')).fetchone()[0]
            conn.execute('INSERT INTO playlist_items(playlist_id,position,track_source_id,recording_id,'
                         "recording_reference,source_policy) VALUES (?,0,?,?,?,'youtube')",
                         (playlist, source, recording, str(recording)))
        columns = 'id,playlist_id,track_source_id,position,recording_id,recording_reference'
        entries = [tuple(row) for row in conn.execute(f'SELECT {columns} FROM playlist_items')]
        history = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]

        database.init_schema()
        saved = database.playlists.get_playlist(playlist)
        assert saved.title == 'Saved playlist' and saved.content_hash == 'unchanged'
        assert [tuple(row) for row in conn.execute(f'SELECT {columns} FROM playlist_items')] == entries
        assert [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')][:244] == history
        assert conn.execute('SELECT kind,provider_playlist_id FROM playlist_scopes '
                            'WHERE id=?', (saved.playlist_scope_id,)).fetchone()[:] == ('app', None)
        assert 'allow_multiple_versions' not in {row[1] for row in conn.execute('PRAGMA table_info(playlists)')}
        # App playlists have no account revision key. Their ordinary edits
        # succeed with playlist sync revisions retired from playlist_scopes.
        with conn.atomic():
            conn.execute('UPDATE playlists SET title=? WHERE id=?', ('Renamed playlist', playlist))
            conn.execute('UPDATE playlist_items SET position=position WHERE playlist_id=?', (playlist,))
        assert 'library_revisions' not in {row[1] for row in conn.execute('PRAGMA table_info(playlist_scopes)')}
        database.playlists.set_playlist_group(saved.playlist_scope_id, 'Favourites')
        database.playlist_recipes.set_recipe(saved.playlist_scope_id, {'model': 'cluster'}, 2)
        database.playlist_recipes.set_cluster_canvas(saved.playlist_scope_id, '{"v":1,"nodes":[]}', 2)
        assert database.playlist_recipes.get_recipe(saved.playlist_scope_id) == {'model': 'cluster'}
        assert database.playlist_recipes.get_cluster_canvas(saved.playlist_scope_id) == '{"v":1,"nodes":[]}'
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        # Retain the guard against assigning an unrelated playlist owner later.
        with conn.atomic():
            conn.execute("INSERT INTO playlist_scopes(id,kind) VALUES ('other','app')")
        from yt_playlist.repos.playlist_scopes import require_membership_update
        with pytest.raises(sqlite3.IntegrityError, match='immutable'):
            require_membership_update(conn, playlist, new_scope_id='other')

    with closing(Store(tmp_path / 'installed.db').conn) as restarted:
        regular.validate(restarted)
        assert [tuple(row) for row in restarted.execute(f'SELECT {columns} FROM playlist_items')] == entries
