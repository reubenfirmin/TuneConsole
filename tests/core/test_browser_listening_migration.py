from contextlib import closing
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.core.migrations import migrate, regular, schema_bootstrap


def test_existing_exact_ledger_upgrades_in_place_without_fabricating_duration(monkeypatch):
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        schema_bootstrap.install_release(conn, 1.)
        conn.commit()
        with monkeypatch.context() as old:
            old.setattr(regular, 'CHANGES', regular.CHANGES[:263])
            migrate(conn)
        conn.execute("INSERT INTO accounts(id,label,is_master) VALUES (1,'Main',1)")
        conn.execute("INSERT INTO play_events(id,account_id,unresolved_subject_key,video_id,played_at) "
                     "VALUES (71,1,'song|artist','video',100)")
        conn.commit()
        root = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name='play_events'").fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute('UPDATE play_events SET audible_s=2 WHERE id=71')
        conn.rollback()

        migrate(conn)
        migrate(conn)
        assert conn.execute("SELECT rootpage FROM sqlite_schema WHERE name='play_events'").fetchone()[0] == root
        row = conn.execute('SELECT id,played_at,audible_s,browser_listen_id FROM play_events').fetchone()
        assert tuple(row) == (71, 100, None, None)
        with conn:
            conn.execute("UPDATE play_events SET audible_s=2,browser_listen_id='native',browser_audible_s=2 WHERE id=71")
        assert conn.execute('SELECT audible_s FROM play_events').fetchone()[0] == 2
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        # Allowing account-owned duration must not weaken local event ownership.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO play_events(account_id,unresolved_subject_key,played_at,audible_s) "
                         "VALUES (NULL,'local',200,2)")
