"""Regression tests for #2685: cooldown short-circuiting and deferred worker status."""
import logging
from types import SimpleNamespace
from unittest.mock import Mock

from yt_playlist.controllers.recording_evidence import MatchingEvidence
from yt_playlist.controllers.worker_executions import WorkerExecutions
from yt_playlist.core.activity import Activity
from yt_playlist.core.recording_evidence import EvidenceRequest, RecordingQuery
from yt_playlist.core.worker_coordinator import Again
from yt_playlist.core.worker_ledger import WorkerLedger
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.rec import catalog_work_grooming
from yt_playlist.rec.rec_worker import RecWorker


def test_2685_matching_evidence_short_circuits_after_provider_outage_and_logs_once(caplog):
    provider = Mock()
    provider.recording_candidates.side_effect = IntegrationUnavailable(
        'musicbrainz', 'MusicBrainz HTTP 503', 1060.0, outage=True,
    )
    caplog.set_level(logging.INFO, logger='yt_playlist.controllers.recording_evidence')

    evidence = MatchingEvidence(metadata=provider)
    requests = [
        EvidenceRequest(
            query=RecordingQuery(title=f'Track {i}', artist=f'Artist {i}'),
            aliases=(),
            decorations=(),
        )
        for i in range(10)
    ]
    proofs = evidence.acquire(requests)

    assert len(proofs) == 10
    assert all(proof.deferred and isinstance(proof.error, IntegrationUnavailable) for proof in proofs.values())
    assert provider.recording_candidates.call_count == 1
    deferred_logs = [rec for rec in caplog.records if 'Recording evidence lookup deferred' in rec.getMessage()]
    assert len(deferred_logs) == 1


def test_2685_matching_evidence_keeps_retrying_non_outage_failures_per_subject():
    provider = Mock()
    err = IntegrationUnavailable('musicbrainz', 'Per-subject failure', 1060.0, outage=False)
    provider.artist_details.side_effect = [
        err,
        {'id': 'a2', 'name': 'Artist Two', 'aliases': []},
    ]
    evidence = MatchingEvidence(metadata=provider)

    r1 = evidence.resolve_artist_identity('a1')
    r2 = evidence.resolve_artist_identity('a2')
    assert r1.status == 'deferred'
    assert r2.status == 'found'
    assert r2.value['name'] == 'Artist Two'
    assert provider.artist_details.call_count == 2


def test_2685_catalog_work_turn_records_outage_as_deferred_not_failed(store, tmp_path, monkeypatch):
    activity = Activity()
    activity.executions = WorkerExecutions(
        WorkerLedger(tmp_path / 'worker-executions'), now=lambda: 1000.0, monotonic=lambda: 1.0,
    )
    ctx = SimpleNamespace(
        store=store,
        now_fn=lambda: 1000.0,
        logger=logging.getLogger('test'),
        work=activity,
        client_provider=lambda: None,
    )
    worker = RecWorker(ctx, enabled=False)
    monkeypatch.setattr(worker, '_accepting', lambda: True)
    monkeypatch.setattr(
        catalog_work_grooming,
        'run_one',
        Mock(side_effect=IntegrationUnavailable('musicbrainz', 'MusicBrainz HTTP 503', 1120.0, outage=True)),
    )

    result = worker._catalog_work_turn()
    assert result == Again(120.0)
    records = activity.executions.records()
    assert len(records) == 1
    assert records[0]['job'] == 'catalog_work_evidence'
    assert records[0]['status'] == 'deferred'
