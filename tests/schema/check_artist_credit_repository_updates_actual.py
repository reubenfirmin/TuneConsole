"""Rehearse the artist-credit cutover and complete writers on a private library."""
from contextlib import closing
import hashlib
import json
import time

import pytest

from tests.core.predecessor_catalog import seed_entry
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.artist_credits import Credit, Member
from yt_playlist.core.migrations import migrate, regular
from yt_playlist.core.migrations import remove_artist_credit_triggers as upgrade
from yt_playlist.repos import artist_credit_storage, worker_settings
from yt_playlist.repos.content_preparation_state import REFRESH_REVISION


def fingerprint(conn, table):
    digest = hashlib.sha256()
    count = 0
    for row in conn.execute(f'SELECT * FROM {table} ORDER BY 1,2'):
        digest.update(repr(tuple(row)).encode())
        digest.update(b'\n')
        count += 1
    return count, digest.hexdigest()


def requests(conn):
    return (worker_settings.number(conn, REFRESH_REVISION), worker_settings.number(conn, 'content_pending_serial'))


def test_actual_credit_upgrade_and_complete_writers(monkeypatch):
    monkeypatch.setattr(regular, 'CHANGES', regular.CHANGES[:312])
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    store = Store(path)
    with closing(store.conn) as conn:
        with monkeypatch.context() as old:
            old.setattr(regular, 'CHANGES', regular.CHANGES[:311])
            store.init_schema()
        tables = ('entry_artists', 'artist_credits', 'artist_credit_observations', 'artists',
                  'recording_additional_artists', 'recordings', 'track_sources', 'settings', 'content_refreshes')
        before = {table: fingerprint(conn, table) for table in tables}
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        migrate(conn)
        remaining = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        assert triggers - remaining == set(upgrade.NAMES)
        assert (len(triggers), len(remaining)) == (301, 292)
        assert {table: fingerprint(conn, table) for table in tables} == before
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:-1] == history
        report['preserved'] = before
        report['trigger_count'] = {'before': len(triggers), 'after': len(remaining)}

        seed_artist = store.artists.ensure_artist('2249 seed')
        entries = []
        for kind in ('implicit', 'explicit'):
            entry = seed_entry(conn, f'2249-credit-{kind}', f'Credit trial {kind}', '2249 seed')
            store.artists.repository.store_credit(
                entry, Credit('2249 seed', (Member(seed_artist, '2249 seed'),)), 'youtube', 1.)
            entries.append(entry)
        identities = [store.artists.ensure_artist(f'2249 member {i}') for i in range(128)]
        members = tuple(Member(aid, f'2249 member {i}') for i, aid in enumerate(identities))
        costs = {}
        for implicit, entry in zip((True, False), entries):
            value = Credit(f'2249 ordered credit {entry}', members)
            if implicit:
                with conn.atomic():
                    for sql in upgrade.predecessor(()):
                        conn.execute(sql)
            revision = requests(conn)
            writes = conn.total_changes
            steps = 0
            def progress():
                nonlocal steps
                steps += 100
                return 0
            conn.set_progress_handler(progress, 100)
            started = time.perf_counter()
            try:
                if implicit:
                    # The former complete writer interns, captures, projects and
                    # selects evidence in one committed transaction. Triggers
                    # own publication; the replacement adds publish explicitly.
                    with conn.atomic():
                        version = artist_credit_storage.intern(conn, value)
                        observation, select = artist_credit_storage.capture(conn, entry, version, 'trial', 10.)
                        assert select
                        artist_credit_storage.select(conn, entry, observation)
                else:
                    store.artists.repository.store_credit(entry, value, 'trial', 10.)
                seconds = time.perf_counter() - started
                changed_rows = conn.total_changes - writes
                conn.set_progress_handler(None, 0)
                refresh, content = (after - prior for after, prior in zip(requests(conn), revision))
                assert (refresh, content) == ((128, 129) if implicit else (1, 1))
                rid = conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (entry,)).fetchone()[0]
                assert conn.execute('SELECT primary_credit_artist_id FROM recordings WHERE id=?', (rid,)).fetchone()[0] == min(identities)
                assert {r[0] for r in conn.execute('SELECT artist_id FROM recording_additional_artists '
                                                  'WHERE recording_id=?', (rid,))} == set(identities) - {min(identities)}
                assert list(map(tuple, conn.execute('SELECT artist_id,credit,source FROM entry_artists '
                    'WHERE entry_id=? ORDER BY position', (entry,)))) == [(m.artist_id, m.credit_text, 'trial') for m in value.members]
                costs['implicit' if implicit else 'explicit'] = dict(seconds=seconds, members=128,
                    refresh_requests=refresh, content_requests=content, changed_rows=changed_rows, vm_steps_rounded=steps)
            finally:
                conn.set_progress_handler(None, 0)
                if implicit:
                    with conn.atomic():
                        for name in upgrade.NAMES:
                            conn.execute(f'DROP TRIGGER "{name}"')
        entry = entries[1]
        before_revision = requests(conn)
        store.artists.repository.store_credit(entry, value, 'trial', 20.)
        assert requests(conn) == before_revision
        store.artists.repository.store_credit(entry, value, 'another-source', 30.)
        assert requests(conn) == (before_revision[0], before_revision[1] + 1)
        saved = {table: fingerprint(conn, table) for table in tables}
        with pytest.raises(RuntimeError, match='abort'), conn.atomic():
            store.artists.repository.store_credit(entry, Credit('Trim', value.members[:2]), 'trial', 40.)
            raise RuntimeError('abort')
        assert {table: fingerprint(conn, table) for table in tables} == saved
        report['complete_writer_costs'] = costs
        report['noop_source_only_and_rollback'] = True
        store.init_schema()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        report['restart_and_foreign_keys'] = True
        report_file('artist-credit-repository-updates-actual.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, sort_keys=True))
