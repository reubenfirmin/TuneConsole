"""Policy retirement keeps served facts without historical policy links."""
from contextlib import closing
from dataclasses import replace
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.core import destination_schema
from yt_playlist.core.migrations import (
    MigrationError, migrate, recommendation_policy_retirement, regular, schema_bootstrap,
)
from yt_playlist.core.migrations import retire_policy_archive_indexes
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
    before = conn.execute('''SELECT id,request_id,surface,lane,identity_key,rank,score,
        policy_kind,served_at,ranker,video_id,artist,genre,diagnostic_expired
        FROM rec_served_impressions''').fetchall()
    conn.execute("UPDATE sqlite_sequence SET seq=100 WHERE name='rec_served_impressions'")

    recommendation_policy_retirement.validate(conn)
    retire_policy_archive_indexes.validate(conn)

    assert conn.execute('''SELECT id,request_id,surface,lane,identity_key,rank,score,
        policy_kind,served_at,ranker,video_id,artist,genre,diagnostic_expired
        FROM rec_served_impressions''').fetchall() == before
    assert conn.execute("SELECT 1 FROM sqlite_schema WHERE name='ix_rec_served_key_at'").fetchone()
    assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name='rec_served_impressions'").fetchone()[0] == 100
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    conn.row_factory = sqlite3.Row
    reported = _impression(conn.execute('SELECT * FROM rec_served_impressions').fetchone())
    assert reported['identity_key'] == 'song'
    assert 'model_version' not in reported


@pytest.fixture
def before_policy_retirement(monkeypatch):
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN')
        schema_bootstrap.install_release(conn, 1.)
        conn.commit()
        with monkeypatch.context() as predecessor:
            predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:250])
            migrate(conn)
        yield conn


def test_retirement_checks_integrity_once_and_restarts_do_not_scan(before_policy_retirement, monkeypatch):
    conn = before_policy_retirement
    statements = []
    conn.set_trace_callback(statements.append)
    # Isolate this retirement's scan from later migrations' independent checks.
    with monkeypatch.context() as retirement:
        retirement.setattr(regular, 'CHANGES', regular.CHANGES[:251])
        migrate(conn)
    assert [sql for sql in statements if sql.lower() == 'pragma foreign_key_check'] == [
        'PRAGMA foreign_key_check']
    migrate(conn)
    history = conn.execute('SELECT * FROM schema_changes ORDER BY version').fetchall()

    def forbid_scan(action, first, second, database, source):
        if action == sqlite3.SQLITE_PRAGMA and first.lower() == 'foreign_key_check':
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(forbid_scan)
    try:
        migrate(conn)
        migrate(conn)
        assert conn.execute('SELECT * FROM schema_changes ORDER BY version').fetchall() == history
    finally:
        conn.set_authorizer(None)


def test_invalid_retirement_result_rolls_back_without_marking_applied(before_policy_retirement, monkeypatch):
    conn = before_policy_retirement
    retirement = regular.CHANGES[250]

    def corrupt_conversion(conn, context):
        conn.execute('PRAGMA defer_foreign_keys=ON')
        conn.execute("INSERT INTO track_sources(video_id,recording_id) VALUES ('dangling',999999)")
        retirement.apply(conn, context)

    monkeypatch.setattr(regular, 'CHANGES', regular.CHANGES[:250] + (
        replace(retirement, apply=corrupt_conversion),) + regular.CHANGES[251:])
    history = conn.execute('SELECT * FROM schema_changes ORDER BY version').fetchall()
    with pytest.raises(MigrationError, match='policy retirement has an invalid foreign key'):
        migrate(conn)
    assert conn.execute('SELECT * FROM schema_changes ORDER BY version').fetchall() == history
    assert conn.execute("SELECT 1 FROM sqlite_schema WHERE name='recommendation_policies'").fetchone()
    assert not conn.execute("SELECT 1 FROM track_sources WHERE video_id='dangling'").fetchone()

    monkeypatch.setattr(regular, 'CHANGES', regular.CHANGES[:250] + (retirement,) + regular.CHANGES[251:])
    migrate(conn)
    assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == len(regular.CHANGES)


def test_archive_index_cleanup_upgrades_completed_retirement(before_policy_retirement, monkeypatch):
    conn = before_policy_retirement
    with monkeypatch.context() as predecessor:
        predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:268])
        migrate(conn)
    assert conn.execute("SELECT 1 FROM sqlite_schema WHERE name='ix_archived_policy_file'").fetchone()
    history = conn.execute('SELECT * FROM schema_changes ORDER BY version').fetchall()

    migrate(conn)

    retire_policy_archive_indexes.validate(conn)
    assert conn.execute('SELECT * FROM schema_changes ORDER BY version LIMIT 268').fetchall() == history
    assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='ix_archived_policy_file'").fetchone()
    applied = conn.execute('SELECT * FROM schema_changes ORDER BY version').fetchall()
    migrate(conn)
    assert conn.execute('SELECT * FROM schema_changes ORDER BY version').fetchall() == applied


@pytest.mark.parametrize('index_name', ['ix_archived_policy_file', 'unexpected_archive_index'])
def test_archive_index_validation_rejects_retired_settings_indexes(index_name):
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.execute('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)')
        conn.execute(f'''CREATE INDEX {index_name} ON settings(value)
            WHERE key GLOB 'recommendation_policy_archive:*' ''')
        with pytest.raises(MigrationError, match='archive indexes remain'):
            retire_policy_archive_indexes.validate(conn)
