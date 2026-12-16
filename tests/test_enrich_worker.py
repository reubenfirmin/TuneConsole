"""EnrichWorker drain logic, exercised synchronously via drain_once with a fake waterfall."""
import logging
from yt_playlist.core import sqlite as sqlite3
from tests.enrichment_support import complete_entries, seed_enrichment
from functools import partial
from types import SimpleNamespace

import pytest
from unittest.mock import Mock

from yt_playlist.enrich.enrich_worker import EnrichWorker
from yt_playlist.providers.base import EnrichmentResult
from yt_playlist.providers.waterfall import run_waterfall
from yt_playlist.core.worker_coordinator import finalize


@pytest.fixture(autouse=True)
def close_workers(monkeypatch):
    workers = []
    original = EnrichWorker.__init__
    def initialize(self, *args, **kwargs):
        original(self, *args, **kwargs)
        workers.append(self)
    monkeypatch.setattr(EnrichWorker, '__init__', initialize)
    yield
    for worker in workers:
        worker.shutdown()
        worker.work.coordinator.shutdown()
        assert worker.work.coordinator.join(5)


def make_worker(store, now=1000.0, fill=None):
    calls = []

    def fake_wf(s, tracks, config, on_progress, should_stop=None, sink_for=None, **kwargs):
        calls.append([t["id"] for t in tracks])
        for t in tracks:
            if fill:
                finalize(fill, s, t)

    ctx = SimpleNamespace(store=store, now_fn=lambda: now, logger=logging.getLogger("test"))
    w = EnrichWorker(ctx, waterfall_fn=fake_wf)
    w.calls = calls
    return w


def test_turn_runs_one_batch_and_stops_without_another_batch(store, monkeypatch):
    from yt_playlist.core.activity import check_stopping
    worker = make_worker(store)
    batches = []
    def drain(*, limit):
        assert limit == 1
        check_stopping()
        batches.append(True)
        worker.shutdown()
        return 0
    monkeypatch.setattr(worker, 'drain_once', drain)
    worker.work.start_worker(worker._turn, name='enrichment').result(5)
    assert batches == [True]
    assert worker._shutdown and worker.work.wait(0)


@pytest.mark.parametrize('stop', ['admission', 'worker'])
def test_shutdown_sql_interrupt_exits_without_batch_failure(store, monkeypatch, caplog, stop):
    worker = make_worker(store)
    batches, interruptions = [], []

    def stop_during_query():
        assert worker.work.active == ('enrichment',)
        assert not worker.work.wait(0)
        interruptions.append(stop)
        if stop == 'admission':
            worker.work.close_admission()
            assert not worker._shutdown
        else:
            worker.shutdown()
        return 0

    def drain(*, limit):
        store.conn.create_function('stop_enrichment', 0, stop_during_query)
        batches.append(True)
        # The Store's real progress handler must interrupt this running query.
        store.conn.execute('WITH RECURSIVE n(x) AS (VALUES(stop_enrichment()) UNION ALL '
            'SELECT x+1 FROM n WHERE x<100000000) SELECT SUM(x) FROM n').fetchone()
        pytest.fail('Shutdown did not interrupt enrichment SQL')

    monkeypatch.setattr(worker, 'drain_once', drain)
    with caplog.at_level(logging.WARNING, logger='test'):
        worker.work.start_worker(worker._turn, name='enrichment').result(5)
    assert batches == [True] and interruptions == [stop]
    assert not [record for record in caplog.records if record.name == 'test']
    assert worker.work.wait(0) and worker.work.active == ()
    assert not store.conn.in_transaction
    store.settings.set_setting('after_enrichment_shutdown', 'saved')
    assert store.settings.get_setting('after_enrichment_shutdown') == 'saved'


@pytest.mark.parametrize('failure', ['interrupted', 'missing-table'])
def test_unexpected_sql_failure_still_logs_batch_traceback(store, monkeypatch, caplog, failure):
    worker = make_worker(store)
    batches = []
    def drain(*, limit):
        store.conn.create_function('interrupt_enrichment', 0, lambda: (store.conn.interrupt(), 0)[1])
        batches.append(True)
        if failure == 'interrupted':
            store.conn.execute('SELECT interrupt_enrichment()').fetchone()
        else:
            store.conn.execute('SELECT * FROM missing_enrichment_table').fetchall()
        pytest.fail('Controlled SQL failure was not raised')

    monkeypatch.setattr(worker, 'drain_once', drain)
    with pytest.raises(sqlite3.OperationalError):
        worker.work.start_worker(worker._turn, name='enrichment').result(5)
    failures = [record for record in caplog.records if record.message == 'Worker turn failed: enrichment']
    assert batches == [True] and len(failures) == 1
    assert isinstance(failures[0].exc_info[1], sqlite3.OperationalError)
    assert failures[0].exc_info[2] is not None
    assert ('interrupted' if failure == 'interrupted' else 'no such table') in str(failures[0].exc_info[1])
    assert worker.work.wait(0) and worker.work.active == ()
    store.settings.set_setting('after_enrichment_failure', 'saved')
    assert store.settings.get_setting('after_enrichment_failure') == 'saved'


def _unprocessed(store, vid="v1", title="S", artist="A"):
    store.enrichment_queue.save_caught_up_at(100)
    return store.tracks.upsert_track(vid, title, artist, None, 200, created_at=1.0)


@pytest.mark.parametrize('scope', ['queue', 'priority', 'resweep'])
def test_normal_provider_selection_honors_priority_and_resweep(store, scope):
    first = _unprocessed(store, 'first', 'First')
    second = _unprocessed(store, 'second', 'Second')
    worker = make_worker(store)
    store.settings.set_setting('enrich_batch_size', '1')
    if scope == 'priority':
        worker.prioritize([store.tracks.catalog_subject(second)['identity_key']])
    elif scope == 'resweep':
        complete_entries(store, [first, second], now=1.)
        store.settings.set_setting('enrich_resweep_days', '0')
    assert worker.drain_once() == 1
    assert worker.calls == [[second if scope == 'priority' else first]]


def test_drain_processes_batch_and_marks_timestamps(store):
    t = _unprocessed(store)
    w = make_worker(store, now=1000.0)
    assert w.drain_once(limit=10) == 1
    assert w.calls == [[t]]                                 # waterfall got the batch
    row = store.tracks.track_detail('v1')
    assert row['first_enriched_at'] == 1000.0 and row['last_enriched_at'] == 1000.0
    assert store.enrichment_reports.queue_remaining() == 0                    # nothing left unprocessed
    assert len(store.enrichment_reports.repository.run_events()) == 1  # no provider finding still completes


def test_stamps_caught_up_after_primary_drains(store):
    _unprocessed(store)
    w = make_worker(store, now=1000.0)
    w.drain_once()                                         # drains the one track (_had_work=True)
    assert w.drain_once() == 0                             # primary empty now
    assert store.enrichment_queue.caught_up_at() == 1000.0


@pytest.mark.parametrize('pause', ['setting', 'activity-paused'])
def test_paused_drain_does_not_mark(store, pause):
    t = _unprocessed(store)
    if pause == 'setting':
        store.settings.set_setting("enrich_worker_enabled", "0")
    else:
        store.activity_paused = True
    w = make_worker(store, now=1000.0)
    assert w.drain_once() == 0                             # should_stop -> batch abandoned
    assert store.enrichment_reports.queue_remaining() == 1                    # left for next time, not marked


def test_visible_radio_metadata_uses_shared_worker_before_bulk_queue(store, monkeypatch):
    from yt_playlist.enrich import artwork
    art = Mock()
    monkeypatch.setattr(artwork, "retry_due", art)
    _unprocessed(store, "old", "Old")
    shown = _unprocessed(store, "shown", "Shown")
    key = store.tracks.catalog_subject(shown)["identity_key"]
    w = make_worker(store)
    w.ctx.rec_worker = SimpleNamespace(trigger_content_update=Mock())
    w.prioritize([key, key])
    assert w.drain_once(limit=1) == 1
    assert w.calls == [[shown]]
    assert not w._priority
    art.assert_not_called()


def test_current_radio_view_moves_ahead_of_older_radio_requests(store):
    old = _unprocessed(store, "old", "Old")
    current = _unprocessed(store, "current", "Current")
    keys = [store.tracks.catalog_subject(tid)["identity_key"] for tid in (current, old)]
    worker = make_worker(store)
    worker.prioritize(keys[1:])
    worker.prioritize(keys)
    assert worker.drain_once(limit=1) == 1
    assert worker.calls == [[current]]


def test_priority_batches_leave_room_for_backlog(store):
    older = [_unprocessed(store, f'older-{i}', f'Older {i}') for i in range(20)]
    shown = [_unprocessed(store, f'shown-{i}', f'Shown {i}') for i in range(30)]
    worker = make_worker(store)
    worker.prioritize([store.tracks.catalog_subject(tid)['identity_key'] for tid in shown])
    assert worker.drain_once(limit=40) == 40
    assert worker.calls == [shown[:24] + older[:16]]
    assert store.enrichment_reports.queue_remaining() == 10
    arrivals = [_unprocessed(store, f'new-{i}', f'New {i}') for i in range(25)]
    worker.prioritize([store.tracks.catalog_subject(tid)['identity_key'] for tid in arrivals])
    assert worker.drain_once(limit=40) == 35
    assert worker.calls[1][:24] == arrivals[:24]
    assert set(older[16:]).issubset(worker.calls[1][24:])
    assert store.enrichment_reports.queue_remaining() == 0


def test_artwork_retry_failure_cannot_abort_ordinary_metadata(store, monkeypatch, caplog):
    from yt_playlist.enrich import artwork
    tid = _unprocessed(store)
    retry = Mock(side_effect=TypeError('malformed artwork retry state'))
    monkeypatch.setattr(artwork, 'retry_due', retry)
    worker = make_worker(store)
    with caplog.at_level(logging.WARNING, logger='test'):
        assert worker.drain_once() == 1
    assert worker.calls == [[tid]]
    assert store.enrichment_reports.queue_remaining() == 0
    assert 'artwork retry failed; continuing metadata enrichment' in caplog.text


@pytest.mark.parametrize('failure', ['WorkClosing', 'WorkBudgetExceeded'])
def test_artwork_retry_preserves_worker_cancellation(store, monkeypatch, failure):
    from yt_playlist.core import activity
    from yt_playlist.enrich import artwork
    _unprocessed(store)
    monkeypatch.setattr(artwork, 'retry_due', Mock(side_effect=getattr(activity, failure)('stop')))
    worker = make_worker(store)
    with pytest.raises(getattr(activity, failure)):
        worker.drain_once()
    assert not worker.calls


def test_radio_request_interrupts_bulk_at_the_next_track_boundary(store):
    first = _unprocessed(store, "v1", "One")
    second = _unprocessed(store, "v2", "Two")
    shown = _unprocessed(store, "shown", "Shown")
    key = store.tracks.catalog_subject(shown)["identity_key"]
    worker = make_worker(store)
    probed = []

    class Provider:
        name = "musicbrainz"
        def available(self, _store): return True
        def tripped(self): return False
        def probe(self, track, _store):
            probed.append(track["id"])
            if track["id"] == first:
                worker.prioritize([key])
            return EnrichmentResult(self.name, {"genre": "Rock", "year": "1999"})

    worker.waterfall_fn = partial(run_waterfall, registry={"musicbrainz": Provider()})
    assert worker.drain_once(limit=40) == 1
    assert probed == [first]
    assert store.enrichment_reports.queue_remaining() == 2
    assert worker.drain_once(limit=40) == 2
    assert probed == [first, shown, second]
    assert store.enrichment_reports.queue_remaining() == 0


def test_radio_priority_respects_pause_and_recent_attempts(store):
    tid = _unprocessed(store)
    key = store.tracks.catalog_subject(tid)["identity_key"]
    w = make_worker(store)
    w.prioritize([key])
    store.settings.set_setting("enrich_worker_enabled", "0")
    assert w.drain_once() == 0
    assert not w.calls
    store.settings.set_setting("enrich_worker_enabled", "1")
    complete_entries(store, [tid], now=999.)
    assert store.enrichment_queue.priority_enrich_batch([key], 24, stale_before=900, now=1000) == []
    assert w.drain_once() == 0
    assert not w.calls


def test_visible_radio_retries_incomplete_tracks_before_the_bulk_resweep_window(store):
    _unprocessed(store, "bulk", "Bulk")
    shown = _unprocessed(store, "shown", "Shown")
    key = store.tracks.catalog_subject(shown)["identity_key"]
    now = 400_000.
    complete_entries(store, [shown], now=now - 3 * 86400)
    worker = make_worker(store, now=now)
    worker.prioritize([key])
    assert worker.drain_once(limit=1) == 1
    assert worker.calls == [[shown]]


def test_radio_priority_preserves_provider_retry_deadline(store):
    tid = _unprocessed(store)
    key = store.tracks.catalog_subject(tid)["identity_key"]
    store.enrichment_state.record_enrichment_attempt(key, "test", {}, retry=True, now=1000)
    assert store.enrichment_queue.priority_enrich_batch([key], 24, 0, providers=["test"], now=1001) == []
    assert len(store.enrichment_queue.priority_enrich_batch([key], 24, 0, providers=["test"], now=1031)) == 1


def test_resweep_reprocesses_stale_incomplete(store):
    t = store.tracks.upsert_track("v1", "S", "A", None, 200, created_at=1.0)
    store.enrichment_queue.save_caught_up_at(100)
    store.settings.set_setting("enrich_resweep_days", "0")          # everything older than 'now' is stale
    complete_entries(store, [t], now=1.0)                      # processed, still missing all fields
    w = make_worker(store, now=1000.0)
    assert store.enrichment_queue.next_enrich_batch(10) == []               # not in primary (already processed)
    assert w.drain_once() == 1                             # picked up by re-sweep
    assert w.calls == [[t]]
    assert store.tracks.track_detail('v1')['last_enriched_at'] == 1000.0


def test_enrichment_fills_via_waterfall_are_persisted(store):
    t = _unprocessed(store)
    # a fake waterfall that actually fills genre, like the real one would
    w = make_worker(store, now=1000.0, fill=lambda s, tr: seed_enrichment(s, tr["id"], "Rock", "1999"))
    w.drain_once()
    assert store.enrichment_reports.coverage_stats()["genre"] == 1


def test_library_enrichment_records_changes_without_waking_recommendations(store, monkeypatch):
    from yt_playlist.controllers.model_preparation import ModelPreparation
    _unprocessed(store)
    worker = make_worker(store)
    worker.ctx.rec_worker = SimpleNamespace(trigger_content_update=Mock())
    rebuild = Mock()
    monkeypatch.setattr(ModelPreparation, "rebuild", rebuild)
    assert worker.drain_once() == 1
    worker.ctx.rec_worker.trigger_content_update.assert_not_called()
    assert store.rec_refresh.has_pending_changes()
    rebuild.assert_not_called()


def test_tracks_skipped_by_waterfall_remain_in_primary_queue(store):
    first = _unprocessed(store, "v1", "One")
    second = store.tracks.upsert_track("v2", "Two", "A", None, 200, created_at=1.0)
    w = make_worker(store, now=1000.0)
    w.waterfall_fn = lambda *_args, **_kwargs: [first]
    assert w.drain_once(limit=10) == 1
    assert store.tracks.track_detail('v1')['first_enriched_at'] == 1000.0
    assert store.tracks.track_detail('v2')['first_enriched_at'] is None
    assert [t["id"] for t in store.enrichment_queue.next_enrich_batch(10)] == [second]


@pytest.mark.parametrize("interrupt", [None, "pause", "error"])
def test_real_waterfall_commits_each_track_before_next_lookup(store, interrupt):
    first = _unprocessed(store, "v1", "One")
    second = _unprocessed(store, "v2", "Two")
    worker = make_worker(store)

    class Provider:
        name = "musicbrainz"
        def available(self, _store): return True
        def tripped(self): return False
        def probe(self, track, _store):
            assert worker.busy
            assert track["title"] in worker.activity["text"]
            if track["id"] == first and interrupt == "pause":
                finalize(store.settings.set_setting, "enrich_worker_enabled", "0")
            if track["id"] == second:
                # This is still inside the waterfall: the batch hasn't returned yet.
                assert store.enrichment_reports.queue_remaining() == 1
                assert store.enrichment_reports.enriched_tracks()[0]["id"] == first
                if interrupt == "error":
                    raise RuntimeError("provider unavailable")
            return EnrichmentResult(self.name, {})  # no match is still a completed check

    worker.waterfall_fn = partial(run_waterfall, registry={"musicbrainz": Provider()})
    if interrupt == "error":
        assert worker.drain_once() == 1
        assert "provider unavailable" in worker.activity["warning"]
    else:
        assert worker.drain_once() == (1 if interrupt == "pause" else 2)
    assert not worker.busy
    assert store.enrichment_reports.queue_remaining() == (1 if interrupt else 0)
    assert store.enrichment_reports.coverage_stats()["genre"] == 0


def test_breaker_skipped_tracks_stay_queued_with_live_warning(store):
    first = _unprocessed(store, "v1", "One")
    second = _unprocessed(store, "v2", "Two")
    worker = make_worker(store)

    class Provider:
        name = "musicbrainz"
        def available(self, _store): return True
        dead = False
        def tripped(self): return self.dead
        def probe(self, track, _store):
            self.dead = True
            return EnrichmentResult(self.name, {})

    worker.waterfall_fn = partial(run_waterfall, registry={"musicbrainz": Provider()})
    assert worker.drain_once() == 0
    assert store.enrichment_reports.enriched_tracks() == []
    assert {t["id"] for t in store.enrichment_queue.next_enrich_batch(10)} == {first, second}
    assert "unreachable" in worker.activity["warning"]
