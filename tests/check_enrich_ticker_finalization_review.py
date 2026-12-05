"""Independent checks through the recurring enrichment admission and real waterfall."""
from functools import partial
import logging
from threading import Event, get_ident
import time
from types import SimpleNamespace

import pytest

from yt_playlist.core.activity import Activity
from yt_playlist.enrich.enrich_worker import EnrichWorker
from yt_playlist.providers import enrichment
from yt_playlist.providers.base import EnrichmentResult, LookupUnavailable
from yt_playlist.providers.waterfall import run_waterfall


@pytest.mark.parametrize('answer', ['found', 'no-match', 'temporary-failure'])
def test_recurring_enrichment_preserves_results_and_resumes_pending_provider(
        file_backed_store, monkeypatch, caplog, record_property, answer):
    store = file_backed_store
    now = [time.time()]
    sources = ['review-first', 'review-later']
    track_ids = [store.tracks.upsert_track(source, title, 'Review Artist',
                 thumbnail='https://example.invalid/retained-cover.jpg', duration_s=180,
                 created_at=now[0] - 1)
                 for source, title in zip(sources, ['First Song', 'Later Song'])]
    recording_ids = [store.tracks.catalog_subject(tid)['recording_id'] for tid in track_ids]
    enrichment.save_config(store, [{'name': row['name'],
        'enabled': row['name'] in ('musicbrainz', 'itunes')}
        for row in enrichment.load_config(store)])
    acquired, publications = [], []
    connected = [answer != 'temporary-failure']
    current = [None]

    class Provider:
        def __init__(self, name):
            self.name = name

        def available(self, _store):
            return True

        def tripped(self):
            return False

        def probe(self, track, _store):
            acquired.append((self.name, track['id'],
                store.conn.execute('PRAGMA query_only').fetchone()[0],
                current[0].coordinator.current, get_ident()))
            if self.name == 'musicbrainz':
                return EnrichmentResult(self.name, {'year': '1997'})
            if not connected[0]:
                raise LookupUnavailable('Controlled temporary provider failure')
            return EnrichmentResult(self.name,
                {} if answer == 'no-match' else {'label': 'Independent Review Label'})

    registry = {name: Provider(name) for name in ('musicbrainz', 'itunes')}
    for repository, method in ((store.enrichment_state.repository, 'store_attempt'),
                               (store.enrichment_queue.repository, 'mark_recordings_enriched')):
        original = getattr(repository, method)

        def observe(*args, _original=original, _method=method, **kwargs):
            publications.append((_method,
                store.conn.execute('PRAGMA query_only').fetchone()[0],
                current[0].coordinator.current, get_ident()))
            return _original(*args, **kwargs)

        monkeypatch.setattr(repository, method, observe)

    def start():
        work = Activity()
        work.coordinator.writer = store
        current[0] = work
        ctx = SimpleNamespace(store=store, work=work, now_fn=lambda: now[0],
                              logger=logging.getLogger('enrichment-review'))
        worker = EnrichWorker(ctx, idle_sleep_s=.02,
            waterfall_fn=partial(run_waterfall, registry=registry))
        idle = Event()
        original_activity = worker._update_activity

        def observe_activity(**values):
            original_activity(**values)
            if (values.get('state') == 'waiting' and
                    values.get('text', '').startswith('Waiting for usable metadata')):
                idle.set()

        monkeypatch.setattr(worker, '_update_activity', observe_activity)
        worker.start_ticker()
        return work, worker, idle

    def stop(work, worker):
        worker.shutdown()
        work.close_admission()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)

    work, worker, idle = start()
    try:
        assert idle.wait(10), 'The recurring worker did not exhaust its currently eligible work'
        assert work.wait(5)
    finally:
        stop(work, worker)

    states = [store.enrichment_state.enrichment_provider_state(rid, include_previous=True)
              for rid in recording_ids]
    details = [store.tracks.track_detail(source) for source in sources]
    record_property('initial_provider_states', states)
    record_property('initial_current_cycle_provider_states', [
        store.enrichment_state.enrichment_provider_state(rid)
        for rid in recording_ids])
    record_property('initial_provider_rows', [dict(row) for row in store.conn.execute(
        'SELECT recording_id,provider,cycle,status,at,retry_at,queued FROM enrichment_provider_state')])
    record_property('initial_saved_years', [row['mb_year'] for row in details])
    record_property('initial_calls', list(acquired))
    record_property('initial_cooldowns', store.enrichment_state.enrichment_cooldowns())
    assert all(row['mb_year'] == '1997' for row in details)
    assert all(state['musicbrainz']['status'] == 'found' for state in states)
    assert [row[:2] for row in acquired if row[0] == 'musicbrainz'] == [
        ('musicbrainz', tid) for tid in track_ids]

    if answer == 'temporary-failure':
        assert states[0]['itunes']['status'] == 'retry'
        assert all(row['first_enriched_at'] is None for row in details)
        assert store.enrichment_reports.queue_remaining() == 2
        assert all(row['label'] is None for row in details)
        assert all(state['itunes']['status'] == 'retry' for state in states)
        retry_at = max(state['itunes']['retry_at'] for state in states)
        assert retry_at > now[0]
        calls_before_restart = list(acquired)
        work, worker, idle = start()
        try:
            assert idle.wait(10)
            assert work.wait(5)
            assert acquired == calls_before_restart
            assert store.enrichment_state.enrichment_provider_state(recording_ids[0])['itunes']['retry_at'] == retry_at
            connected[0], now[0] = True, retry_at
            idle.clear()
            worker.trigger()
            assert idle.wait(10), 'The retained queue did not finish after provider recovery'
            assert work.wait(5)
        finally:
            stop(work, worker)
        assert [row[:2] for row in acquired if row[0] == 'musicbrainz'] == [
            ('musicbrainz', tid) for tid in track_ids]
        assert [row[1] for row in acquired if row[0] == 'itunes'] == track_ids * 2
        record_property('retained_retry_at', retry_at)

    final_states = [store.enrichment_state.enrichment_provider_state(rid, include_previous=True)
                    for rid in recording_ids]
    final_details = [store.tracks.track_detail(source) for source in sources]
    assert all(state['itunes']['status'] == ('no_match' if answer == 'no-match' else 'found')
               for state in final_states)
    assert all(row['label'] == (None if answer == 'no-match' else 'Independent Review Label')
               for row in final_details)
    assert all(row['first_enriched_at'] is not None and row['mb_year'] == '1997'
               for row in final_details)
    assert store.enrichment_reports.queue_remaining() == 0
    assert all(row[2:4] == (1, True) for row in acquired)
    assert publications and all(row[1:3] == (0, True) for row in publications)
    assert not [record.getMessage() for record in caplog.records if record.exc_info]
    record_property('entry_point', 'EnrichWorker.start_ticker -> Activity.schedule -> _turn -> real run_waterfall')
    record_property('provider_phases', acquired)
    record_property('publication_phases', publications)
    record_property('final_provider_states', final_states)
    record_property('final_saved_fields', [(row['title'], row['mb_year'], row['label'])
                                         for row in final_details])
