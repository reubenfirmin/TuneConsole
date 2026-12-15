"""The retired refresh marker is removed without losing queued Vibe work."""
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core.migrations import migrate, regular, schema_bootstrap


def test_retired_vibe_marker_migrates_existing_queue(tmp_path, monkeypatch):
    database = tmp_path / 'vibe-storage.db'
    with sqlite3.connect(database) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN')
            schema_bootstrap.install_release(conn, 1)
        with monkeypatch.context() as predecessor:
            predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:245])
            migrate(conn)
        conn.execute("UPDATE rec_vibe_pending SET evidence_revision=19,rebuild_policy='older-stamp' "
                     'WHERE position=0')
        conn.execute("INSERT INTO rec_vibe_pending(group_key,revision,cursor) "
                     "VALUES ('[\"artist\",\"saved\",null]',3,'recording-7')")
        conn.commit()

        with monkeypatch.context() as score_cutover:
            score_cutover.setattr(regular, 'CHANGES', regular.CHANGES[:246])
            migrate(conn)
        assert 'rebuild_policy' not in {row[1] for row in conn.execute('PRAGMA table_info(rec_vibe_pending)')}
        assert conn.execute('SELECT evidence_revision FROM rec_vibe_pending WHERE position=0').fetchone()[0] == 19
        assert conn.execute("SELECT revision,cursor FROM rec_vibe_pending WHERE group_key='[\"artist\",\"saved\",null]'").fetchone() == (3, 'recording-7')
        assert 'ROW_NUMBER() OVER' in conn.execute(
            "SELECT sql FROM sqlite_schema WHERE name='served_vibe_fits'").fetchone()[0]
        migrate(conn)
        assert conn.execute("SELECT 1 FROM rec_vibe_pending WHERE group_key='[\"artist\",\"saved\",null]'").fetchone() is None
        assert conn.execute('PRAGMA foreign_key_check').fetchone() is None
        assert conn.execute("SELECT 1 FROM sqlite_schema WHERE type='view' AND name='served_vibe_fits'").fetchone() is not None
        regular.validate(conn)
