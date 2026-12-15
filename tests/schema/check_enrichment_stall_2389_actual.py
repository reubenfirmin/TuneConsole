"""Actual-library checks for #2389 repeat-enrichment stall recovery and #2603 dedupe query."""
import logging
from types import SimpleNamespace
import time

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.composition.store import Store
from yt_playlist.enrich.enrich_worker import EnrichWorker
from yt_playlist.providers import enrichment
from yt_playlist.providers.base import EnrichmentResult
from yt_playlist.providers.enrichment_attempts import SUSTAINED_OUTAGE_FAILURES
from yt_playlist.providers.waterfall import REGISTRY, run_waterfall


def test_actual_library_resweep_advances_under_degraded_provider_and_dedupe_scans_cleanly():
    path = managed_database()
    if path is None:
        pytest.skip('Run through scripts/test-library.py')

    store = Store(path)
    try:
        t0 = time.perf_counter()
        store.init_schema()
        print(f'init_schema: {time.perf_counter() - t0:.2f}s', flush=True)
        conn = store.conn

        # 1. Exercise #2603 candidate scan against real Library + Discovery catalog.
        started = time.perf_counter()
        snapshot = store.tracks.repository.duplicate_recording_candidates(after_id=0, bucket_limit=50)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        print(f'dedupe_candidates: {elapsed_ms:.1f}ms buckets={len(snapshot["buckets"])}', flush=True)
        assert isinstance(snapshot['buckets'], list)
        assert elapsed_ms < 2000.0

        # 2. Verify #2389 repeat-enrichment advances on real stale library recordings when a
        # provider enters sustained cooldown, even with stranded queued=1 / completed-cycle rows.
        max_ts = float(conn.execute(
            'SELECT COALESCE(MAX(last_enriched_at), MAX(first_enriched_at), 1765000000.0) FROM recordings'
        ).fetchone()[0])
        clock = [max_ts + 45 * 86400]
        stale_before = clock[0] - 30 * 86400

        fake_mb = SimpleNamespace(
            name='musicbrainz', available=lambda s: True, tripped=lambda: False,
            probe=lambda t, s: (_ for _ in ()).throw(AssertionError('should skip cooled-down MB')))
        fake_deezer = SimpleNamespace(
            name='deezer', available=lambda s: True, tripped=lambda: False,
            probe=lambda t, s: EnrichmentResult('deezer', {'genre': 'Electronic'}))
        registry = {**REGISTRY, 'musicbrainz': fake_mb, 'deezer': fake_deezer}
        enrichment.save_config(store, [
            {'name': p['name'], 'enabled': p['name'] in ('musicbrainz', 'deezer')}
            for p in enrichment.PROVIDERS
        ])
        store.enrichment_state.reconcile_provider_configuration(
            enrichment.provider_configuration(store, registry))
        for _ in range(SUSTAINED_OUTAGE_FAILURES):
            store.enrichment_state.defer_integration(
                'musicbrainz', now=clock[0], retry_after=clock[0] + 300.0, error='MusicBrainz HTTP 503')

        providers = ['musicbrainz', 'deezer']
        t1 = time.perf_counter()
        initial_batch = store.enrichment_queue.resweep_batch(20, stale_before, providers=providers, now=clock[0])
        print(f'initial resweep_batch: {time.perf_counter() - t1:.2f}s count={len(initial_batch)}', flush=True)
        assert initial_batch
        target = initial_batch[0]
        rec_id = target['recording_id']
        store.enrichment_state.repository.queue_provider_jobs(rec_id, ['musicbrainz'])
        assert 'musicbrainz' in store.enrichment_state.enrichment_provider_jobs(rec_id)

        # Resweep still selects rec_id without blocking on degraded musicbrainz queued=1.
        t2 = time.perf_counter()
        batch = store.enrichment_queue.resweep_batch(20, stale_before, providers=providers, now=clock[0])
        print(f'degraded resweep_batch: {time.perf_counter() - t2:.2f}s count={len(batch)}', flush=True)
        target_items = [item for item in batch if item['recording_id'] == rec_id]
        assert len(target_items) == 1

        # Drain the stale recording using offline fake providers; completion stamps without spinning.
        pre_runs = conn.execute(
            'SELECT COUNT(*) FROM recording_enrichment_runs WHERE recording_id=?', (rec_id,)
        ).fetchone()[0]
        ctx = SimpleNamespace(
            store=store, now_fn=lambda: clock[0], logger=logging.getLogger(__name__),
            rec_worker=SimpleNamespace(trigger_content_update=lambda keys: None),
        )
        worker = EnrichWorker(
            ctx, waterfall_fn=lambda s, *a, **kw: run_waterfall(s, *a, registry=registry, **kw),
        )
        completed = worker._run_batch(
            target_items, 'refresh', lambda: False, lambda **kw: None,
        )
        assert rec_id in completed
        post_runs = conn.execute(
            'SELECT COUNT(*) FROM recording_enrichment_runs WHERE recording_id=?', (rec_id,)
        ).fetchone()[0]
        assert post_runs == pre_runs + 1
        assert all(item['recording_id'] != rec_id for item in store.enrichment_queue.resweep_batch(
            20, stale_before, providers=providers, now=clock[0]))
    finally:
        store.conn.close()
