"""Retention services compose repository results without opening storage.

Real checkpoints and concurrent capture/deletion fences remain covered by the
recommendation-retirement and album-feedback-outbox integration owners.
"""
from contextlib import contextmanager
import logging
from yt_playlist.core import sqlite as sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from yt_playlist.core.activity import Activity, WorkBudgetExceeded
from yt_playlist.rec import choice_evidence
from yt_playlist.rec.retention_maintenance import Retention


class NoDatabase:
    @property
    def conn(self):
        pytest.fail('Retention service requested a raw database connection')


@pytest.fixture
def no_sqlite(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Retention service opened SQLite outside its repositories')

    monkeypatch.setattr(sqlite3, 'connect', forbidden)


def test_maintenance_dispatch_uses_repositories_and_keeps_independent_retries(no_sqlite):
    store = NoDatabase()
    methods = ('maintain_managed_files', 'maintain_prediction_provenance',
               'collect_musical_profiles', 'collect_embeddings',
               'maintain_runtime_history')
    store.retention = Mock(spec=methods)
    for method in methods[:-1]:
        getattr(store.retention, method).return_value = 0
    store.retention.maintain_managed_files.side_effect = [OSError('temporarily busy'), 2]
    store.retention.maintain_runtime_history.side_effect = [
        {'credits': 1, 'modes': 0}, {'credits': 0, 'modes': 0}]
    clock, dispatched = [100], []

    def execute(name, target, *args, **kwargs):
        dispatched.append(name)
        if name == 'Vibe prediction accuracy':
            return SimpleNamespace(pending=False)
        if name in ('derived history retirement', 'served evidence retention'):
            # These services have their own repository-double owners below.
            return {'pending': False}
        return target(*args, **kwargs)

    retention = Retention(store, lambda: 123, logging.getLogger(__name__),
                          execute=execute, monotonic=lambda: clock[0])
    assert retention.run() == 105
    files = retention.progress['managed file lifecycle']
    runtime = retention.progress['runtime history retirement']
    assert files.failures == 1 and files.pending
    assert runtime.pending and not runtime.failures
    assert dispatched[0] == 'Vibe prediction accuracy'
    assert len(dispatched) == 8
    for method in methods:
        getattr(store.retention, method).assert_called_once_with(123)

    clock[0] = 104
    assert retention.run() == 105 and len(dispatched) == 8
    clock[0] = 105
    assert retention.run() == 400
    assert dispatched[8:] == ['managed file lifecycle', 'runtime history retirement']
    assert files.result == 2 and not files.failures and not files.pending
    assert not runtime.pending and not runtime.failures
    assert files.retry_at == runtime.retry_at == 405


@pytest.mark.parametrize('paused_first', [False, True])
def test_gc_dispatch_uses_recovery_repository_and_resumes_daily_cadence(no_sqlite, monkeypatch, paused_first):
    import threading
    from yt_playlist.core.worker_coordinator import Again
    from yt_playlist.library import playlist_gc_retry
    from yt_playlist.library import generated_acquisition as playlist_generated
    from yt_playlist.rec import discover, rec_worker

    store = NoDatabase()
    store.activity_paused = paused_first
    store.maintenance_diagnostics = Mock(flush=lambda: None)
    store.retention = Mock(spec=['maintain_collection_recovery', 'collection_recovery_pending'])
    store.retention.maintain_collection_recovery.return_value = 0
    store.retention.collection_recovery_pending.side_effect = [True, False]
    monkeypatch.setattr(playlist_gc_retry, 'next_retry_at', lambda owner: None)
    collections = []
    monkeypatch.setattr(playlist_generated, 'gc_generated_playlists',
                        lambda *args, **kwargs: collections.append(args[2]) or [])
    discoveries = []
    monkeypatch.setattr(discover, 'gc_discovery',
                        lambda ctx, now: discoveries.append(now) or {})
    clock = [5 if paused_first else 0]
    worker = rec_worker.RecWorker.__new__(rec_worker.RecWorker)
    worker.ctx = SimpleNamespace(store=store, client_provider=lambda: {1: object()},
                                now_fn=lambda: clock[0], logger=logging.getLogger(__name__))
    worker.work, worker._stop = Activity(), threading.Event()
    worker._lock, worker._ticker_started, worker.enabled, worker._scheduled = threading.Lock(), False, True, set()
    worker.discovery_tick_s, worker.groom_interval_s = 1800, 60
    worker.gc_initial_s, worker.gc_tick_s = 0, 86400
    worker.projections = SimpleNamespace(poll=lambda: None)
    turns = {}
    monkeypatch.setattr(worker.work, 'schedule', lambda name, target, **kw: turns.setdefault(name, (target, kw)))
    worker.start_ticker()
    recovery_turn, recovery_kw = turns['rec: collection recovery']
    gen_turn, gen_kw = turns['rec: generated collection']
    disc_turn, disc_kw = turns['rec: discovery collection']
    assert recovery_kw['interval'] == 86400 and gen_kw['interval'] == 86400 and disc_kw['interval'] == 86400
    if paused_first:
        store.activity_paused = False
    first = recovery_turn()
    second = recovery_turn()
    assert isinstance(first, Again) and first.after == 60
    assert isinstance(second, Again) and second.after == 86400
    gen_turn()
    disc_turn()
    assert store.retention.maintain_collection_recovery.call_args_list == [(), ()]
    assert store.retention.collection_recovery_pending.call_args_list == [(), ()]
    assert discoveries == [5 if paused_first else 0]
    assert collections == discoveries
    assert not worker.work.active


def test_evidence_retention_enters_repository_protection_at_final_deletion(no_sqlite, monkeypatch):
    store = NoDatabase()
    store.choice_capture = Mock(spec=['artifacts', 'opportunities'])
    store.choice_capture.artifacts.return_value = {'inventory-artifact'}
    store.choice_capture.opportunities.return_value = {'inventory-opportunity'}
    store.settings = Mock(spec=['get_setting'])
    store.settings.get_setting.return_value = None
    store.evidence_files = Mock(maintenance_state=Mock(return_value={'phase': 'retention'}))
    store.group_evidence = Mock(roots_complete=Mock(return_value=True))
    reader = NoDatabase()
    reader.settings = Mock(get_setting=Mock(return_value=None))
    reader.rec_proposals = Mock(get_proposals=Mock(return_value={}))
    cache_reads = []

    def cached(owner, surface):
        assert owner is reader and surface == 'album_prepared'
        cache_reads.append(surface)
        return {'context': {'artifact': surface + '-artifact'}}

    reader.rec_proposals.get_proposals.side_effect = lambda surface: (cached(reader, surface)
        if surface == 'album_prepared' else {})
    reader.radio_checkpoints = Mock(load=Mock(return_value=({}, 0)))
    reading = []

    @contextmanager
    def committed_inputs():
        reading.append(True)
        try:
            yield reader
        finally:
            reading.pop()

    store.read_view = committed_inputs
    reader.model_selection = Mock(
        active_run_id=Mock(return_value=None),
        retained_pair_artifacts=Mock(return_value=([], [])),
        selection_runs=Mock(return_value=[]))
    ledger = Mock(byte_budget=1024)
    store.rec_ledger = Mock(evidence=Mock(return_value=ledger))
    events = []

    @contextmanager
    def protection(capture):
        assert capture is store.choice_capture
        events.append('protected')
        try:
            yield {'late-artifact'}, {'late-opportunity'}
        finally:
            events.append('released')

    store.album_feedback = Mock(protection=Mock(side_effect=protection))

    def maintain(cutoff, *, pending_protection, **options):
        assert not events and not reading
        assert options['protected_artifacts'] == {'inventory-artifact', 'album_prepared-artifact'}
        assert options['protected_opportunities'] == {'inventory-opportunity'}
        with pending_protection() as (artifacts, opportunities):
            assert artifacts == {'late-artifact'} and opportunities == {'late-opportunity'}
            events.append('final pin check and deletion')
        return {'retained': 1}

    ledger.maintain.side_effect = maintain

    assert choice_evidence._maintain_storage(store, 1_800_000_000) == {'retained': 1}
    assert events == ['protected', 'final pin check and deletion', 'released']
    assert cache_reads == ['album_prepared']
    store.album_feedback.protection.assert_called_once_with(store.choice_capture)
