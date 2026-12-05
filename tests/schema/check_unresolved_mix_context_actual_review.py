"""Check explicit Library mix labels independently of playback availability."""

from contextlib import closing
from datetime import datetime, timezone
import json
import logging
from math import ceil
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.repos import catalog_grooming, worker_settings
from yt_playlist.repos.catalog_query import enrichment_recordings_sql


EXPECTED = {3934: 'mixed', 6707: 'unmixed'}


def _sources(conn):
    return [dict(row) for row in conn.execute('''
        SELECT id,recording_id,source_type,video_id,orig_title,album,
               mix_context,metadata_corrected_fields
        FROM track_sources WHERE id IN (3934,6707) ORDER BY id
    ''')]


def test_explicit_unresolved_library_labels_survive_a_normal_cycle_and_restart():
    report = {'entry_point': 'RecWorker._poll_catalog_groom',
              'limits': 'Private actual-library snapshot; accelerated poll delay; '
                        'no provider, playback or rendered UI observation'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    store = Store(path)
    worker = None
    try:
        store.init_schema()
        scope = {row['recording_id']: dict(row)
                 for row in store.conn.execute(enrichment_recordings_sql())
                 if row['recording_id'] in EXPECTED}
        assert set(scope) == set(EXPECTED)
        assert all(row['in_library'] for row in scope.values())
        before = _sources(store.conn)
        assert {row['id'] for row in before} == set(EXPECTED)
        assert all(row['source_type'] == 'unresolved' and row['video_id'] is None
                   and not json.loads(row['metadata_corrected_fields']).get('mix_context')
                   for row in before)
        checkpoint = json.loads(worker_settings.read(store.conn, catalog_grooming.STATE, '{}'))
        now = max(datetime.now(timezone.utc).timestamp(), checkpoint.get('next_at', 0) + 1)
        context = SimpleNamespace(store=store, client_provider=dict, now_fn=lambda: now,
                                  logger=logging.getLogger('unresolved-mix-label-review'))
        worker = RecWorker(context)
        counts = dict(store.conn.execute('''
            SELECT 'recordings',COUNT(*) FROM recordings
            UNION ALL SELECT 'sources',COUNT(*) FROM track_sources
        '''))
        cycle_bound = sum(ceil(count / catalog_grooming.BATCH_SIZE)
                          for count in counts.values()) + 4
        report.update(scope=scope, before=before, checkpoint_before=checkpoint,
                      cycle_time=now, population=counts, derived_cycle_bound=cycle_bound)
        batches = []
        # A refreshed baseline may retain an in-progress sweep already beyond
        # these sources. Finish it, then exercise the next scheduled full pass;
        # do not reset its saved cursor to manufacture repair progress.
        cycles = 2 if checkpoint.get('source_cursor', 0) else 1
        for cycle in range(cycles):
            if cycle:
                now = state['next_at']
                report['next_cycle_time'] = now
            while store.tracks.catalog_groom_due(now):
                # Accelerate the scheduler's five-second admission delay only.
                worker._catalog_groom_check = 0
                worker._poll_catalog_groom()
                state = json.loads(worker_settings.read(store.conn, catalog_grooming.STATE, '{}'))
                batches.append(state)
                report['batch_checkpoints'] = batches
                report_file('unresolved-mix-labels.json').write_text(json.dumps(report, indent=2))
                assert len(batches) <= cycle_bound * cycles, 'Population-bounded cycles must finish'
        after = _sources(store.conn)
        report.update(after=after, checkpoint_after=batches[-1],
                      observed_at=datetime.now(timezone.utc).isoformat())
        with closing(Store(path).conn) as restarted:
            report['after_restart'] = _sources(restarted)
            assert report['after_restart'] == after
            assert not catalog_grooming.due(restarted, now)
        assert [(row['id'], row['recording_id'], row['video_id']) for row in before] == [
            (row['id'], row['recording_id'], row['video_id']) for row in after]
        assert {row['id']: row['mix_context'] for row in after} == EXPECTED
    finally:
        if worker is not None:
            worker.preparation.close()
        report_file('unresolved-mix-labels.json').write_text(json.dumps(report, indent=2))
        store.conn.close()
