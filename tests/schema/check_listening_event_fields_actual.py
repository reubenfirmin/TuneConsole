"""Verify the complete listening cutover against a private installed-library snapshot."""
from contextlib import closing
import hashlib
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, listening_event_fields
from yt_playlist.repos import player_event_fields


def digest(conn, query):
    result, count = hashlib.sha256(), 0
    for row in conn.execute(query):
        result.update(json.dumps(tuple(row), separators=(',', ':')).encode())
        result.update(b'\n')
        count += 1
    return {'rows': count, 'sha256': result.hexdigest()}


def test_populated_listening_event_cutover_and_restart(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    predecessor = Store(path)
    try:
        boundary = next(i for i, change in enumerate(regular.CHANGES)
                        if change.name == listening_event_fields.NAME)
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(predecessor.conn, prepare_change=lambda name, now:
                    predecessor._application.prepare_migration(predecessor, name, now))
    finally:
        predecessor.conn.close()
    queries = {
        'plays': 'SELECT id,account_id,raw_identity_key,recording_id,unresolved_subject_key,video_id,'
                 'played_at,playlist_ytm_id,membership_ref_id,like_status,is_generated,day,'
                 'local_entry_id,local_capture_id,local_recording_reference,local_timezone,audible_s,'
                 'local_completed_at,browser_listen_id,browser_audible_s FROM play_events ORDER BY id',
        'players': 'SELECT id,account_id,kind,video_id,position,duration,playlist_ytm_id,at,rating_action_id,'
                   'taste_axis_id,feedback_direction,feedback_source,session_started_at FROM player_events ORDER BY id',
        'ratings': 'SELECT * FROM confirmed_rating_actions ORDER BY id',
        'evidence': 'SELECT * FROM eligible_listening_evidence ORDER BY evidence_id',
        'sources': 'SELECT event_id,source FROM play_event_sources ORDER BY event_id,source',
    }
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        before = {name: digest(conn, query) for name, query in queries.items()}
        expected = {row['id']: json.loads(row['payload']) for row in conn.execute(
            "SELECT id,payload FROM player_events WHERE payload IS NOT NULL AND kind<>'taste_steering'")}
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        triggers = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
    for restart in range(2):
        store = Store(path)
        try:
            with monkeypatch.context() as target:
                target.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
                store.init_schema()
            listening_event_fields.validate(store.conn)
            assert list(map(tuple, store.conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:len(history)] == history
            after = {name: digest(store.conn, query) for name, query in queries.items()}
            assert after == before
            for row in store.conn.execute('SELECT * FROM player_events ORDER BY id'):
                if row['id'] in expected:
                    assert player_event_fields.document(store.conn, row) == expected[row['id']], row['id']
            assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
            assert store.conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == triggers - 4
            report['preserved'] = after
            report['player_documents_compared'] = len(expected)
            report['schema_changes'] = store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0]
            report['triggers_removed'] = 4
        finally:
            store.conn.close()
    report_file('listening-event-fields.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, sort_keys=True))
