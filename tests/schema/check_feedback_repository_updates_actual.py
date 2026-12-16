"""Rehearse the five feedback-trigger cutover on a managed library snapshot."""
from contextlib import closing
import hashlib
import json
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular
from yt_playlist.core.migrations import remove_feedback_write_triggers as upgrade
from yt_playlist.core.rating_feedback import Rating
from yt_playlist.repos import worker_settings
from yt_playlist.repos.content_preparation_state import REFRESH_REVISION


def fingerprint(conn, table):
    digest = hashlib.sha256()
    count = 0
    for row in conn.execute(f'SELECT * FROM {table} ORDER BY 1,2'):
        digest.update(repr(tuple(row)).encode())
        digest.update(b'\n')
        count += 1
    return count, digest.hexdigest()


def test_actual_feedback_upgrade_and_complete_writers(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    store = Store(path)
    with closing(store.conn) as conn:
        with monkeypatch.context() as old:
            old.setattr(regular, 'CHANGES', regular.CHANGES[:310])
            store.init_schema()
        tables = ('rec_feedback', 'item_ratings', 'playlists', 'playlist_scopes', 'recordings', 'track_sources',
                  'play_events', 'listening_observations', 'settings', 'content_refreshes')
        before = {table: fingerprint(conn, table) for table in tables}
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        with monkeypatch.context() as target:
            target.setattr(regular, 'CHANGES', regular.CHANGES[:311])
            migrate(conn)
        remaining = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        assert triggers - remaining == set(upgrade.NAMES)
        assert (len(triggers), len(remaining)) == (306, 301)
        assert {table: fingerprint(conn, table) for table in tables} == before
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:-1] == history
        report['preserved'] = before
        report['trigger_count'] = {'before': len(triggers), 'after': len(remaining)}
        store.init_schema()
        rows = conn.execute('SELECT id,identity_key FROM recordings WHERE redirect_recording_id IS NULL '
                            'ORDER BY id LIMIT 500').fetchall()
        assert len(rows) == 500
        costs = {}
        for implicit in (True, False):
            if implicit:
                with conn.atomic():
                    for sql in upgrade.predecessor(()):
                        conn.execute(sql)
            surface = '2249-old-bulk' if implicit else '2249-explicit-bulk'
            inserted = [(surface, row['identity_key'], 'like', 'sync', None, 10.) for row in rows]
            revision = worker_settings.number(conn, REFRESH_REVISION)
            writes = conn.total_changes
            started = time.perf_counter()
            try:
                if implicit:
                    # Exact old complete rating publication: its empty delete
                    # and provenance batches do nothing, then one committed
                    # executemany inserts rows without the trigger-owned subject.
                    with conn.atomic():
                        conn.executemany('INSERT INTO rec_feedback(surface,item_key,kind,reason,scope,until,created_at) '
                                         "VALUES (?,?,?,?,'',?,?)", inserted)
                else:
                    store.rec_model.repository.publish_ratings([], [], inserted)
                seconds = time.perf_counter() - started
                requests = worker_settings.number(conn, REFRESH_REVISION) - revision
                assert requests == (1000 if implicit else 1)
                assert conn.execute('SELECT count(*) FROM rec_feedback WHERE surface=? '
                    "AND recording_id IS NOT NULL AND target_type='recording'", (surface,)).fetchone()[0] == 500
                costs['implicit' if implicit else 'explicit'] = dict(seconds=seconds, rows=500,
                    refresh_requests=requests, changed_rows=conn.total_changes - writes)
            finally:
                if implicit:
                    with conn.atomic():
                        for name in upgrade.NAMES:
                            conn.execute(f'DROP TRIGGER "{name}"')
        key = rows[0]['identity_key']
        before_revision = worker_settings.number(conn, REFRESH_REVISION)
        store.rec_model.record_feedback('2249-expiry', key, 'not_now', until=30., now=10.)
        assert worker_settings.number(conn, REFRESH_REVISION) == before_revision + 1
        store.rec_model.record_feedback('2249-expiry', key, 'not_now', until=30., now=10.)
        assert worker_settings.number(conn, REFRESH_REVISION) == before_revision + 1
        assert key in store.rec_model.suppressed_keys('2249-expiry', now=20.)
        assert key not in store.rec_model.suppressed_keys('2249-expiry', now=31.)
        saved = list(map(tuple, conn.execute('SELECT * FROM rec_feedback ORDER BY surface,item_key,scope')))
        with pytest.raises(RuntimeError, match='abort'), conn.atomic():
            store.rec_model.apply_rating_feedback({key: Rating('DISLIKE', 20.)}, dislike_seconds=50.)
            raise RuntimeError('abort')
        assert worker_settings.number(conn, REFRESH_REVISION) == before_revision + 1
        assert list(map(tuple, conn.execute('SELECT * FROM rec_feedback ORDER BY surface,item_key,scope'))) == saved
        report['bulk_writer_costs'] = costs
        report['noops_expiry_and_rollback'] = True
        store.init_schema()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        report['restart_and_foreign_keys'] = True
        report_file('feedback-repository-updates-actual.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, sort_keys=True))
