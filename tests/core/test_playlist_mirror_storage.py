"""Existing C260 playlists must remain readable throughout the mirror upgrade."""

import json
from contextlib import closing

from tests.genre_catalog_support import bound_catalog
from tests.core.predecessor_catalog import seed_entry
from yt_playlist.core.migrations import regular, schema_bootstrap
from yt_playlist.composition.store import Store
from yt_playlist.repos.playlist_scopes import ensure


def test_c260_upgrade_preserves_account_and_historical_entries(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'installed.db')
    with closing(store.conn) as conn:
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1.)
        with monkeypatch.context() as previous:
            previous.setattr(regular, 'CHANGES', regular.CHANGES[:260])
            store.init_schema()

        # These are the installed C260 triggers, independent of reconstruction
        # from the current schema. Extra parentheses in current.json previously
        # made this valid predecessor fail admission before C262 could run.
        with conn.atomic():
            for suffix, event in (('insert', 'INSERT'),
                                  ('update', 'UPDATE OF playlist_id,recording_id')):
                name = f'playlist_items_active_owner_{suffix}'
                conn.execute(f'DROP TRIGGER {name}')
                conn.execute(
                    f'CREATE TRIGGER {name} BEFORE {event} ON playlist_items '
                    'WHEN NOT EXISTS(SELECT 1 FROM playlists p WHERE p.id=NEW.playlist_id '
                    'AND p.is_current=1 AND (p.account_id IS NULL)=(NEW.recording_id IS NOT NULL)) '
                    "BEGIN SELECT RAISE(ABORT,'Playlist entry does not have an active owner'); END")

        account = store.accounts.upsert_account('me', None, True)
        source = seed_entry(conn, 'video', 'Song', 'Artist', duration_s=180)
        playlists = {}
        with conn.atomic():
            for provider in ('LM', 'SE', 'shared', 'history'):
                scope = ensure(conn, provider, account)
                pid = conn.execute(
                    'INSERT INTO playlists(account_id,playlist_scope_id,title,track_count,content_hash,'
                    'first_seen,last_seen,last_changed) VALUES (?,?,?,2,?,1,1,1) RETURNING id',
                    (account, scope, provider, 'same')).fetchone()[0]
                # Write the predecessor layout directly; current repositories
                # already require columns added by C262.
                conn.executemany('INSERT INTO playlist_items(playlist_id,position,track_source_id) VALUES (?,?,?)',
                                 [(pid, 0, source), (pid, 1, source)])
                playlists[provider] = pid
            conn.execute('DELETE FROM playlist_items WHERE playlist_id=?', (playlists['history'],))
            conn.execute('UPDATE playlists SET is_current=0 WHERE id=?', (playlists['history'],))
        columns = 'id,playlist_id,position,track_source_id'
        before = [tuple(row) for row in conn.execute(f'SELECT {columns} FROM playlist_items ORDER BY id')]
        history = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]

        store.init_schema()
        assert [tuple(row) for row in conn.execute(f'SELECT {columns} FROM playlist_items ORDER BY id')] == before
        assert [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')][:260] == history
        recording = conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (source,)).fetchone()[0]
        for provider, pid in playlists.items():
            references = [row[0] for row in conn.execute(
                'SELECT recording_id FROM playlist_items WHERE playlist_id=? ORDER BY position', (pid,))]
            expected = [] if provider == 'history' else (
                [recording, recording] if provider == 'shared' else [None, None])
            assert references == expected
        assert conn.execute('SELECT is_current FROM playlists WHERE id=?',
                            (playlists['history'],)).fetchone()[0] == 0
        baseline = store.youtube.mirror_state(playlists['shared'])['mirror_baseline']
        assert [item['local_id'] for item in baseline['items']] == [
            row[0] for row in before if row[1] == playlists['shared']]
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        store.init_schema()


def test_extension_upgrade_removes_only_append_receipts(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'installed.db')
    with closing(store.conn) as conn:
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1.)
        with monkeypatch.context() as previous:
            previous.setattr(regular, 'CHANGES', regular.CHANGES[:282])
            store.init_schema()
        account = store.accounts.upsert_account('main', None, True)
        source = seed_entry(conn, 'accepted-video', 'Accepted song', 'Artist', available=True)
        recording = store.tracks.catalog_subject(source)['recording_id']
        playlist = store.playlists.create_device_playlist('Saved', [(source, recording, None)], account_id=account)
        local_revision = conn.execute('SELECT local_revision FROM playlists WHERE id=?', (playlist,)).fetchone()[0]
        attempt = {'kind': 'update', 'marker': 'existing', 'local_revision': local_revision,
                   'videos': ['accepted-video'], 'appended': {'accepted-video': 1}, 'started_at': 1}
        with conn.atomic():
            conn.execute('UPDATE playlists SET mirror_attempt=? WHERE id=?', (json.dumps(attempt), playlist))
        before = store.playlists.device_playlist(playlist)
        history = [tuple(row) for row in store.conn.execute('SELECT * FROM schema_changes ORDER BY version')]
        store.init_schema()
        expected = {key: value for key, value in attempt.items() if key != 'appended'}
        assert store.youtube.mirror_state(playlist)['mirror_attempt'] == expected
        assert store.playlists.device_playlist(playlist) == before
        assert [tuple(row) for row in store.conn.execute('SELECT * FROM schema_changes ORDER BY version')][:282] == history
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
