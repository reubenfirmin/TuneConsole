"""Verify actual-library AcousticBrainz classifier probability migration and rescoring."""
from contextlib import closing
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.audio_vibe_contract import ACOUSTICBRAINZ_CLASSIFIER_COLUMNS
from yt_playlist.core.migrations import acousticbrainz_classifier_columns as change, migrate, regular
from yt_playlist.rec import acousticbrainz_vibe_preparation as preparation, acousticbrainz_vibes as model


def test_installed_classifiers_migrate_and_rescore_across_restart(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    store = Store(path)
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
    cols = ','.join(ACOUSTICBRAINZ_CLASSIFIER_COLUMNS)
    extracted = ','.join(
        f"CASE WHEN acousticbrainz_classifiers IS NOT NULL THEN json_extract(acousticbrainz_classifiers,'$[{i}]') END"
        for i in range(len(ACOUSTICBRAINZ_CLASSIFIER_COLUMNS))
    )
    with closing(store.conn) as conn:
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, prepare_change=lambda name, now: store._application.prepare_migration(store, name, now))
        expected = {
            (row[0], row[1]): (row[2], tuple(row[3:]))
            for row in conn.execute(
                f'SELECT source_key,recording_id,delivery_id,{extracted} FROM rec_musical_links'
            )
        }
        populated_before = sum(1 for _delivery, vals in expected.values() if vals[0] is not None)
        assert populated_before > 0, 'Actual library must exercise populated AcousticBrainz classifier links'
        served_sql = (
            'SELECT recording_id,vibe,score,support,source FROM served_vibe_fits '
            "WHERE source='acousticbrainz_estimate' ORDER BY recording_id,vibe"
        )
        served_before = list(map(tuple, conn.execute(served_sql)))
        assert served_before
        triggers = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))

        with monkeypatch.context() as cutover:
            cutover.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
            store.init_schema()
            actual = {
                (row[0], row[1]): (row[2], tuple(row[3:]))
                for row in conn.execute(
                    f'SELECT source_key,recording_id,delivery_id,{cols} FROM rec_musical_links'
                )
            }
            assert actual == expected
            assert list(map(tuple, conn.execute(served_sql))) == served_before
            assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:len(history)] == history
            assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == triggers
            assert not conn.execute('PRAGMA foreign_key_check').fetchall()
            assert 'acousticbrainz_classifiers' not in {row[1] for row in conn.execute('PRAGMA table_info(rec_musical_links)')}

        store.init_schema()
        training = store.vibe_predictions.acousticbrainz_training_rows()
        assert training and all(isinstance(row[1], tuple) and len(row[1]) == 8 for row in training)

        store.vibe_predictions.queue(['*acousticbrainz'])
        page = store.vibe_predictions.acousticbrainz_estimate_page('', 16)
        assert page
        coefficients = model.coefficients(model.saved_model(store.vibe_predictions.acousticbrainz_model()))
        wanted = {
            (row['recording_id'], row['vibe']): model.score(
                row['classifiers'], {row['vibe']: coefficients[row['vibe']]}
            )[row['vibe']]
            for row in page
        }
        assert preparation.rescore(store, 16)
        for (recording, vibe), value in wanted.items():
            assert conn.execute(f'SELECT acousticbrainz_{vibe} FROM recordings WHERE id=?', (recording,)).fetchone()[0] == value

        report.update(
            links_compared=len(actual),
            populated_classifier_links=populated_before,
            training_pairs=len(training),
            served_fallbacks_compared=len(served_before),
            rescored_values=len(wanted),
            triggers=triggers,
        )

    reopened = Store(path)
    with closing(reopened.conn) as conn:
        reopened.init_schema()
        for (recording, vibe), value in wanted.items():
            assert conn.execute(f'SELECT acousticbrainz_{vibe} FROM recordings WHERE id=?', (recording,)).fetchone()[0] == value
        report['schema_changes'] = conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0]
    report_file('acousticbrainz-classifier-columns.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, sort_keys=True))
