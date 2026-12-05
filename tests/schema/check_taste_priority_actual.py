"""Writable actual-library acceptance for current-first taste scheduling."""
from contextlib import closing
import json
from time import monotonic, time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.rec.test_taste_priority import exercise_current_priority
from yt_playlist.core.store import Store
from yt_playlist.rec import permanent_taste


def test_current_learning_during_actual_library_catchup():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library workspace')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        plays = store.conn.execute('SELECT COUNT(*) FROM play_events').fetchone()[0]
        assert plays > 10000, 'This check needs substantial real historical listening'
        started = monotonic()
        report.update(exercise_current_priority(store, time(), page_size=permanent_taste.PAGE_SIZE))
        report.update(historical_play_count=plays, seconds=monotonic() - started)
    report_file('taste-priority.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))
