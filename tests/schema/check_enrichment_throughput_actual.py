"""Queue cost and deferred-priority recovery on a private actual-library snapshot."""
from contextlib import closing
from functools import partial
from hashlib import sha256
import json
import logging
from pathlib import Path
from platform import python_version
from time import perf_counter, time
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.enrich.enrich_worker import EnrichWorker
from yt_playlist.providers import enrichment
from yt_playlist.providers.base import EnrichmentResult
from yt_playlist.providers.waterfall import run_waterfall
from yt_playlist.repos import enrichment_queue, enrichment_state
from yt_playlist.repos.catalog_query import ENRICHMENT_TRACKS_SQL, enrichment_recordings_sql
from yt_playlist.repos.recording_library import ENRICHMENT_SQL


def test_actual_enrichment_throughput(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time()
        scope = {row[0] for row in store.conn.execute(ENRICHMENT_SQL)}
        projected = {row[0] for row in store.conn.execute(
            f'SELECT recording_id FROM ({ENRICHMENT_TRACKS_SQL})')}
        assert scope == projected and scope
        keys = [row[0] for row in store.conn.execute(
            f'SELECT identity_key FROM ({ENRICHMENT_TRACKS_SQL}) '
            "WHERE genre IS NULL OR genre='' OR mb_year IS NULL OR mb_year='' LIMIT 95")]
        outside = store.conn.execute(
            f'SELECT identity_key FROM recordings WHERE id NOT IN (SELECT recording_id FROM ({ENRICHMENT_SQL})) '
            'AND redirect_recording_id IS NULL LIMIT 1').fetchone()
        assert outside is not None
        keys.append(outside[0])
        providers = [row[0] for row in store.conn.execute(
            "SELECT provider FROM enrichment_provider_config WHERE status='available' ORDER BY provider")]
        assert providers
        report.update(python=python_version(), scoped_recordings=len(scope),
            priority_keys=len(keys), outside_key_excluded=outside[0], providers=providers,
            source_sha256={str(source): sha256(source.read_bytes()).hexdigest() for source in (
                Path(enrichment_queue.__file__), Path(enrichment_state.__file__))})

        def measure(*, batched):
            started = perf_counter()
            coverage = (store.enrichment_state.repository.missing_provider_coverages(providers, limit=64)
                        if batched else {provider: store.enrichment_state.repository.missing_provider_coverage(
                            provider, after_id=0, limit=64) for provider in providers})
            coverage_seconds = perf_counter() - started
            started = perf_counter()
            priority = store.enrichment_queue.priority_enrich_batch(
                keys, 24, now - 3600, providers=providers, now=now)
            return coverage, priority, {'coverage_seconds': coverage_seconds,
                                      'priority_seconds': perf_counter() - started}

        # Reproduce the two previous full-scope reads while keeping the fixed
        # retry predicate identical. Compare outputs, rather than faster counts.
        with monkeypatch.context() as old:
            old.setattr(enrichment_state, '_ENRICHMENT_SUBJECT',
                        enrichment_recordings_sql('SELECT r.id,r.identity_key'))
            old.setattr(enrichment_queue, 'enrichment_tracks_sql', lambda _: ENRICHMENT_TRACKS_SQL)
            old_coverage, old_priority, report['before'] = measure(batched=False)
        coverage, priority, report['after'] = measure(batched=True)
        assert coverage == old_coverage
        assert priority == old_priority
        assert all(track['identity_key'] != outside[0] for track in priority)
        report.update(coverage_candidates={name: len(rows) for name, rows in coverage.items()},
                      priority_recordings=[track['recording_id'] for track in priority],
                      identical_selection_results=True)
        report_file('enrichment-throughput.json').write_text(json.dumps(report, indent=2) + '\n')


def test_actual_deferred_priority_recovery(monkeypatch):
    report = {'entry_point': 'EnrichWorker.drain_once; real Library and Discovery memberships'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time()
        # Exercise the normal worker on real memberships, histories and saved
        # provider files. Only the provider transport is controlled; a completed
        # empty answer is a confirmed miss, never invented metadata.
        scoped_target = enrichment_queue.enrichment_tracks_sql(
            'SELECT id,identity_key FROM recordings WHERE id=2')
        target = store.conn.execute(f'SELECT * FROM ({scoped_target}) '
            "WHERE first_enriched_at IS NOT NULL AND (genre IS NULL OR genre='' OR mb_year IS NULL OR mb_year='')").fetchone()
        assert target is not None
        target = dict(target)
        clock, calls = [now], []

        class Provider:
            def __init__(self, name):
                self.name = name

            def available(self, _store):
                return True

            def tripped(self):
                return False

            def probe(self, track, _store):
                calls.append((self.name, track['recording_id']))
                return EnrichmentResult(self.name, {})

        registry = {item['name']: Provider(item['name']) for item in enrichment.PROVIDERS}
        enrichment.save_config(store, [dict(name=name, enabled=name == 'musicbrainz') for name in registry])
        configuration = enrichment.provider_configuration(store, registry)
        store.enrichment_state.reconcile_provider_configuration(configuration)
        store.enrichment_state.record_enrichment_attempt(target['identity_key'], 'musicbrainz', {},
            retry=True, now=now, video_id=target['video_id'], error='controlled provider outage')
        store.enrichment_state.repository.queue_provider_jobs(target['recording_id'], ['musicbrainz'])
        deadline = now + 30
        original_history = store.conn.execute('SELECT enrichment_run_history FROM recordings WHERE id=?',
                                              (target['recording_id'],)).fetchone()[0]

        def worker(selected_store):
            ctx = SimpleNamespace(store=selected_store, now_fn=lambda: clock[0],
                logger=logging.getLogger(__name__), rec_worker=SimpleNamespace(trigger_content_update=lambda _keys: None))
            result = EnrichWorker(ctx, waterfall_fn=partial(run_waterfall, registry=registry))
            result.prioritize([target['identity_key']])
            return result

        clock[0] = now + 1
        expected = store.enrichment_queue.next_enrich_batch(1, providers=['musicbrainz'], now=clock[0])
        assert expected and expected[0]['recording_id'] != target['recording_id']
        started = perf_counter()
        report['drain_results'] = [worker(store).drain_once(limit=1)]
        report['first_worker_seconds'] = perf_counter() - started
        report['worker_calls'] = list(calls)
        report_file('enrichment-throughput.json').write_text(json.dumps(report, indent=2) + '\n')
        # A drain may also visit a conflict subject. Its return value is not a
        # count of ordinary recordings; inspect actual requests and saved state.
        assert calls == [('musicbrainz', expected[0]['recording_id'])]
        ordinary = store.enrichment_state.enrichment_provider_state(
            expected[0]['recording_id'], include_previous=True)['musicbrainz']
        assert ordinary['status'] == 'no_match' and not ordinary['queued']
        assert store.conn.execute('SELECT enrichment_run_history FROM recordings WHERE id=?',
                                  (target['recording_id'],)).fetchone()[0] == original_history

    reopened = Store(path)
    with closing(reopened.conn):
        reopened.init_schema()
        expected = reopened.enrichment_queue.next_enrich_batch(1, providers=['musicbrainz'], now=clock[0])
        assert expected and expected[0]['recording_id'] != target['recording_id']
        recovered = worker(reopened)
        report['drain_results'].append(recovered.drain_once(limit=1))
        report['worker_calls'] = list(calls)
        report_file('enrichment-throughput.json').write_text(json.dumps(report, indent=2) + '\n')
        assert calls[-1] == ('musicbrainz', expected[0]['recording_id'])
        ordinary = reopened.enrichment_state.enrichment_provider_state(
            expected[0]['recording_id'], include_previous=True)['musicbrainz']
        assert ordinary['status'] == 'no_match' and not ordinary['queued']
        pending = reopened.enrichment_state.enrichment_provider_state(target['recording_id'])['musicbrainz']
        assert pending['queued'] == 1 and pending['retry_at'] == deadline
        clock[0] = deadline
        report['drain_results'].append(recovered.drain_once(limit=1))
        report['worker_calls'] = list(calls)
        report_file('enrichment-throughput.json').write_text(json.dumps(report, indent=2) + '\n')
        assert calls[-1] == ('musicbrainz', target['recording_id'])
        current = reopened.enrichment_state.enrichment_provider_state(target['recording_id'], include_previous=True)
        assert current['musicbrainz']['status'] == 'no_match' and not current['musicbrainz']['queued']
        history = json.loads(reopened.conn.execute('SELECT enrichment_run_history FROM recordings WHERE id=?',
                                                  (target['recording_id'],)).fetchone()[0])
        assert history[:-1] == json.loads(original_history)
        assert history[-1][1] == pytest.approx(deadline, rel=0, abs=.00001)
        report.update(controlled_provider='musicbrainz: confirmed misses only',
            deferred_recording=target['recording_id'], deferred_title=target['title'],
            worker_calls=calls, retained_deadline=deadline, recovered_after_restart=True)
    report_file('enrichment-throughput.json').write_text(json.dumps(report, indent=2) + '\n')
