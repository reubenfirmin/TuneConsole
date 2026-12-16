"""Compare all installed estimates and served fallback scores across upgrade."""
from contextlib import closing
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import acousticbrainz_score_columns as change, migrate, regular
from yt_playlist.rec import acousticbrainz_vibe_preparation as preparation, acousticbrainz_vibes as model
from yt_playlist.repos import acousticbrainz_projection as scores


def test_installed_scores_migrate_and_rescore_across_restart(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    store = Store(path)
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
    with closing(store.conn) as conn:
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, prepare_change=lambda name, now: store._application.prepare_migration(store, name, now))
        expected = {rid: {} for rid, in conn.execute('SELECT id FROM recordings')}
        for recording, vibe, score in conn.execute('SELECT r.id,e.key,e.value FROM recordings r,json_each(r.acousticbrainz_estimates) e'):
            expected[recording][vibe] = score
        served_sql = ("SELECT recording_id,vibe,score,support,source FROM served_vibe_fits "
                      "WHERE source='acousticbrainz_estimate' ORDER BY recording_id,vibe")
        served_before = list(map(tuple, conn.execute(served_sql)))
        assert served_before, 'Actual library must exercise populated fallback serving'
        pending = list(map(tuple, conn.execute('SELECT * FROM rec_vibe_pending ORDER BY position')))
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        triggers = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        with monkeypatch.context() as cutover:
            cutover.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
            store.init_schema()
            actual = {row['id']: scores.values(row) for row in conn.execute('SELECT * FROM recordings')}
            assert actual == expected
            assert list(map(tuple, conn.execute(served_sql))) == served_before
            assert list(map(tuple, conn.execute('SELECT * FROM rec_vibe_pending ORDER BY position'))) == pending
            assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:len(history)] == history
            assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == triggers
            assert not conn.execute('PRAGMA foreign_key_check').fetchall()
            assert 'acousticbrainz_estimates' not in {row[1] for row in conn.execute('PRAGMA table_info(recordings)')}
        store.init_schema()
        report.update(recordings_compared=len(actual), scores_compared=sum(map(len, actual.values())),
                      served_fallbacks_compared=len(served_before), triggers=triggers)
        store.vibe_predictions.queue(['*acousticbrainz'])
        page = store.vibe_predictions.acousticbrainz_estimate_page('', 16)
        assert page
        coefficients = model.coefficients(model.saved_model(store.vibe_predictions.acousticbrainz_model()))
        wanted = {(row['recording_id'], row['vibe']): model.score(row['classifiers'],
                   {row['vibe']: coefficients[row['vibe']]})[row['vibe']] for row in page}
        assert preparation.rescore(store, 16)
        for (recording, vibe), value in wanted.items():
            assert conn.execute(f'SELECT acousticbrainz_{vibe} FROM recordings WHERE id=?', (recording,)).fetchone()[0] == value
        saved_pending = tuple(store.vibe_predictions.acousticbrainz_pending())
        report['rescore_values_compared'] = len(wanted)
    reopened = Store(path)
    with closing(reopened.conn) as conn:
        reopened.init_schema()
        assert tuple(reopened.vibe_predictions.acousticbrainz_pending()) == saved_pending
        for (recording, vibe), value in wanted.items():
            assert conn.execute(f'SELECT acousticbrainz_{vibe} FROM recordings WHERE id=?', (recording,)).fetchone()[0] == value
        report['schema_changes'] = conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0]
    report_file('acousticbrainz-score-columns.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, sort_keys=True))
