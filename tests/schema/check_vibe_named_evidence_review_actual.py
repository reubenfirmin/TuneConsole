"""Retain the owner's named Moby score and distinguish its two input cohorts."""
import hashlib
import json
from pathlib import Path
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import vibe_provenance
from yt_playlist.core.store import Store


def test_moby_named_score_keeps_exact_original_measurements():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    conn = store.conn
    try:
        source = Path('src/yt_playlist/core/migrations/vibe_version_removal.py')
        report['migration_sha256'] = hashlib.sha256(source.read_bytes()).hexdigest()
        recording = dict(conn.execute('SELECT id,identity_key,title,artist FROM recordings WHERE id=491').fetchone())
        assert recording['title'] == 'Sunday (The Day Before My Birthday)'
        assert recording['artist'] == 'Moby'
        expected = {
            938499: [167278, 167302, 171702, 175006, 176726, 180302],
            938503: [167281, 167305, 171705, 175009, 176729, 180305],
        }
        before = {}
        for prediction, measurements in expected.items():
            receipt = vibe_provenance.read(conn, prediction)
            assert receipt['inputs'] == measurements
            values = [tuple(conn.execute(
                'SELECT id,recording_id,vibe,score,support,source,input_digest,measured_at FROM measurements WHERE id=?',
                (measurement,)).fetchone()) for measurement in measurements]
            links = [list(map(tuple, conn.execute(
                'SELECT measurement_id,sample_id FROM measurement_samples WHERE measurement_id=? ORDER BY sample_id',
                (measurement,)))) for measurement in measurements]
            assert all(len(rows) == 3 for rows in links)
            assert all(row[5] == 'audio_measurement' for row in values)
            before[prediction] = {'receipt': receipt, 'measurements': values, 'samples': links}
        assert set(expected[938499]).isdisjoint(expected[938503])
        score = dict(conn.execute("SELECT * FROM recording_vibes WHERE recording_id=491 AND vibe='energize'").fetchone())
        assert score['prediction_id'] == 938499
        assert score['score'] == pytest.approx(0.5113273981155638)
        assert score['support'] == pytest.approx(0.6581196581196581)
        started = time.monotonic()
        store.init_schema()
        report['upgrade_seconds'] = time.monotonic() - started
        for prediction, previous in before.items():
            assert vibe_provenance.read(conn, prediction) == previous['receipt']
            for measurement, original, links in zip(expected[prediction], previous['measurements'], previous['samples']):
                assert tuple(conn.execute(
                    'SELECT id,recording_id,vibe,score,support,source,input_digest,measured_at FROM measurements WHERE id=?',
                    (measurement,)).fetchone()) == original
                assert list(map(tuple, conn.execute(
                    'SELECT measurement_id,sample_id FROM measurement_samples WHERE measurement_id=? ORDER BY sample_id',
                    (measurement,)))) == links
        after = dict(conn.execute("SELECT * FROM served_vibe_fits WHERE recording_id=491 AND vibe='energize'").fetchone())
        assert after['prediction_id'] == 938499
        assert (after['score'], after['support']) == (score['score'], score['support'])
        key = recording['identity_key']
        profile = store.musical_profiles.by_keys([key])[key]['vibes']['fits']['energize']
        assert (profile['score'], profile['source']) == (after['score'], after['source'])
        assert store.vibe_predictions.fit_scores([key], 'energize')[key] == after['score']
        report.update(recording=recording, original=before, served=after, profile=profile)
    finally:
        conn.close()
        report_file('named-moby-evidence.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
