"""Verify the run-history upgrade on a private copy of the installed library."""
from contextlib import closing
import json
import sqlite3
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store


def test_actual_library_enrichment_history_upgrade():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    with closing(sqlite3.connect(path)) as conn:
        before = list(conn.execute('SELECT id,first_enriched_at,last_enriched_at,enrichment_run_history FROM recordings ORDER BY id'))

    store = Store(path)
    with closing(store.conn) as conn:
        started = time.perf_counter()
        store.init_schema()
        report['upgrade_seconds'] = time.perf_counter() - started
        assert conn.execute('SELECT MAX(version) FROM schema_changes').fetchone()[0] >= 263
        columns = {row[1] for row in conn.execute('PRAGMA table_xinfo(recordings)')}
        assert not {'first_enriched_at', 'last_enriched_at'} & columns
        migrated = {row[0]: json.loads(row[1]) for row in conn.execute('SELECT id,enrichment_run_history FROM recordings')}
        imported = 0
        for recording, first, last, encoded in before:
            original = json.loads(encoded)
            history = migrated[recording]
            dates = [event[1] for event in history]
            expected = {event[1] for event in original} | {at for at in (first, last) if at is not None}
            assert set(dates) == expected and len(dates) == len(set(dates))
            assert all(event in history for event in original)
            assert dates == sorted(dates)
            imported += len(history) - len(original)
        report['imported_dates'] = imported
        recording = conn.execute("SELECT id FROM recordings WHERE enrichment_run_history<>'[]' "
            'AND (has_saved_source OR has_eligible_listen OR in_collection_album) LIMIT 1').fetchone()[0]
        original_first = migrated[recording][0][1]
        store.enrichment_queue.mark_recordings_enriched([recording], now=1_800_000_000.)
        history = json.loads(conn.execute('SELECT enrichment_run_history FROM recordings WHERE id=?',
                                          (recording,)).fetchone()[0])
        assert history[:-1] == migrated[recording] and history[-1][1:] == [1_800_000_000., 1]
        assert history[0][1] == original_first
        timeline = store.enrichment_reports.processed_timeline()
        report['checked_in_scope'] = timeline[-1]['n']
        runs = store.enrichment_reports.run_timelines()
        report['repeat_counts'] = {run['id']: run['count'] for run in runs}
        assert any(run['id'] == 'retained-repeat-checks' for run in runs)
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()

    reopened = Store(path)
    with closing(reopened.conn) as conn:
        started = time.perf_counter()
        reopened.init_schema()
        report['reopen_seconds'] = time.perf_counter() - started
        assert json.loads(conn.execute('SELECT enrichment_run_history FROM recordings WHERE id=?',
                                       (recording,)).fetchone()[0]) == history
        assert conn.execute('SELECT MAX(version) FROM schema_changes').fetchone()[0] >= 263
    report.update(recordings=len(before), checked_before=sum(first is not None for _, first, _, _ in before),
                  run_id=history[-1][0], reopened=True)
    report_file('enrichment-runs.json').write_text(json.dumps(report, indent=2) + '\n')
