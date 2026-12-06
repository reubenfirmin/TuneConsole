"""Exercise source selection with retained evidence on a private real library."""
from dataclasses import replace
import json
import time

import pytest

from tests.audio_model_support import enable_models
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import vibe_provenance
from yt_playlist.core.store import Store
from yt_playlist.rec import vibe_heuristic
from yt_playlist.rec.progressive import Budget, Preparation
from yt_playlist.repos import recording_library


def test_artist_evidence_replaces_provider_scores_in_actual_library(monkeypatch):
    report = {'population_query': 'recording_library.ENRICHMENT_SQL (Library plus Discovery)'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    enable_models(monkeypatch)
    store, worker = Store(path), None
    try:
        pending_before = list(map(tuple, store.conn.execute(
            'SELECT * FROM rec_vibe_pending WHERE position>0 ORDER BY position')))
        candidates = [dict(row) for row in store.conn.execute(f'''
            WITH population AS ({recording_library.ENRICHMENT_SQL})
            SELECT r.id,r.identity_key,r.title,r.artist,v.score
            FROM population p JOIN recordings r ON r.id=p.recording_id
            JOIN served_vibe_fits v ON v.recording_id=r.id
            WHERE v.vibe='relax' AND v.source='acousticbrainz_estimate'
              AND r.musical_profile_version IS NOT NULL
              AND NOT EXISTS(SELECT 1 FROM recording_vibes own
                             WHERE own.recording_id=r.id AND own.vibe='relax')
              AND NOT EXISTS(SELECT 1 FROM sample_attributes s
                             WHERE s.recording_id=r.id AND s.file_status='ready')
            ORDER BY r.id''')]
        assert candidates
        store.init_schema()
        pending_after = list(map(tuple, store.conn.execute(
            'SELECT * FROM rec_vibe_pending WHERE position>0 ORDER BY position')))
        assert all(row in pending_after for row in pending_before)
        assert store.conn.execute("SELECT 1 FROM rec_vibe_pending WHERE group_key IN ('*','*next')").fetchone()
        report['migration_preserved_pending_rows'] = len(pending_before)

        evidence = vibe_heuristic.evidence_index(store, 'relax')
        credits_table = store.vibe_predictions.repository.entry_artists_table
        chosen = {}
        for row in candidates:
            artists = [value[0] for value in store.conn.execute(
                f'SELECT DISTINCT a.artist_id FROM track_sources s JOIN {credits_table} a ON a.entry_id=s.id '
                'WHERE s.recording_id=? ORDER BY a.artist_id', (row['id'],))]
            prediction = evidence.predict(artists, None, recording=row['id'])
            case = 'artist' if prediction else 'fallback'
            if case not in chosen:
                chosen[case] = row
            if len(chosen) == 2:
                break
        assert set(chosen) == {'artist', 'fallback'}, 'Need real recordings with and without artist evidence'
        report['selected'] = chosen
        for row in chosen.values():
            saved = store.conn.execute("SELECT source,score FROM served_vibe_fits WHERE recording_id=? AND vibe='relax'",
                                       (row['id'],)).fetchone()
            assert tuple(saved) == ('acousticbrainz_estimate', row['score'])
            store.prepared_content.requeue_recording(row['id'])
        keys = [row['identity_key'] for row in chosen.values()]
        marks = ','.join('?' for _key in keys)
        pending = list(map(tuple, store.conn.execute(
            f'SELECT identity_key,revision FROM content_refreshes WHERE identity_key IN ({marks}) '
            'ORDER BY position,identity_key', keys)))
        assert len(pending) == 2
        worker = Preparation(store, budget=replace(Budget(), batch=2))
        started = time.monotonic()
        assert worker._start_capture(pending, time.time())
        report['capture_seconds'] = time.monotonic() - started
        report['outcomes'] = {}
        for case, row in chosen.items():
            selected = dict(store.conn.execute(
                "SELECT * FROM served_vibe_fits WHERE recording_id=? AND vibe='relax'", (row['id'],)).fetchone())
            provider = json.loads(store.conn.execute(
                'SELECT acousticbrainz_estimates FROM recordings WHERE id=?', (row['id'],)).fetchone()[0])['relax']
            assert selected['source'] in ({'artist', 'artist_genre'} if case == 'artist' else {'acousticbrainz_estimate'})
            profile = store.musical_profiles.by_keys([row['identity_key']])[row['identity_key']]['vibes']['fits']['relax']
            assert (profile['source'], profile['score']) == (selected['source'], selected['score'])
            assert store.vibe_predictions.fit_scores([row['identity_key']], 'relax')[row['identity_key']] == selected['score']
            if case == 'artist':
                receipt = vibe_provenance.read(store.conn, selected['prediction_id'])
                assert receipt and receipt['inputs']
                for measurement in receipt['inputs']:
                    assert store.conn.execute('SELECT source FROM measurements WHERE id=?', (measurement,)).fetchone()[0] == 'audio_measurement'
                report['original_measurements'] = receipt['inputs']
            else:
                assert selected['score'] == provider
            report['outcomes'][case] = {'selected': selected, 'retained_acousticbrainz_score': provider}
        assert not store.conn.execute(
            f'SELECT 1 FROM content_refreshes WHERE identity_key IN ({marks})', keys).fetchone()
        assert store.conn.execute('PRAGMA foreign_key_check').fetchone() is None
    finally:
        if worker is not None:
            worker.close()
        store.conn.close()
        report_file('vibe-source-priority-actual.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
