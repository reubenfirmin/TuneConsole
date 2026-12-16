"""Serving-ledger maintenance stays bounded without discarding retained facts."""
from concurrent.futures import ThreadPoolExecutor
import threading

from yt_playlist.repos.rec_ledger import RETENTION_BATCH_SIZE
from yt_playlist.rec import scorecard


def _impressions(store, requests):
    with store.conn:
        store.conn.executemany(
            'INSERT INTO rec_served_impressions(request_id,surface,lane,identity_key,rank,policy_kind,'
            'diagnostic_expired,ranker,served_at) VALUES (?,\'home\',\'comfort\',\'song\',1,\'live\',1,?,?)', requests)


def test_retention_batches_converge_and_preserve_cutoff_facts(store):
    count = RETENTION_BATCH_SIZE * 2 + 17
    _impressions(store, [(f'old-{n}', None, 10) for n in range(count)] +
                 [('boundary', 'comfort', 50)])
    with store.conn:
        store.conn.executemany(
            "INSERT INTO rec_response_events(event_id,kind,identity_key,at) VALUES (?,'open','song',?)",
            [(f'old-{n}', 10) for n in range(count)] + [('boundary', 50)])

    def prune():
        store.rec_ledger.record_served_impressions('prune', 'home', [], 100, prune_before=50)

    prune()
    assert store.conn.execute('SELECT COUNT(*) FROM rec_served_impressions').fetchone()[0] == count + 1 - RETENTION_BATCH_SIZE
    assert store.conn.execute('SELECT COUNT(*) FROM rec_response_events').fetchone()[0] == count + 1 - RETENTION_BATCH_SIZE
    for _ in range(4):
        prune()
    assert [r[0] for r in store.conn.execute('SELECT request_id FROM rec_served_impressions')] == ['boundary']
    assert [r[0] for r in store.conn.execute('SELECT event_id FROM rec_response_events')] == ['boundary']
    impression = store.conn.execute('SELECT id FROM rec_served_impressions').fetchone()[0]
    retained = scorecard.served_recommendation(store, impression)
    assert retained['identity_key'] == 'song'
    assert retained['provenance']['ranker'] == 'comfort'


def test_insertion_releases_serving_lock_before_cleanup(store, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = store.rec_ledger._prune_impression_batch

    def paused(before):
        entered.set()
        assert release.wait(3)
        original(before)

    monkeypatch.setattr(store.rec_ledger, '_prune_impression_batch', paused)
    with ThreadPoolExecutor(2) as pool:
        maintenance = pool.submit(store.rec_ledger.record_served_impressions,
                                  'request', 'home', [{'key': 'song', 'rank': 1}], 100, 50)
        try:
            assert entered.wait(2)
            assert pool.submit(store.settings.get_setting, 'ui-check').result(1) is None
            assert store.conn.execute('SELECT request_id FROM rec_served_impressions').fetchone()[0] == 'request'
        finally:
            release.set()
            maintenance.result(3)


def test_bounded_cleanup_does_not_scan_unexpired_impressions(store):
    _impressions(store, [('kept', None, 100)])

    def work():
        steps = [0]
        def progress():
            steps[0] += 100
            return 0
        store.conn.set_progress_handler(progress, 100)
        try:
            store.rec_ledger.record_served_impressions('prune', 'home', [], 101, prune_before=50)
        finally:
            store.conn.set_progress_handler(None, 0)
        return steps[0]

    small = work()
    _impressions(store, [(f'unrelated-{n}', None, 100) for n in range(3000)])
    large = work()
    assert large <= small * 2 + 500
