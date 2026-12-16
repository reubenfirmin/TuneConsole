"""Upgrade and exercise Library writers on a private actual-library snapshot."""
from contextlib import closing
import json
from yt_playlist.core import sqlite as sqlite3
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import remove_library_update_triggers as upgrade
from yt_playlist.repos import recording_library, track_sources


def _flags(conn):
    return [tuple(row) for row in conn.execute(
        'SELECT id,has_saved_source,has_eligible_listen,in_collection_album FROM recordings ORDER BY id')]


def _check_evidence(conn):
    saved = {row[0] for row in conn.execute('SELECT DISTINCT recording_id FROM track_sources WHERE library_origin IS NOT NULL')}
    listened = {row[0] for row in conn.execute('SELECT DISTINCT recording_id FROM eligible_listening_evidence WHERE recording_id IS NOT NULL')}
    collection = {row[0] for row in conn.execute('''
        SELECT DISTINCT o.recording_id FROM album_track_occurrences o JOIN albums a ON a.current_tracklist_id=o.tracklist_id
        WHERE o.recording_id IS NOT NULL AND (
          EXISTS(SELECT 1 FROM saved_album_memberships m WHERE m.album_id=a.id)
          OR EXISTS(SELECT 1 FROM album_tracks t JOIN playlist_tracks p ON p.track_id=t.entry_id WHERE t.album_id=a.id))''')}
    mismatches = [(rid, (a, b, c), (rid in saved, rid in listened, rid in collection))
                  for rid, a, b, c in _flags(conn)
                  if (a, b, c) != (rid in saved, rid in listened, rid in collection)]
    assert not mismatches, mismatches[:20]
    return {'saved': len(saved), 'listened': len(listened), 'collection': len(collection)}


def test_actual_library_upgrade_writers_and_bulk_cost(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    with closing(sqlite3.connect(path)) as conn:
        before_flags = _flags(conn)
        history = conn.execute('SELECT * FROM schema_changes ORDER BY version').fetchall()
        triggers = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        counts = {table: conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                  for table in ('recordings', 'track_sources', 'play_events', 'listening_observations', 'playlist_items')}
        pending = conn.execute('SELECT identity_key,revision FROM content_refreshes ORDER BY position,identity_key').fetchall()
    store = Store(path)
    try:
        store.init_schema()
        conn = store.conn
        upgrade.validate(conn)
        assert _flags(conn) == before_flags
        assert [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')][:len(history)] == history
        assert [tuple(row) for row in conn.execute('SELECT identity_key,revision FROM content_refreshes ORDER BY position,identity_key')] == pending
        assert {table: conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in counts} == counts
        report['evidence'] = _check_evidence(conn)
        report['triggers'] = {'before': triggers, 'after': conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]}
        entries = [row[0] for row in conn.execute(
            "SELECT id FROM track_sources WHERE video_id IS NOT NULL AND library_origin IS NOT NULL ORDER BY id LIMIT 500")]
        assert entries
        timings = {}
        for implicit in (True, False):
            # Both trials start from exactly the same DB state. Include flag
            # publication and preparation enqueueing in the replacement cost.
            conn.execute('SAVEPOINT measure_library_batch')
            try:
                conn.executemany('UPDATE track_sources SET library_origin=NULL,library_added_at=NULL WHERE id=?',
                                 ((entry,) for entry in entries))
                recording_library.refresh(conn, recording_library.affected(conn, entries=entries))
                if implicit:
                    for sql in upgrade.predecessor(()):
                        conn.execute(sql)
                started = time.perf_counter()
                if implicit:
                    conn.executemany("UPDATE track_sources SET library_origin='benchmark',library_added_at=1 WHERE id=?",
                                     ((entry,) for entry in entries))
                else:
                    track_sources.save_to_library(conn, entries, 1, origin='benchmark')
                timings['triggers_s' if implicit else 'repository_s'] = time.perf_counter() - started
                _check_evidence(conn)
                expected = recording_library.affected(conn, entries=entries)
                assert expected <= {row[0] for row in conn.execute(recording_library.RECORDINGS_SQL)}
            finally:
                conn.execute('ROLLBACK TO measure_library_batch')
                conn.execute('RELEASE measure_library_batch')
        assert _flags(conn) == before_flags
        account = store.accounts.upsert_account('trigger-removal rehearsal', None, False)
        subjects = [tuple(row) for row in conn.execute('''
            SELECT r.identity_key,r.id,min(s.id) FROM recordings r JOIN track_sources s ON s.recording_id=r.id
            WHERE r.redirect_recording_id IS NULL GROUP BY r.id ORDER BY r.id LIMIT 500''')]
        albums = [row[0] for row in conn.execute(
            'SELECT id FROM albums WHERE current_tracklist_id IS NOT NULL ORDER BY id LIMIT 200')]
        workflow_timings = {}
        for implicit in (True, False):
            try:
                if implicit:
                    for sql in upgrade.predecessor(()):
                        conn.execute(sql)
                with monkeypatch.context() as trial:
                    if implicit:
                        # Keep writer lookups/capture identical to isolate the
                        # cost of implicit versus explicit publication.
                        trial.setattr(recording_library, 'refresh', lambda *_args, **_kwargs: None)
                    elapsed = {}

                    def measure(name, operation):
                        started = time.perf_counter()
                        result = operation()
                        elapsed[name] = time.perf_counter() - started
                        _check_evidence(conn)
                        return result

                    measure('history_events_500', lambda: store.history.import_listening_events(account,
                        [(key, None, 1765300000) for key, _rid, _entry in subjects],
                        source='takeout', source_timezone='UTC'))
                    measure('history_days_500', lambda: store.history.repository.record_days(account, 1,
                        [(key, key, rid, '2026-12-10', '2026-12-10', 'independent')
                         for key, rid, _entry in subjects], 'UTC'))
                    playlist = measure('playlist_500', lambda: store.playlists.repository.create_device_playlist(
                        'Trigger rehearsal', [(entry, None, None) for _key, _rid, entry in subjects], account_id=account))
                    measure('playlist_replace_250', lambda: store.playlists.repository.replace_device_playlist(
                        playlist, [(None, entry, None, None) for _key, _rid, entry in subjects[250:]]))

                    def replace_albums(ids):
                        repository = store.collection.repository
                        with repository.membership_transaction():
                            previous = repository.delete_album_memberships(account)
                            for album in ids:
                                repository.save_album_membership(album, account)
                            repository.refresh_library(ids, previous)

                    measure('saved_albums_100', lambda: replace_albums(albums[:100]))
                    measure('saved_albums_replace_100', lambda: replace_albums(albums[100:]))
                    measure('playlist_remove', lambda: store.playlists.repository.remove_playlist(playlist))
                    measure('saved_albums_remove', lambda: replace_albums([]))
                    store.history.remove_listening_source('takeout', account)
                    store.history.repository.reset_play_history(account)
                    _check_evidence(conn)
                    workflow_timings['triggers_s' if implicit else 'repository_s'] = elapsed
            finally:
                if implicit:
                    with conn.atomic():
                        upgrade.install(conn, None)
            assert _flags(conn) == before_flags
        assert _flags(conn) == before_flags
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        report.update(source_batch=len(entries), timings=timings, workflow_timings=workflow_timings,
                      workflow_comparison='committed writers with identical capture/lookups; evidence removed between trials',
                      history_preserved=True, queue_preserved=True,
                      rollback='passed', schema=conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0])
        report_file('/tmp/library-trigger-removal-actual.json').write_text(json.dumps(report, indent=2))
        print(json.dumps(report, indent=2))
    finally:
        store.conn.close()
