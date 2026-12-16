"""An attribution-only upgrade preserves the existing Discovery source ledger."""
from contextlib import closing
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.core.migrations import migrate, regular, schema_bootstrap


@pytest.mark.parametrize('predecessor', (266, 267))
def test_existing_discovery_origins_upgrade_in_place(monkeypatch, predecessor):
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        schema_bootstrap.install_release(conn, 1.)
        conn.commit()
        with monkeypatch.context() as old:
            old.setattr(regular, 'CHANGES', regular.CHANGES[:predecessor])
            migrate(conn)
        conn.execute("INSERT INTO accounts(id,label,is_master) VALUES (1,'Main',1)")
        conn.execute("INSERT INTO artists(id,name,provisional) VALUES (1,'Existing Artist',1)")
        conn.execute("INSERT INTO discovery_origins(id,kind,resolution_status) VALUES (71,'discovery','resolved')")
        conn.execute('INSERT INTO discovery_artist_sources VALUES (1,71,9.5)')
        conn.execute("INSERT INTO takeout_imports(id,account_id,fingerprint,imported_at,unparsed_dates) "
                     "VALUES (21,1,'old-import',10,0)")
        conn.commit()
        surviving = ('id,kind,account_id,album_id,seed_video_id,genre_key,artist_id,'
                     'import_key,legacy_source_key,resolution_status,resolution_reason')
        before = [tuple(r) for r in conn.execute(f'SELECT {surviving} FROM discovery_origins')]
        root = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name='discovery_origins'").fetchone()[0]

        migrate(conn)
        migrate(conn)
        assert [tuple(r) for r in conn.execute(f'SELECT {surviving} FROM discovery_origins')] == before
        assert conn.execute("SELECT rootpage FROM sqlite_schema WHERE name='discovery_origins'").fetchone()[0] == root
        assert tuple(conn.execute('SELECT * FROM discovery_artist_sources').fetchone()) == (1, 71, 9.5)
        assert conn.execute('SELECT takeout_import_id FROM discovery_origins WHERE id=71').fetchone()[0] is None
        with conn:
            conn.execute("INSERT INTO discovery_origins(kind,resolution_status,takeout_import_id) "
                         "VALUES ('takeout_export','resolved',21)")
        invalid = [
            "INSERT INTO discovery_origins(kind,resolution_status) VALUES ('takeout_export','resolved')",
            "INSERT INTO discovery_origins(kind,resolution_status,takeout_import_id) VALUES ('discovery','resolved',21)",
            "INSERT INTO discovery_origins(kind,resolution_status,takeout_import_id) VALUES ('takeout_export','resolved',999)",
            "INSERT INTO discovery_origins(kind,resolution_status,takeout_import_id) VALUES ('takeout_export','resolved',21)",
        ]
        for sql in invalid:
            with pytest.raises(sqlite3.IntegrityError), conn:
                conn.execute(sql)
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
