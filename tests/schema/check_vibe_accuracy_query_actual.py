"""Measure retrospective Vibe SQL on an isolated managed library snapshot."""
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from time import perf_counter

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.rec.vibe_presets import PRESETS
from yt_playlist.repos import recording_library


def expected_observations(conn, vibe):
    """Derive holdouts from raw histories without the production SQL windows."""
    measurements = defaultdict(list)
    for row in conn.execute(f'''
            WITH scope AS ({recording_library.ENRICHMENT_SQL})
            SELECT m.recording_id,m.score,m.measured_at,m.support,m.id
            FROM measurements m JOIN scope USING(recording_id)
            WHERE m.vibe=? AND m.source='audio_measurement'
            ''', (vibe,)):
        measurements[row[0]].append(tuple(row))
    first = {}
    for recording, rows in measurements.items():
        if any(row[2] is None for row in rows):
            continue
        supported = [row for row in rows if row[3] > 0]
        if supported:
            first[recording] = min(supported, key=lambda row: (row[2], row[4]))
    predictions = defaultdict(list)
    for recording, score, support, at, identity in conn.execute(f'''
            WITH scope AS ({recording_library.ENRICHMENT_SQL})
            SELECT p.recording_id,p.score,p.support,p.predicted_at,p.id
            FROM predictions p JOIN scope USING(recording_id) WHERE p.vibe=?
            ''', (vibe,)):
        if (recording not in first or not support
                or at is None or at >= first[recording][2]):
            continue
        predictions[recording].append((at, identity, score))
    expected = []
    for recording, row in first.items():
        forecasts = sorted(predictions[recording], reverse=True)[:2]
        expected.append((*row[:3], forecasts[1][2] if len(forecasts) == 2 else None,
                         forecasts[0][2] if forecasts else None, len(forecasts)))
    return expected


def test_accuracy_query_plan_and_budget():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        report = {
            'sqlite': sqlite3.sqlite_version,
            'measurements': store.conn.execute('SELECT count(*) FROM measurements').fetchone()[0],
            'predictions': store.conn.execute('SELECT count(*) FROM predictions').fetchone()[0],
            'indexes': [tuple(row) for row in store.conn.execute(
                "SELECT name,sql FROM sqlite_schema WHERE type='index' AND tbl_name IN ('measurements','predictions')")],
            'vibes': {},
        }
        try:
            for vibe in PRESETS:
                statements = []
                result = report['vibes'][vibe] = {}
                start = perf_counter()
                try:
                    with store.read_view(pinned=True, seconds=10) as reader:
                        reader.conn.set_trace_callback(statements.append)
                        rows = reader.vibe_predictions.repository.accuracy_observations(vibe)
                        result['rows'] = len(rows)
                        result['paired'] = sum(row[5] == 2 for row in rows)
                finally:
                    result['seconds'] = perf_counter() - start
                    query = next((sql for sql in statements if sql.lstrip().startswith('WITH scope')), None)
                    if query is not None:
                        result['sql'] = query
                        result['plan'] = [tuple(row) for row in store.conn.execute('EXPLAIN QUERY PLAN ' + query)]
                print(vibe, result['seconds'], result.get('rows'), flush=True)
                start = perf_counter()
                assert sorted(rows) == sorted(expected_observations(store.conn, vibe))
                result['reference_seconds'] = perf_counter() - start
        finally:
            report_file('accuracy-query.json').write_text(json.dumps(report, indent=2) + '\n')
