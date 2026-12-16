"""Capture exact served facts without borrowing the application writer."""
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from yt_playlist.core.activity import Activity, WorkClosing
from yt_playlist.composition.playback_feedback import drain
from yt_playlist.rec import measurement, rec_params, scorecard


@pytest.fixture
def measurement_owner(tmp_path, consumer_store):
    store = consumer_store(tmp_path / 'state.db')
    work = Activity()
    work.coordinator.writer = store
    try:
        yield store, work
    finally:
        work.coordinator.shutdown()
        assert work.coordinator.join(5)
        store.conn.close()


def test_ui_mutation_completes_during_served_fact_capture(measurement_owner, monkeypatch):
    store, work = measurement_owner
    started, release = threading.Event(), threading.Event()
    prepare = measurement._prepare_impressions

    def slow_prepare(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return prepare(*args, **kwargs)

    monkeypatch.setattr(measurement, '_prepare_impressions', slow_prepare)
    with ThreadPoolExecutor(1) as requests:
        pending = requests.submit(measurement.record_recommendations, store, 'home',
                                  [{'key': 'song|artist'}], 100)
        try:
            assert started.wait(5)
            work.command(rec_params.set_param, store, 'axis_weight_cap', 2)
            assert not pending.done()
        finally:
            release.set()
        pending.result(5)
    assert work.command(drain, store) == 1
    row = store.conn.execute('SELECT id FROM rec_served_impressions').fetchone()
    trace = scorecard.served_recommendation(store, row[0])
    assert trace['identity_key'] == 'song|artist'
    assert trace['provenance']['ranker'] == 'lane'
    assert rec_params.get_param(store, 'axis_weight_cap') == 2


def test_capture_propagates_shutdown_instead_of_swallowing_it(store, monkeypatch):
    def stop(*args, **kwargs):
        raise WorkClosing('shutdown')

    monkeypatch.setattr(measurement, '_prepare_impressions', stop)
    with pytest.raises(WorkClosing, match='shutdown'):
        measurement.record_recommendations(store, 'home', [{'key': 'song|artist'}], 100)
    assert not store.playback_feedback.pending()
    assert store.conn.execute('SELECT COUNT(*) FROM rec_served_impressions').fetchone()[0] == 0


def test_capture_freezes_original_score_before_coordinator_projection(measurement_owner, monkeypatch):
    store, work = measurement_owner
    calls = []
    record = store.rec_ledger.record_served_impressions

    def projected(*args, **kwargs):
        calls.append(threading.get_ident())
        return record(*args, **kwargs)

    monkeypatch.setattr(store.rec_ledger, 'record_served_impressions', projected)
    item = {'key': 'song|artist', 'score': 3}
    measurement.record_recommendations(store, 'home', [item], 100)
    assert not calls
    assert store.playback_feedback.pending() == 1
    item['score'] = 999
    assert work.command(drain, store) == 1
    assert calls and all(ident != threading.get_ident() for ident in calls)
    row = store.conn.execute('SELECT id FROM rec_served_impressions').fetchone()
    assert scorecard.served_recommendation(store, row[0])['score'] == 3
    assert not store.playback_feedback.pending()


def test_capture_releases_readers_and_keeps_backlog_beyond_the_old_memory_limit(
        measurement_owner, monkeypatch):
    from contextlib import contextmanager
    from yt_playlist.core import sqlite as sqlite3

    store, work = measurement_owner
    readers = []
    read_view = store.read_view

    @contextmanager
    def observed_view(**kwargs):
        with read_view(**kwargs) as reader:
            readers.append(reader.conn)
            yield reader

    monkeypatch.setattr(store, 'read_view', observed_view)
    for index in range(65):
        measurement.record_recommendations(store, 'home', [{'key': 'song|artist', 'score': index}], index)
    assert store.playback_feedback.pending() == 65
    assert len(readers) == 65
    assert len(set(readers)) == 1
    assert not any(reader.in_transaction for reader in readers)
    assert len(store._reader_pool) == 1
    assert work.command(drain, store) == 8
    assert store.playback_feedback.pending() == 57
    while store.playback_feedback.pending():
        work.command(drain, store)
    assert store.conn.execute('SELECT COUNT(*) FROM rec_served_impressions').fetchone()[0] == 65


def test_served_fact_projection_does_not_block_navigation_reads(measurement_owner, monkeypatch):
    store, work = measurement_owner
    started, release = threading.Event(), threading.Event()
    record = store.rec_ledger.record_served_impressions

    def slow(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return record(*args, **kwargs)

    measurement.record_recommendations(store, 'home', [{'key': 'song|artist'}], 100)
    monkeypatch.setattr(store.rec_ledger, 'record_served_impressions', slow)
    projecting = work.start_worker(drain, args=(store,))
    try:
        assert started.wait(5)
        with store.read_view() as reader:
            assert reader.conn.execute('PRAGMA query_only').fetchone()[0] == 1
            assert reader.settings.get_setting('interactive') is None
        assert not projecting.done()
    finally:
        release.set()
    assert projecting.result(5) == 1
