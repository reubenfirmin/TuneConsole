"""Retiring source pins preserves playlist order, repeats and edit undo."""
import json
from contextlib import closing

from tests.genre_catalog_support import bound_catalog
from tests.core.predecessor_catalog import seed_entry
from yt_playlist.core.migrations import regular, schema_bootstrap
from yt_playlist.composition.store import Store


def test_installed_pins_are_removed_without_changing_occurrences(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    database = Store(tmp_path / 'installed.db')
    columns = 'id,playlist_id,track_source_id,position,recording_id,recording_reference'
    with closing(database.conn) as conn:
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1)
        with monkeypatch.context() as previous:
            previous.setattr(regular, 'CHANGES', regular.CHANGES[:253])
            database.init_schema()
        source = seed_entry(conn, 'video', 'Song', 'Artist', duration_s=180)
        recording = database.tracks.track_detail('video')['recording_id']
        with conn.atomic():
            conn.execute("INSERT INTO playlist_scopes(id,kind) VALUES ('@playlist:old','app')")
            pid = conn.execute('INSERT INTO playlists(title,track_count,content_hash,first_seen,last_seen,'
                               'last_changed,playlist_scope_id) VALUES (?,2,?,1,1,1,?) RETURNING id',
                               ('Saved playlist', 'revision', '@playlist:old')).fetchone()[0]
            conn.executemany('INSERT INTO playlist_items(playlist_id,position,track_source_id,recording_id,'
                             'recording_reference,youtube_source_id,source_policy) VALUES (?,?,?,?,?,?,?)',
                             [(pid, 0, source, recording, str(recording), source, 'youtube'),
                              (pid, 1, source, recording, str(recording), None, 'auto')])
            before = [tuple(row) for row in conn.execute(f'SELECT {columns} FROM playlist_items ORDER BY position')]
            undo = {'title': 'Previous name', 'entries': [
                [before[1][0], source, recording, str(recording), source, 'youtube'],
                [before[0][0], source, recording, str(recording), None, 'auto']]}
            conn.execute('UPDATE playlists SET edit_undo=? WHERE id=?', (json.dumps(undo), pid))
        history = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]

        database.init_schema()
        assert [tuple(row) for row in conn.execute(f'SELECT {columns} FROM playlist_items ORDER BY position')] == before
        assert not ({'youtube_source_id', 'source_policy'} &
                    {row[1] for row in conn.execute('PRAGMA table_info(playlist_items)')})
        saved = database.playlists.device_playlist(pid)
        assert saved['title'] == 'Saved playlist'
        assert database.playlists.repository.edit_device_playlist(pid, saved['content_hash'], 'undo', now=2)
        restored = database.playlists.device_playlist(pid)
        assert restored['title'] == 'Previous name'
        assert [row['id'] for row in restored['entries']] == [before[1][0], before[0][0]]
        assert [row['recording_id'] for row in restored['entries']] == [recording, recording]
        assert [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')][:253] == history
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        database.init_schema()
