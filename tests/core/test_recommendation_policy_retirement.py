"""Policy retirement keeps served facts without historical policy links."""
from yt_playlist.core import sqlite as sqlite3
from yt_playlist.core import destination_schema
from yt_playlist.repos.rec_ledger import _impression


def test_current_served_impression_schema_records_facts_without_policy_identity():
    conn = sqlite3.connect(':memory:')
    conn.execute('PRAGMA foreign_keys=ON')
    for statement in destination_schema.statements():
        conn.execute(statement)
    conn.execute('''INSERT INTO rec_served_impressions
        (request_id,surface,lane,identity_key,rank,score,policy_kind,served_at,
         ranker,video_id,artist,genre,diagnostic_expired)
        VALUES ('request','home','explore','song',2,0.7,'live',100.,
                'lane','video','Artist','house',1)''')
    assert conn.execute("SELECT 1 FROM sqlite_schema WHERE name='ix_rec_served_key_at'").fetchone()
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    conn.row_factory = sqlite3.Row
    reported = _impression(conn.execute('SELECT * FROM rec_served_impressions').fetchone())
    assert reported['identity_key'] == 'song'
    assert 'model_version' not in reported


