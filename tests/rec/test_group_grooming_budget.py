"""The owner permits 120 seconds of grooming per ten minutes, across worker turns."""
import json
import logging
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event

import pytest

from yt_playlist.controllers.recommendation_jobs import GroupCommands
from yt_playlist.core import activity
from yt_playlist.rec import group_graph, group_viz, live_group_worker
from yt_playlist.repos import worker_settings


def _prepared(store):
    with store.conn.atomic():
        worker_settings.save(store.conn, group_graph.INITIAL_SWEEP, '1')
        worker_settings.save(store.conn, group_graph.GROOM_CURSOR,
                             json.dumps({'after': 'a', 'cycle': 2, 'at': 999}))


def test_group_jobs_use_remaining_allowance_and_return_after_each_batch(store, monkeypatch):
    _prepared(store)
    clock, visits = [0.], []
    monkeypatch.setattr(live_group_worker, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(group_viz, 'prepared', lambda _store: True)

    def batch(_store, now):
        visits.append(now)
        clock[0] += 40
        return True

    monkeypatch.setattr(live_group_worker, '_groom_batch', batch)
    now = [1000.]
    commands = GroupCommands(store, lambda: now[0], lambda _name, fn, *args: fn(*args),
                             lambda: False, logging.getLogger(__name__))
    for at in (1000., 1060., 1120.):
        now[0] = at
        assert group_graph.groom_due(store, at)
        assert commands.prepare().state == 'ready'
        assert visits == [n for n in (1000., 1060., 1120.) if n <= at]
    assert not group_graph.groom_due(store, 1599.999)
    commands.prepare()
    assert len(visits) == 3
    assert group_graph._cursor(store) == {
        'after': 'a', 'cycle': 2, 'at': 999, 'window_at': 1000., 'runtime': 120.}
    assert group_graph.groom_due(store, 1600.)
    assert group_graph.groom_remaining(store, 1600.) == 120


@pytest.mark.parametrize('failure', (None, RuntimeError, activity.WorkClosing))
def test_discarded_and_interrupted_attempts_charge_runtime_without_advancing_cursor(
        store, monkeypatch, failure):
    _prepared(store)
    clock = [0.]
    monkeypatch.setattr(live_group_worker, 'monotonic', lambda: clock[0])

    def batch(_store, _now):
        clock[0] += 12
        if failure:
            raise failure('interrupted')
        return False

    monkeypatch.setattr(live_group_worker, '_groom_batch', batch)
    if failure:
        with pytest.raises(failure):
            live_group_worker.groom_batch(store, 1000.)
    else:
        assert not live_group_worker.groom_batch(store, 1000.)
    assert group_graph.groom_remaining(store, 1060.) == 108
    assert group_graph._cursor(store)['after'] == 'a'
    assert group_graph._cursor(store)['at'] == 999


def test_runtime_charge_waits_for_provider_state_transaction(store, monkeypatch):
    _prepared(store)
    transaction_open = Event()
    release_transaction = Event()
    charge_started = Event()
    execute = store.conn.execute

    def pause_provider_write(sql, *args):
        if sql.startswith('DELETE FROM enrichment_provider_state'):
            transaction_open.set()
            assert release_transaction.wait(3)
        return execute(sql, *args)

    monkeypatch.setattr(store.conn, 'execute', pause_provider_write)

    def provider_transaction():
        store.enrichment_state.repository.finish_provider_job(1, 'musicbrainz')

    def charge_runtime():
        charge_started.set()
        group_graph.record_groom_runtime(store, 1000., 12)

    with ThreadPoolExecutor(max_workers=2) as workers:
        provider = workers.submit(provider_transaction)
        assert transaction_open.wait(3)
        charge = workers.submit(charge_runtime)
        assert charge_started.wait(3)
        try:
            # The charge should wait for the other transaction instead of
            # entering its open connection and raising an idle-connection error.
            try:
                charge.result(timeout=.1)
            except TimeoutError:
                pass
            else:
                pytest.fail('The runtime charge entered another worker transaction')
        finally:
            release_transaction.set()
        provider.result(timeout=3)
        charge.result(timeout=3)

    assert group_graph._cursor(store)['runtime'] == 12


@pytest.mark.parametrize('failure', (None, RuntimeError, activity.WorkClosing))
def test_final_runtime_charge_preserves_published_cursor_during_provider_write(
        store, monkeypatch, failure):
    _prepared(store)
    publication_done, provider_open, release_provider = Event(), Event(), Event()
    charging = Event()
    execute, charge = store.conn.execute, group_graph.record_groom_runtime
    clock = [0.]
    monkeypatch.setattr(live_group_worker, 'monotonic', lambda: clock[0])

    def pause_provider(sql, *args):
        if sql.startswith('DELETE FROM enrichment_provider_state'):
            provider_open.set()
            assert release_provider.wait(3)
        return execute(sql, *args)

    def batch(_store, now):
        if failure is None:
            with store._lock, store.conn.atomic():
                worker_settings.save(store.conn, group_graph.GROOM_CURSOR,
                                     json.dumps({'after': 'b', 'cycle': 3, 'at': now}))
        clock[0] = 12.
        publication_done.set()
        assert provider_open.wait(3)
        if failure:
            raise failure('interrupted')
        return True

    def charge_runtime(*args):
        charging.set()
        return charge(*args)

    monkeypatch.setattr(store.conn, 'execute', pause_provider)
    monkeypatch.setattr(live_group_worker, '_groom_batch', batch)
    monkeypatch.setattr(group_graph, 'record_groom_runtime', charge_runtime)
    with ThreadPoolExecutor(max_workers=2) as workers:
        groom = workers.submit(live_group_worker.groom_batch, store, 1000.)
        assert publication_done.wait(3)
        provider = workers.submit(store.enrichment_state.repository.finish_provider_job, 1, 'musicbrainz')
        try:
            assert charging.wait(3)
            with pytest.raises(TimeoutError):
                groom.result(timeout=.1)
        finally:
            release_provider.set()
        provider.result(timeout=3)
        if failure:
            with pytest.raises(failure, match='interrupted'):
                groom.result(timeout=3)
        else:
            assert groom.result(timeout=3)
    assert group_graph._cursor(store) == {
        'after': 'a' if failure else 'b', 'cycle': 2 if failure else 3,
        'at': 999 if failure else 1000., 'window_at': 1000., 'runtime': 12.}
    assert not store.conn.in_transaction


def test_provider_state_waits_for_runtime_charge_transaction(store, monkeypatch):
    _prepared(store)
    charge_open, release_charge, provider_started = Event(), Event(), Event()
    execute = store.conn.execute

    def pause_charge(sql, parameters=()):
        if (sql.startswith('INSERT INTO collection_file_writes')
                and parameters[:2] == ('worker-documents', group_graph.GROOM_CURSOR)):
            charge_open.set()
            assert release_charge.wait(3)
        return execute(sql, parameters)

    def provider_transaction():
        provider_started.set()
        store.enrichment_state.repository.finish_provider_job(1, 'musicbrainz')

    monkeypatch.setattr(store.conn, 'execute', pause_charge)
    with ThreadPoolExecutor(max_workers=2) as workers:
        charge = workers.submit(group_graph.record_groom_runtime, store, 1000., 12)
        assert charge_open.wait(3)
        provider = workers.submit(provider_transaction)
        try:
            assert provider_started.wait(3)
            with pytest.raises(TimeoutError):
                provider.result(timeout=.1)
        finally:
            release_charge.set()
        charge.result(timeout=3)
        provider.result(timeout=3)
    assert group_graph._cursor(store)['runtime'] == 12
    assert not store.conn.in_transaction


def test_remaining_deadline_discards_unfinished_work_and_stops_further_admission(store, monkeypatch):
    _prepared(store)
    group_graph.record_groom_runtime(store, 1000., 115)
    clock = [100.]
    monkeypatch.setattr(live_group_worker, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(activity.time, 'monotonic', lambda: clock[0])

    def batch(_store, _now):
        clock[0] += 5
        activity.check_stopping()
        pytest.fail('The remaining five-second deadline must interrupt this batch')

    monkeypatch.setattr(live_group_worker, '_groom_batch', batch)
    assert not live_group_worker.groom_batch(store, 1060.)
    assert group_graph._cursor(store)['after'] == 'a'
    assert group_graph.groom_remaining(store, 1120.) == 0
    assert not live_group_worker.groom_batch(store, 1120.)


def test_shutdown_still_charges_the_attempt(store, monkeypatch):
    _prepared(store)
    stopped, clock = [False], [0.]
    monkeypatch.setattr(live_group_worker, 'monotonic', lambda: clock[0])

    def batch(_store, _now):
        clock[0], stopped[0] = 9., True
        activity.check_stopping()

    monkeypatch.setattr(live_group_worker, '_groom_batch', batch)
    with pytest.raises(activity.WorkClosing), activity.cancellable_work(lambda: stopped[0]):
        live_group_worker.groom_batch(store, 1000.)
    assert group_graph.groom_remaining(store, 1060.) == 111
