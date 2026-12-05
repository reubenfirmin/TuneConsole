"""Frontend connections read committed data independently of the worker lock."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import threading

import pytest

from yt_playlist.core import db_reads


@contextmanager
def _held_writer(store):
    entered, release = threading.Event(), threading.Event()

    def write():
        with store._lock:
            store.conn.execute('BEGIN')
            try:
                store.conn.execute("UPDATE settings SET value='uncommitted' WHERE key='input'")
                entered.set()
                assert release.wait(5), 'Read waited for the held writer'
            finally:
                store.conn.rollback()

    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(write)
        try:
            assert entered.wait(2), 'Writer did not start'
            yield
            assert not release.is_set()
            assert not writer.done(), 'Read only completed after the writer exited'
        finally:
            release.set()
            writer.result(timeout=2)


def _read(reader, calls):
    def calculate():
        calls.append(True)
        return {'value': reader.settings.get_setting('input')}
    return reader.memoized_read('contention-input', calculate)


def _assert_released(store):
    acquired = []
    try:
        for _ in range(db_reads.MAX_READERS):
            assert store._analytics_readers.acquire(blocking=False)
            acquired.append(True)
        assert not store._analytics_readers.acquire(blocking=False)
    finally:
        for _ in acquired:
            store._analytics_readers.release()
    assert not store._reader_diagnostics.owners


@pytest.mark.parametrize('pinned', [False, True])
def test_view_reads_committed_data_while_writer_is_held(file_backed_store, pinned):
    store, calls = file_backed_store, []
    store.settings.set_setting('input', 'before')
    with store.read_view(pinned=pinned) as reader:
        assert _read(reader, calls) == {'value': 'before'}
    store.settings.set_setting('input', 'committed')
    with _held_writer(store):
        with store.read_view(pinned=pinned) as reader:
            result = _read(reader, calls)
            assert result == {'value': 'committed'}
            result['value'] = 'caller mutation'
            assert _read(reader, calls) == {'value': 'committed'}
        assert len(calls) == (2 if pinned else 3)
    _assert_released(store)
    with store.read_view(pinned=pinned) as reader:
        assert _read(reader, calls) == {'value': 'committed'}


def test_foreground_never_acquires_the_worker_connection_lock(file_backed_store, monkeypatch):
    store, calls = file_backed_store, []
    store.settings.set_setting('input', 'before')
    with store.read_view(pinned=True) as reader:
        assert _read(reader, calls) == {'value': 'before'}
    store.settings.set_setting('unrelated', 'new')
    original = store._lock.acquire
    main_thread = threading.get_ident()

    def acquire(*args, **kwargs):
        assert threading.get_ident() != main_thread, 'Frontend consulted the worker lock'
        return original(*args, **kwargs)

    with _held_writer(store):
        monkeypatch.setattr(store._lock, 'acquire', acquire)
        with store.read_view(pinned=True) as reader:
            assert _read(reader, calls) == {'value': 'before'}
            assert len(calls) == 2
    _assert_released(store)


def test_pinned_view_keeps_committed_inputs_while_later_writer_is_held(file_backed_store):
    store, calls = file_backed_store, []
    store.settings.set_setting('input', 'before')
    with store.read_view(pinned=True) as reader:
        assert _read(reader, calls) == {'value': 'before'}
    store.settings.set_setting('unrelated', 'new')
    with store.read_view(pinned=True) as reader:
        with _held_writer(store):
            assert _read(reader, calls) == {'value': 'before'}
            assert len(calls) == 2
        store.settings.set_setting('input', 'after')
        assert _read(reader, calls) == {'value': 'before'}
        assert len(calls) == 2
    with store.read_view(pinned=True) as reader:
        assert _read(reader, calls) == {'value': 'after'}
        assert len(calls) == 3
    _assert_released(store)


@pytest.mark.parametrize('busy', [False, True])
def test_reader_failure_is_propagated_once_and_releases_capacity(file_backed_store, busy):
    store = file_backed_store
    store.settings.set_setting('input', 'committed')

    def fail():
        with pytest.raises(ValueError, match='caller failure'):
            with store.read_view() as reader:
                assert reader.settings.get_setting('input') == 'committed'
                raise ValueError('caller failure')

    if busy:
        with _held_writer(store):
            fail()
    else:
        fail()
    _assert_released(store)
