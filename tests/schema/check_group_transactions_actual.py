"""Force provider/final grooming transactions to overlap on a private Library."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import closing
import json
from threading import Event
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.rec import group_graph, live_group_worker


@pytest.mark.parametrize('provider_first', [True, False], ids=['provider-first', 'charge-first'])
def test_published_grooming_charge_and_provider_completion_serialize(monkeypatch, provider_first):
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed Library snapshot')
    store = Store(path)
    with closing(store.conn) as conn:
        store.init_schema()
        subject = conn.execute('SELECT recording_id,provider FROM enrichment_provider_state '
                               'WHERE queued=1 ORDER BY recording_id,provider LIMIT 1').fetchone()
        assert subject, 'Requires an actual queued provider subject'
        recording_id, provider = subject
        previous = group_graph._cursor(store)
        now = max(time.time(), previous.get('window_at', 0) + group_graph.GROOM_INTERVAL)
        boundary, start_charge, charging = Event(), Event(), Event()
        transaction_open, release_transaction, provider_started = Event(), Event(), Event()
        execute, charge = conn.execute, group_graph.record_groom_runtime

        def charge_after_publication(*args):
            boundary.set()
            assert start_charge.wait(60)
            charging.set()
            return charge(*args)

        def pause_transaction(sql, parameters=()):
            provider_write = sql.startswith('DELETE FROM enrichment_provider_state')
            runtime_write = (charging.is_set() and sql.startswith('INSERT INTO settings')
                             and parameters[0] == group_graph.GROOM_CURSOR)
            if (provider_first and provider_write) or (not provider_first and runtime_write):
                transaction_open.set()
                assert release_transaction.wait(10)
            return execute(sql, parameters)

        def complete_provider():
            provider_started.set()
            store.enrichment_state.repository.finish_provider_job(recording_id, provider)

        monkeypatch.setattr(group_graph, 'record_groom_runtime', charge_after_publication)
        monkeypatch.setattr(conn, 'execute', pause_transaction)
        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=2) as workers:
            groom = workers.submit(live_group_worker.groom_batch, store, now)
            try:
                assert boundary.wait(60)
                # The real batch has returned from its publication. Its final
                # accounting must preserve that cursor while another writer runs.
                published = group_graph._cursor(store)
                assert published['at'] == now
                assert published != previous
                if provider_first:
                    completion = workers.submit(complete_provider)
                    assert transaction_open.wait(10)
                    start_charge.set()
                    assert charging.wait(10)
                    with pytest.raises(TimeoutError):
                        groom.result(timeout=.1)
                else:
                    start_charge.set()
                    assert transaction_open.wait(10)
                    completion = workers.submit(complete_provider)
                    assert provider_started.wait(10)
                    with pytest.raises(TimeoutError):
                        completion.result(timeout=.1)
            finally:
                start_charge.set()
                release_transaction.set()
            assert groom.result(timeout=10)
            completion.result(timeout=10)

        cursor = group_graph._cursor(store)
        assert all(cursor[key] == published[key] for key in ('after', 'cycle', 'at'))
        assert cursor['window_at'] == now and cursor['runtime'] > 0
        state = conn.execute('SELECT status,queued FROM enrichment_provider_state '
                             'WHERE recording_id=? AND provider=?', (recording_id, provider)).fetchone()
        assert state is None or (state['status'] != 'queued' and state['queued'] == 0)
        assert not conn.in_transaction
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()
        evidence.update(provider_first=provider_first, recording_id=recording_id, provider=provider,
                        published_cursor=published, charged_cursor=cursor,
                        provider_state=dict(state) if state else None,
                        seconds=time.perf_counter() - started)
        report_file('group-provider-transactions.json').write_text(json.dumps(evidence, indent=2) + '\n')
