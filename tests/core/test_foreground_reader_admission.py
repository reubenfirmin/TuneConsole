"""Foreground reads remain possible while cooperative workers retain snapshots."""
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from yt_playlist.core import activity, db_reads
from yt_playlist.composition.store import Store
from yt_playlist.core.read_role import background_reads


def test_background_snapshots_leave_capacity_for_foreground(file_backed_store):
    store = file_backed_store
    store.settings.set_setting('reader-priority-probe', 'old')
    entered = [threading.Event() for _ in range(db_reads.MAX_BACKGROUND_READERS + 1)]
    release = threading.Event()

    def background(index):
        with background_reads(), store.read_view() as reader:
            value = reader.settings.get_setting('reader-priority-probe')
            entered[index].set()
            assert release.wait(3), 'Foreground read could not finish while background readers were held'
            # Reporting remains transaction-free and observes the foreground
            # commit even while its connection occupies a background slot.
            assert reader.settings.get_setting('reader-priority-probe') == 'new'
            assert not reader.conn.in_transaction
            return value

    with ThreadPoolExecutor(db_reads.MAX_BACKGROUND_READERS + 1) as pool:
        pending = [pool.submit(background, n) for n in range(db_reads.MAX_BACKGROUND_READERS)]
        try:
            for event in entered[:-1]:
                assert event.wait(2)
            pending.append(pool.submit(background, db_reads.MAX_BACKGROUND_READERS))
            # Background work has its own three-reader limit. Filling that pool
            # must leave the independent frontend pool available.
            entered[-1].wait(.1)
            store.settings.set_setting('reader-priority-probe', 'new')
            with activity.work_budget(.3), store.read_view() as reader:
                assert reader.settings.get_setting('reader-priority-probe') == 'new'
            assert not entered[-1].is_set()
        finally:
            release.set()
        assert [future.result(3) for future in pending[:-1]] == ['old'] * (db_reads.MAX_BACKGROUND_READERS)
        # The queued worker opens after the write and must see the new commit.
        assert pending[-1].result(3) == 'new'


def _assert_capacity_released(store):
    gate, count = store._background_readers, db_reads.MAX_BACKGROUND_READERS
    acquired = []
    try:
        for _ in range(count):
            assert gate.acquire(blocking=False)
            acquired.append(gate)
        assert not gate.acquire(blocking=False)
    finally:
        for held in acquired:
            held.release()


def test_background_wait_for_its_full_pool_is_bounded_and_releases_quota(file_backed_store):
    store = file_backed_store
    count = db_reads.MAX_BACKGROUND_READERS
    entered = [threading.Event() for _ in range(count)]
    release = threading.Event()

    def hold(index):
        with background_reads(), store.read_view():
            entered[index].set()
            assert release.wait(5)

    with ThreadPoolExecutor(count) as pool:
        holders = [pool.submit(hold, n) for n in range(count)]
        try:
            for event in entered:
                assert event.wait(2)
            # The complete budget checks its deadline again on exit. Keep that
            # boundary inside the expected failure as well as reader admission.
            with pytest.raises(activity.WorkBudgetExceeded), \
                    background_reads(), \
                    activity.work_budget(.05), store.read_view():
                pytest.fail('Background read bypassed its own limit')
        finally:
            release.set()
        for holder in holders:
            holder.result(3)
    _assert_capacity_released(store)


def test_failed_background_reader_setup_releases_capacity(file_backed_store, monkeypatch):
    store = file_backed_store

    def fail(reader):
        raise ValueError('reader setup failed')

    monkeypatch.setattr(Store, '_bind_repositories', fail)
    with background_reads():
        with pytest.raises(ValueError, match='reader setup failed'), store.read_view():
            pytest.fail('Failed reader setup was exposed')
    _assert_capacity_released(store)
