"""Preserve installed scores and refresh positions while dropping retired intervals."""
from contextlib import closing
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, retire_vibe_intervals as change


def checkpoint_predictions(conn):
    fits = [dict(row) for row in conn.execute('SELECT * FROM recording_vibes ORDER BY recording_id,vibe')]
    predictions = [dict(row) for row in conn.execute(
        'SELECT id,recording_id,vibe,score,support,subgenre_key,kind,lineage_complete,predicted_at '
        'FROM predictions WHERE id IN (SELECT prediction_id FROM recording_vibes '
        'WHERE prediction_id IS NOT NULL) ORDER BY id')]
    return fits, predictions


def test_installed_predictions_and_current_jobs_survive_retirement(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    store = Store(path)
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
    monkeypatch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
    with closing(store.conn) as conn:
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, prepare_change=lambda name, now: store._application.prepare_migration(store, name, now))
        populated = conn.execute('SELECT count(*) FROM predictions WHERE interval90 IS NOT NULL').fetchone()[0]
        assert populated, 'Actual library must exercise populated historical intervals'
        columns = [row[1] for row in conn.execute('PRAGMA table_info(predictions)') if row[1] != 'interval90']
        prediction_sql = 'SELECT ' + ','.join(columns) + ' FROM predictions ORDER BY id'
        predictions = list(map(tuple, conn.execute(prediction_sql)))
        fits_sql = 'SELECT * FROM recording_vibes ORDER BY recording_id,vibe'
        fits = list(map(tuple, conn.execute(fits_sql)))
        served_sql = 'SELECT * FROM served_vibe_fits ORDER BY recording_id,vibe'
        served = list(map(tuple, conn.execute(served_sql)))
        pending = list(map(tuple, conn.execute('SELECT * FROM rec_vibe_pending ORDER BY position')))
        exported = checkpoint_predictions(conn)
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        triggers = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        store.init_schema()
        assert list(map(tuple, conn.execute(prediction_sql))) == predictions
        assert list(map(tuple, conn.execute(fits_sql))) == fits
        assert list(map(tuple, conn.execute(served_sql))) == served
        assert list(map(tuple, conn.execute('SELECT * FROM rec_vibe_pending ORDER BY position'))) == pending
        assert checkpoint_predictions(conn) == exported
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:len(history)] == history
        assert 'interval90' not in {row[1] for row in conn.execute('PRAGMA table_info(predictions)')}
        assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == triggers
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    with closing(Store.open_current(path).conn) as conn:
        assert list(map(tuple, conn.execute(prediction_sql))) == predictions
        assert list(map(tuple, conn.execute(fits_sql))) == fits
        assert list(map(tuple, conn.execute(served_sql))) == served
        assert list(map(tuple, conn.execute('SELECT * FROM rec_vibe_pending ORDER BY position'))) == pending
        assert checkpoint_predictions(conn) == exported
    report.update(retired_intervals=populated, predictions_compared=len(predictions),
                  fits_compared=len(fits), served_rows_compared=len(served), pending_jobs_compared=len(pending),
                  triggers=triggers)
    report_file('retired-vibe-intervals.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, sort_keys=True))
