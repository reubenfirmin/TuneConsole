"""Upgrade coverage for C386 (retire_playlist_item_source_choices)."""
import json
from contextlib import closing

from tests.core.predecessor_catalog import seed_entry
from tests.genre_catalog_support import bound_catalog
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import regular, schema_bootstrap, schema_definition
from yt_playlist.repos import playlist_undo
from yt_playlist.repos.playlist_scopes import ensure


def test_c386_drops_source_choice_columns_and_trims_playlist_undo_entries(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'installed.db')
    with closing(store.conn) as conn:
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1.)
        with monkeypatch.context() as previous:
            previous.setattr(regular, 'CHANGES', regular.CHANGES[:385])
            store.init_schema()

        account = store.accounts.upsert_account('me', None, True)
        source = seed_entry(conn, 'video', 'Song', 'Artist', duration_s=180)
        recording = conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (source,)).fetchone()[0]
        with conn.atomic():
            scope = '@playlist:c386-test'
            conn.execute("INSERT INTO playlist_scopes(id,kind) VALUES (?,'app')", (scope,))
            pid = conn.execute(
                'INSERT INTO playlists(account_id,playlist_scope_id,title,track_count,'
                'local_revision,first_seen,last_seen,last_changed) VALUES (?,?,?,1,?,1,1,1) RETURNING id',
                (None, scope, 'Saved', 'rev-1'),
            ).fetchone()[0]
            item_id = conn.execute(
                'INSERT INTO playlist_items(playlist_id,position,track_source_id,recording_id,'
                'recording_reference,playback_source_policy,source_pin_id) '
                'VALUES (?,0,?,?,?, ?,?) RETURNING id',
                (pid, source, recording, 'ref:0', 'local', source),
            ).fetchone()[0]
            playlist_undo.save(
                conn,
                pid,
                json.dumps({
                    'title': 'Before edit',
                    'entries': [[item_id, source, recording, 'ref:0', 'local', source]],
                }),
            )

        store.init_schema()

        columns = {row[1] for row in conn.execute('PRAGMA table_info(playlist_items)')}
        assert 'playback_source_policy' not in columns
        assert 'source_pin_id' not in columns
        assert [tuple(row) for row in conn.execute(
            'SELECT id,playlist_id,position,track_source_id,recording_id,recording_reference '
            'FROM playlist_items WHERE playlist_id=?',
            (pid,),
        ).fetchall()] == [(item_id, pid, 0, source, recording, 'ref:0')]
        assert playlist_undo.read(conn, pid) == {
            'title': 'Before edit',
            'entries': [[item_id, source, recording, 'ref:0']],
        }
        assert store.playlists.edit_device_playlist(pid, 'rev-1', 'undo', now=2)
        assert store.playlists.get_playlist(pid).title == 'Before edit'
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        regular.validate(conn)
        schema_definition.validate(conn)
