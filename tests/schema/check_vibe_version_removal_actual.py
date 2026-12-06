"""Normal installed-library upgrade retains scores and every evidence identity."""
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from tests.audio_model_support import enable_models
from yt_playlist.core import updatecheck, vibe_model_files, vibe_models, vibe_provenance
from yt_playlist.core.migrations.vibe_version_removal import LABELS
from yt_playlist.core.store import Store
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.rec.progressive import Budget, Preparation
from yt_playlist.repos import recording_library
from yt_playlist.web.app import create_app


def digest(conn, table, columns, order):
    result, count = hashlib.sha256(), 0
    for row in conn.execute(f'SELECT {columns} FROM {table} ORDER BY {order}'):
        result.update(repr(tuple(row)).encode())
        count += 1
    return {'count': count, 'sha256': result.hexdigest()}


def test_normal_upgrade_defers_labels_without_converting_historical_files(monkeypatch):
    report = {'population_query': 'recording_library.ENRICHMENT_SQL (Library plus Discovery)'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store, worker = Store(path), None
    try:
        with closing(store.conn) as conn:
            owners = {
                'measurements': ('id,recording_id,vibe,score,support,source,input_digest,measured_at,used_by_model', 'id'),
                'predictions': ('id,recording_id,vibe,score,support,subgenre_key,kind,lineage_complete,predicted_at,interval90,'
                                'model_generation,provenance_fingerprint,provenance_bytes,provenance_state,provenance_file_id', 'id'),
                'recording_vibes': ('recording_id,vibe,score,support,source,measurement_id,prediction_id,artist_key,subgenre_key,recordings,variance', 'recording_id,vibe'),
                'measurement_samples': ('measurement_id,sample_id', 'measurement_id,sample_id'),
            }
            before = {table: digest(conn, table, *fields) for table, fields in owners.items()}
            labels = {table: digest(conn, table, ('recording_id,vibe' if table == 'recording_vibes' else 'id')
                + ',' + column, 'recording_id,vibe' if table == 'recording_vibes' else 'id')
                for table, column in LABELS.items()}
            files = list(vibe_models.references(conn))
            file_hashes = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
            shared = [row[0] for row in conn.execute("SELECT id FROM predictions WHERE model_generation IS NOT NULL "
                                                    "AND provenance_state='ready'")]
            ordinary = [row[0] for row in conn.execute(f'''WITH population AS ({recording_library.ENRICHMENT_SQL})
                SELECT p.id FROM population scope JOIN predictions p ON p.recording_id=scope.recording_id
                JOIN recording_vibes fit ON fit.prediction_id=p.id
                WHERE p.model_generation IS NULL AND p.provenance_state='ready' ORDER BY p.id DESC LIMIT 3''')]
            # Ordinary receipts do not load the old archive format.
            receipts = {pid: vibe_provenance.read(conn, pid) for pid in ordinary}
            started = time.monotonic()
            def forbidden(*args, **kwargs):
                pytest.fail('Startup attempted historical Vibe file conversion')
            with monkeypatch.context() as no_files:
                no_files.setattr(vibe_model_files, 'read', forbidden)
                no_files.setattr(vibe_model_files, 'stage', forbidden)
                no_files.setattr(vibe_model_files.ModelWrite, 'publish', forbidden)
                no_files.setattr(vibe_provenance, '_read', forbidden)
                store.init_schema()
            report['upgrade_seconds'] = time.monotonic() - started
            after = {table: digest(conn, table, *fields) for table, fields in owners.items()}
            assert before == after
            report['preserved'] = before
            assert file_hashes == {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
            report['unchanged_model_files'] = len(files)
            report['startup_historical_file_calls'] = 0
            for table, column in LABELS.items():
                assert {row[1]: row[3] for row in conn.execute(f'PRAGMA table_info({table})')}[column] == 0
                assert digest(conn, table, ('recording_id,vibe' if table == 'recording_vibes' else 'id')
                    + ',' + column, 'recording_id,vibe' if table == 'recording_vibes' else 'id') == labels[table]
            report['preserved_optional_labels'] = labels
            for pid, previous in receipts.items():
                assert vibe_provenance.read(conn, pid) == previous
            report['ordinary_receipts'] = receipts
            report['archived_receipts'] = {}
            for pid in shared:
                current = vibe_provenance.read(conn, pid)
                model = store.vibe_models.read(current['generation'])
                assert all('version' not in item and '/' not in item['source'] for item in model['inputs'])
                assert current['inputs'] == sorted(item['measurement'] for item in model['inputs'])
                report['archived_receipts'][pid] = {'measurement_count': len(current['inputs']),
                                                    'generation': current['generation']}
            assert conn.execute('PRAGMA foreign_key_check').fetchone() is None
            assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            # Exercise real prepared-content publication on a retained direct
            # score and an artist score. Selection uses the shared feature scope.
            chosen = []
            for source in ('audio_measurement', 'artist'):
                row = conn.execute(f'''WITH population AS ({recording_library.ENRICHMENT_SQL})
                    SELECT r.id,r.identity_key,r.title,v.vibe,v.score,v.measurement_id,v.prediction_id
                    FROM population scope JOIN recordings r ON r.id=scope.recording_id
                    JOIN recording_vibes v ON v.recording_id=r.id
                    WHERE v.source=? AND v.vibe='relax' AND v.inputs_version_id IS NOT NULL
                    AND r.musical_profile_version IS NOT NULL
                    AND (?<>'audio_measurement' OR EXISTS (
                        SELECT 1 FROM measurement_samples m JOIN sample_attributes s ON s.id=m.sample_id
                        WHERE m.measurement_id=v.measurement_id AND s.file_status='ready'))
                    ORDER BY r.id LIMIT 1''', (source, source)).fetchone()
                assert row is not None, f'No retained real {source} case'
                chosen.append(dict(row))
            report['groomed'] = []
            enable_models(monkeypatch)
            worker = Preparation(store, budget=replace(Budget(), batch=1))
            for row in chosen:
                store.prepared_content.requeue_recording(row['id'])
                pending = list(map(tuple, conn.execute('SELECT identity_key,revision FROM content_refreshes '
                                                       'WHERE identity_key=?', (row['identity_key'],))))
                started = time.monotonic()
                assert worker._start_capture(pending, time.time())
                saved = dict(conn.execute('SELECT * FROM recording_vibes WHERE recording_id=? AND vibe=?',
                                          (row['id'], row['vibe'])).fetchone())
                assert saved['inputs_version_id'] is None
                if saved['measurement_id'] is not None:
                    assert conn.execute('SELECT model_version_id FROM measurements WHERE id=?',
                                         (saved['measurement_id'],)).fetchone()[0] is None
                if saved['prediction_id'] is not None:
                    assert conn.execute('SELECT policy_version_id FROM predictions WHERE id=?',
                                         (saved['prediction_id'],)).fetchone()[0] is None
                served = store.vibe_predictions.fit_scores([row['identity_key']], row['vibe'])
                assert served[row['identity_key']] == saved['score']
                report['groomed'].append({'before': row, 'after': saved, 'seconds': time.monotonic() - started})
    finally:
        if worker is not None:
            worker.close()
        report_file('vibe-version-removal-actual.json').write_text(json.dumps(report, indent=2, default=str) + '\n')


def test_normal_app_serves_home_and_playlists_after_upgrade(monkeypatch):
    report = {'scope': 'Private actual library; controlled providers; no audio'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    try:
        with closing((store := Store(path)).conn):
            started = time.monotonic()
            store.init_schema()
            report['upgrade_seconds'] = time.monotonic() - started
            clients = {account.id: FakeClient() for account in store.accounts.get_accounts()}
            started = time.monotonic()
            app = create_app(store, lambda: clients, background_work=False)
            report['http'] = []
            with TestClient(app, base_url='http://localhost') as client:
                for route in ('/', '/playlists'):
                    before_request = time.monotonic()
                    response = client.get(route)
                    report['http'].append({'path': route, 'status': response.status_code,
                                           'seconds': time.monotonic() - before_request})
                    assert response.status_code == 200
            report['web_start_and_requests_seconds'] = time.monotonic() - started
    finally:
        report_file('vibe-version-removal-web-actual.json').write_text(json.dumps(report, indent=2) + '\n')
