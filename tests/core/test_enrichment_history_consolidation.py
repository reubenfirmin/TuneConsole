"""The history conversion preserves dates and eliminates duplicate storage."""
from importlib import import_module
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.core import destination_schema
from yt_playlist.core.migrations import enrichment_history_consolidation as migration
from yt_playlist.core.migrations import regular


@pytest.fixture
def installed(tmp_path):
    with sqlite3.connect(tmp_path / 'installed.db') as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN')
        statements = tuple(destination_schema.statements())
        for change in reversed(regular.CHANGES[371:]):
            predecessor = getattr(import_module(change.apply.__module__), 'predecessor', None)
            if predecessor is not None:
                statements = predecessor(statements)
        for sql in statements:
            name = next((name for name in ('recordings', 'catalog_tracks')
                         if sql.startswith(f'CREATE TABLE {name} ') or sql.startswith(f'CREATE VIEW {name} ')), None)
            conn.execute(migration.predecessor_sql(name, sql))
        yield conn


@pytest.mark.parametrize('first,last,existing,dates', [
    (10, 20, [], [10, 20]),
    (10, 10, [], [10]),
    (None, None, [], []),
    (10, None, [], [10]),
    (None, 20, [], [20]),
    (10, 30, [['actual', 30, 1]], [10, 30]),
    (10, 30, [['initial', 10, 0], ['actual', 30, 1]], [10, 30]),
    (10, 30, [['second', 20, 1], ['actual', 30, 1]], [10, 20, 30]),
])
def test_dates_are_migrated_once_and_existing_runs_survive(installed, first, last, existing, dates):
    conn = installed
    conn.execute('INSERT INTO recordings(identity_key,first_enriched_at,last_enriched_at,enrichment_run_history) '
                 'VALUES (?,?,?,?)', ('song', first, last, json.dumps(existing)))
    conn.execute("INSERT INTO track_sources(recording_id,video_id,source_type) VALUES (1,'video','youtube')")
    conn.commit()
    with conn:
        migration.install(conn, None)
        migration.validate(conn)
    history = json.loads(conn.execute('SELECT enrichment_run_history FROM recordings').fetchone()[0])
    assert [event[1] for event in history] == dates
    assert all(event in history for event in existing)
    assert len(dates) == len(set(dates))
    assert not {'first_enriched_at', 'last_enriched_at'} & {
        row[1] for row in conn.execute('PRAGMA table_xinfo(recordings)')}
    assert conn.execute('SELECT first_enriched_at,last_enriched_at FROM catalog_tracks').fetchone() == (
        dates[0] if dates else None, dates[-1] if dates else None)
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def test_interrupted_conversion_rolls_back_data_and_columns(installed):
    conn = installed
    conn.execute("INSERT INTO recordings(identity_key,first_enriched_at,last_enriched_at) VALUES ('song',10,20)")
    conn.execute("CREATE TRIGGER reject_history BEFORE UPDATE OF enrichment_run_history ON recordings "
                 "BEGIN SELECT RAISE(ABORT,'interrupted conversion'); END")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match='interrupted conversion'), conn:
        migration.install(conn, None)
    assert conn.execute('SELECT first_enriched_at,last_enriched_at,enrichment_run_history FROM recordings').fetchone() == (10, 20, '[]')
    conn.execute('DROP TRIGGER reject_history')
    with conn:
        migration.install(conn, None)
    migration.validate(conn)
