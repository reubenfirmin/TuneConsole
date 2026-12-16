"""Verify installed score preservation and current-credit evidence after C366."""
from contextlib import closing
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, remove_vibe_artist_snapshots as change
from yt_playlist.repos import vibe_model_queries


def test_installed_artist_snapshot_removal(monkeypatch):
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
        columns = [row[1] for row in conn.execute('PRAGMA table_info(recording_vibes)') if row[1] != 'artist_key']
        score_sql = 'SELECT ' + ','.join(columns) + ' FROM recording_vibes ORDER BY recording_id,vibe'
        served_sql = ('SELECT recording_id,vibe,score,support,source,measurement_id,prediction_id,'
                      'subgenre_key,recordings,variance FROM served_vibe_fits ORDER BY recording_id,vibe')
        scores = list(map(tuple, conn.execute(score_sql)))
        served = list(map(tuple, conn.execute(served_sql)))
        measurements = list(map(tuple, conn.execute('SELECT * FROM measurements ORDER BY id')))
        predictions = list(map(tuple, conn.execute('SELECT * FROM predictions ORDER BY id')))
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        before_jobs = {row['group_key']: tuple(row) for row in conn.execute('SELECT * FROM rec_vibe_pending WHERE position>0')}
        obsolete = {key for key in before_jobs if key.lstrip().startswith(('[', '{'))}
        old_rows = list(conn.execute("SELECT recording_id,vibe,artist_key FROM recording_vibes WHERE source='audio_measurement'"))
        artists = vibe_model_queries.recording_artists(conn, {row[0] for row in old_rows})
        expected_jobs, corrected = set(), set()
        for rid, vibe, raw in old_rows:
            previous = set(json.loads(raw or '[]'))
            current = set(artists[rid])
            admitted = current if 0 < len(current) <= 16 else set()
            if previous != admitted:
                corrected.add(rid)
                expected_jobs.update(f'@joint-artist:{vibe}:{artist}' for artist in previous | current)
        triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        with monkeypatch.context() as cutover:
            cutover.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
            store.init_schema()
            assert list(map(tuple, conn.execute(score_sql))) == scores
            assert list(map(tuple, conn.execute(served_sql))) == served
            assert list(map(tuple, conn.execute('SELECT * FROM measurements ORDER BY id'))) == measurements
            assert list(map(tuple, conn.execute('SELECT * FROM predictions ORDER BY id'))) == predictions
            after_jobs = {row['group_key']: tuple(row) for row in conn.execute('SELECT * FROM rec_vibe_pending WHERE position>0')}
            assert set(after_jobs) == set(before_jobs) - obsolete | expected_jobs
            for key in before_jobs.keys() - obsolete - expected_jobs:
                assert after_jobs[key] == before_jobs[key]
            assert 'artist_key' not in {row[1] for row in conn.execute('PRAGMA table_info(recording_vibes)')}
            assert triggers - {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")} == {
                'vibe_sample_reassociation'}
            assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:len(history)] == history
            assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        store.init_schema()
        # Exercise the actual bounded, scoped production query against current
        # memberships, including recordings whose old snapshot was stale.
        requested = {artist for rid in corrected for artist in artists[rid]}
        if not requested:
            requested = {artist for members in artists.values() for artist in members[:1]}
        evidence = store.vibe_predictions.joint_inputs(['relax', 'release'], 32768, requested)
        for rows in evidence.values():
            assert len({row['recording'] for row in rows}) == len(rows)
            for row in rows:
                assert row['artists'] == artists[row['recording']]
                assert row['source'] == 'audio_measurement' and row['support'] > 0
        current_predictions = {row[0] for row in conn.execute(
            'SELECT prediction_id FROM recording_vibes WHERE prediction_id IS NOT NULL')}
        target_artists = store.vibe_predictions.target_artists(current_predictions)
        assert target_artists
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        report.update(scores_preserved=len(scores), served_scores_preserved=len(served),
                      measurements_preserved=len(measurements), predictions_preserved=len(predictions),
                      obsolete_jobs_deleted=len(obsolete), corrected_measured_recordings=len(corrected),
                      current_prediction_credits_read=len(target_artists),
                      evidence_rows={vibe: len(rows) for vibe, rows in evidence.items()},
                      triggers_before=len(triggers), triggers_after=len(triggers)-1)
    with closing(Store.open_current(path).conn) as conn:
        assert list(map(tuple, conn.execute(score_sql))) == scores
        assert list(map(tuple, conn.execute(served_sql))) == served
    report_file('vibe-artist-credits.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, sort_keys=True))
