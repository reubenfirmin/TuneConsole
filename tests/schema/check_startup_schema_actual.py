"""Measure schema admission on a private installed-library snapshot."""
from contextlib import closing
from dataclasses import replace
import json
import sqlite3
from time import perf_counter
import traceback

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.migrations import regular
from yt_playlist.core.store import Store


def test_completed_schema_startup_does_not_rescan_foreign_keys(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    with closing(sqlite3.connect(path)) as conn:
        report['source_changes'] = conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0]
        report['recordings'] = conn.execute('SELECT count(*) FROM recordings').fetchone()[0]

    # Reproduce the former C251 validator on the same data, including its callers.
    retirement = regular.CHANGES[250]
    calls = []

    def former_validator(conn):
        retirement.validate(conn)
        started = perf_counter()
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()
        calls.append({
            'seconds': perf_counter() - started,
            'callers': [f'{frame.name}:{frame.lineno}' for frame in traceback.extract_stack()
                        if frame.filename.endswith(('/migrations/runner.py', '/migrations/regular.py'))],
        })

    with monkeypatch.context() as old:
        old.setattr(regular, 'CHANGES', regular.CHANGES[:250] + (
            replace(retirement, validate=former_validator),) + regular.CHANGES[251:])
        started = perf_counter()
        store = Store(path)
        with closing(store.conn):
            store.init_schema()
            report['former_startup_seconds'] = perf_counter() - started
            history = [tuple(row) for row in store.conn.execute('SELECT * FROM schema_changes ORDER BY version')]
    report['former_scans'] = calls
    assert calls
    if report['source_changes'] == len(regular.CHANGES) - 1:
        assert len(calls) == 3

    def forbid_scan(action, first, second, database, source):
        if action == sqlite3.SQLITE_PRAGMA and first.lower() == 'foreign_key_check':
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    report['completed_startups'] = []
    for _ in range(2):
        statements = []
        started = perf_counter()
        store = Store(path)
        with closing(store.conn):
            store.conn.set_trace_callback(statements.append)
            store.conn.set_authorizer(forbid_scan)
            store.init_schema()
            elapsed = perf_counter() - started
            assert [tuple(row) for row in store.conn.execute('SELECT * FROM schema_changes ORDER BY version')] == history
            assert not any('foreign_key_check' in sql.lower() for sql in statements)
            store.settings.set_setting('startup-check', 'writes continue')
            assert store.settings.get_setting('startup-check') == 'writes continue'
        report['completed_startups'].append({'seconds': elapsed, 'foreign_key_scans': 0})

    report_file('schema-startup.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))
