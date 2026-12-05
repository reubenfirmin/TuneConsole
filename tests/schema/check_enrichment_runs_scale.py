"""Measure the run chart query on a private current-size library snapshot."""
from contextlib import closing
import json
from time import perf_counter

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.core.store import Store


def test_enrichment_run_chart_scale():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn) as conn:
        store.init_schema()
        events = [[f'{run:032x}', 1_800_000_000 + run * 3600, run > 0]
                  for run in range(15)]
        with conn:
            conn.execute('UPDATE recordings SET enrichment_run_history=?',
                         (json.dumps(events, separators=(',', ':')),))
        start = perf_counter()
        runs = store.enrichment_reports.run_timelines()
        elapsed = perf_counter() - start
        assert len(runs) == 14
        start = perf_counter()
        assert store.enrichment_reports.run_timelines() == runs
        cached = perf_counter() - start
        print(json.dumps({'runs': len(runs), 'recordings': conn.execute(
            'SELECT COUNT(*) FROM recordings').fetchone()[0],
            'events_in_scope': sum(run['count'] for run in runs),
            'run_chart_seconds': round(elapsed, 3),
            'unchanged_poll_seconds': round(cached, 4)}))
