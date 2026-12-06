"""Normal Cluster requests compute privately and retain actual served facts."""
import json
import sqlite3
from threading import get_ident
import traceback

from fastapi.testclient import TestClient
import numpy as np
import pytest

from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import BACKGROUND, require_compute_phase
from yt_playlist.library import cluster_composition
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('modeled', [True, False], ids=['reference-vectors', 'missing-model'])
def test_normal_cluster_scans_retain_served_results_with_scope_and_missing_evidence(
        file_backed_store, monkeypatch, record_property, caplog, modeled):
    store = file_backed_store
    store.accounts.upsert_account('Main', None, True)
    keys = {}
    for label in ['Seed A', 'Near A', 'Seed B', 'Near B', 'Missing vector']:
        video = label.lower().replace(' ', '-')
        store.tracks.upsert_track(video, label, f'{label} artist', duration_s=200, available=True)
        keys[label] = store.tracks.identity_key_for_video(video)
    outside = store.tracks.observe_track('outside', 'Outside', 'Outside artist', duration_s=200, available=True)
    assert outside
    keys['Outside'] = store.tracks.identity_key_for_video('outside')
    reference = {'Seed A': [1., 0.], 'Near A': [.98, .2],
                 'Seed B': [0., 1.], 'Near B': [.1, .99], 'Outside': [1., 0.]}
    if modeled:
        store.rec_model.replace_rec_vectors([
            (keys[label], np.asarray(vector, dtype=np.float32).tobytes())
            for label, vector in reference.items()])
    writer = store.conn
    app = create_app(store, dict, now_fn=lambda: 1000., background_work=False)
    work = app.state.ctx.work
    calculations, publications, readers, protected_readers = [], [], [], []
    expansion, explanation, finalize = (cluster_composition.expansion,
        cluster_composition.explanation, work.coordinator.finalize)

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                work.coordinator.current, get_ident())

    def observe_calculation(operation, callback):
        def calculate(reader, *args, **kwargs):
            require_compute_phase()
            readers.append(reader.conn)
            calculations.append((*phase(operation), reader._read_only,
                reader.conn is writer, reader.conn.execute('PRAGMA query_only').fetchone()[0]))
            # Snapshot authorization and file mode protect writes independently
            # of the connection's PRAGMA query_only value.
            with pytest.raises(sqlite3.DatabaseError, match='readonly|not authorized') as failure:
                reader.conn.execute('UPDATE settings SET value=value WHERE 0')
            assert failure.value.sqlite_errorcode in (sqlite3.SQLITE_AUTH, sqlite3.SQLITE_READONLY)
            protected_readers.append((operation, failure.value.sqlite_errorcode, str(failure.value)))
            return callback(reader, *args, **kwargs)
        return calculate

    def observed_finalize(callback, *args, **kwargs):
        def publish(*values, **options):
            publications.append(phase(getattr(callback, '__qualname__', type(callback).__name__)))
            return callback(*values, **options)
        return finalize(publish, *args, **kwargs)

    monkeypatch.setattr(cluster_composition, 'expansion', observe_calculation('expansion', expansion))
    monkeypatch.setattr(cluster_composition, 'explanation', observe_calculation('explanation', explanation))
    monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
    with TestClient(app, base_url='http://localhost') as http:
        served = []
        for seed, expected in [('Seed A', 'Near A'), ('Seed B', 'Near B')]:
            response = http.post('/clusters/expand', json={
                'pos_keys': [keys[seed]], 'exclude': [keys['Seed A'], keys['Seed B']], 'k': 1})
            assert response.status_code == 200, response.text
            payload = response.json()
            served.append(payload)
            assert [row['key'] for row in payload['ring']] == ([keys[expected]] if modeled else [])
            if modeled:
                row = payload['ring'][0]
                assert row['title'] == expected
                assert row['video_id'] == expected.lower().replace(' ', '-')
                assert row['out_of_corpus'] is False
        explanations = []
        for label in ['Near A', 'Near B', 'Missing vector']:
            response = http.post('/clusters/explain', json={
                'key': keys[label], 'path_keys': [keys['Seed A']]})
            assert response.status_code == 200, response.text
            result = response.json()
            explanations.append(result)
            assert result['key'] == keys[label] and result['title'] == label
            assert result['artist'] == f'{label} artist'
        assert work.wait(5), 'Cluster scans and their capture projection did not drain'
        work.coordinator.call(lambda: None, priority=BACKGROUND)
        facts, _ = store.rec_ledger.scorecard_inputs(999., 1001.)
        cluster_facts = [row for row in facts if row['surface'] == 'clusters']
        errors = [(row.getMessage(), ''.join(traceback.format_exception(*row.exc_info)))
                  for row in caplog.records if row.exc_info and row.levelno >= 30]
        record_property('entry_points', 'POST /clusters/expand; POST /clusters/explain; real capture journal and application scorecard reader')
        record_property('controlled_reference_vectors', modeled)
        record_property('served_results', served)
        record_property('explanations', explanations)
        record_property('saved_served_facts', cluster_facts)
        record_property('normal_scan_phases', calculations)
        record_property('independent_readers_rejected_writes', protected_readers)
        record_property('explicit_publications', publications)
        record_property('worker_exceptions', errors)
        assert calculations and all(row[1:3] == (1, True) and row[4:6] == (True, False)
                                    for row in calculations)
        assert [row[0] for row in protected_readers] == [row[0] for row in calculations]
        assert all(row[1:3] == (0, True) for row in publications)
        assert not errors, errors
        assert explanations[2]['score'] is None and explanations[2]['match_pct'] is None
        if modeled:
            assert explanations[0]['score'] > .9 and explanations[1]['score'] < .2
            assert publications
            assert [row['identity_key'] for row in cluster_facts] == [keys['Near A'], keys['Near B']]
            assert all(row['rank'] == 1 for row in cluster_facts)
            assert all(json.loads(row['provenance'])['ranker'] == 'cluster-expand' for row in cluster_facts)
        else:
            assert cluster_facts == []
            assert all(row['score'] is None for row in explanations)
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match='closed'):
                reader.execute('SELECT 1')
        reopened = Store.open_current(store._db_path)
        try:
            saved, _ = reopened.rec_ledger.scorecard_inputs(999., 1001.)
            assert [row for row in saved if row['surface'] == 'clusters'] == cluster_facts
            record_property('reopened_served_facts_exact', True)
        finally:
            reopened.conn.close()
