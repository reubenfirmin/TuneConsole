"""Conversion of historical inline diagnostics and unowned radio IDs."""
from contextlib import closing
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import MigrationError, migrate, regular, schema_bootstrap
from yt_playlist.repos import radio_provenance, served_facts
from yt_playlist.repos.served_files import ServedFiles


def test_interrupted_provenance_conversion_retries_without_losing_diagnostics(tmp_path, monkeypatch):
    with closing(sqlite3.connect(tmp_path / 'state.db')) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN')
        schema_bootstrap.install_release(conn, 1.)
        conn.commit()
        with monkeypatch.context() as predecessor:
            predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:303])
            migrate(conn)
        trace = {'candidate': {'video_id': 'v', 'coverage': {'audio': True}},
                 'propensity': .2, 'detail': ['opaque', 4]}
        with conn:
            conn.execute("""INSERT INTO rec_served_impressions
                (request_id,surface,lane,identity_key,rank,served_at,provenance)
                VALUES ('request','home','lane','v',0,100,?)""", (json.dumps(trace),))
            conn.execute("INSERT INTO settings VALUES ('radio_unresolved_playlist_ids', ?)",
                         (json.dumps(['one', 'one', 'LM']),))
        with monkeypatch.context() as interruption:
            interruption.setattr(ServedFiles, 'diagnostic', lambda *args: None)
            with pytest.raises(MigrationError, match='Incomplete served impression'):
                migrate(conn)
        assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == 303
        assert not radio_provenance.ids(conn)
        migrate(conn)
        migrate(conn)
        row = conn.execute('SELECT * FROM rec_served_impressions').fetchone()
        assert 'provenance' not in row.keys()
        assert row['policy_kind'] == 'live' and row['video_id'] == 'v' and row['audio_covered']
        assert served_facts.diagnostic(conn, row) == trace
        assert radio_provenance.ids(conn) == ['LM', 'one']
        assert not conn.execute("SELECT 1 FROM settings WHERE key='radio_unresolved_playlist_ids'").fetchone()
        before = dict(row)
    store = Store.open_current(tmp_path / 'state.db')
    with closing(store.conn) as conn:
        store.rec_ledger.record_served_impressions('request', 'home',
            [{'identity_key': 'different', 'video_id': 'different', 'rank': 0, 'score': .9}], 200)
        assert dict(conn.execute('SELECT * FROM rec_served_impressions').fetchone()) == before
