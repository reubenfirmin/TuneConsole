"""Build a new Album pool from the actual library through the worker boundary."""
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.controllers.evidence_ledger import EvidenceLedger
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import WorkerCoordinator
from yt_playlist.rec import album_choices, choice_evidence


def test_actual_album_pool_calculation_and_worker_publication(monkeypatch):
    report = {'entry_point': 'WorkerCoordinator background turn -> album_choices.prepare_cached',
              'limits': 'Private actual library; no provider or playback actions.'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    coordinator = WorkerCoordinator(store)
    calculations, publications = [], []
    original_prepare, original_artifact = album_choices.prepare, EvidenceLedger.artifact

    def prepare(reader, *args, **kwargs):
        calculations.append({'read_only': reader._read_only,
                             'independent': reader.conn is not store._connection})
        return original_prepare(reader, *args, **kwargs)

    def artifact(ledger, value):
        publications.append({'query_only': ledger.repository.conn.execute('PRAGMA query_only').fetchone()[0],
                             'coordinator': coordinator.current})
        return original_artifact(ledger, value)

    try:
        store.init_schema()
        now = report['managed_library']['created_at'] + 1
        report['saved_albums'] = len(store.collection.get_saved_albums())
        assert report['saved_albums']
        monkeypatch.setattr(album_choices, 'prepare', prepare)
        monkeypatch.setattr(EvidenceLedger, 'artifact', artifact)
        prepared = coordinator.submit(lambda: album_choices.prepare_cached(store, now)).result(180)
        assert prepared is not None and prepared['items']
        loaded = album_choices.load(store, now)
        assert loaded == prepared
        assert 'items' not in store.rec_proposals.get_proposals(album_choices.SURFACE)
        assert choice_evidence.resolve_context(store, prepared['context'])['at'] == now
        assert calculations == [{'read_only': True, 'independent': True}]
        assert len(publications) >= 2
        assert all(row == {'query_only': 0, 'coordinator': True} for row in publications)
        report.update(built_at=prepared['built_at'], pool=prepared['album_pool'], context=prepared['context'],
                      albums=[{key: item.get(key) for key in
                               ('browse_id', 'artist', 'title', 'classification', 'score', 'prediction_status')}
                              for item in loaded['items']],
                      schema=store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0])
    finally:
        coordinator.shutdown()
        assert coordinator.join(10)
        report.update(calculations=calculations, publications=publications)
        report_file('album-pool-finalization.json').write_text(json.dumps(report, indent=2) + '\n')
        store.conn.close()
