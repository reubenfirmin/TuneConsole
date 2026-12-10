"""Active repositories cannot enter a serving thread's SQL transaction."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, get_ident

import pytest

from tests.store_fixture_support import file_consumer_store
from yt_playlist.core.db_writes import atomic_write


def operation(store, name):
    if name == 'settings':
        return lambda: store.settings.get_setting('adapter-test')
    return lambda: store.musical_profiles.repository.file_required('source', 'a' * 64)


def observe_waiter(monkeypatch, store):
    owner, attempted = get_ident(), Event()
    acquire = store._lock.acquire

    def observed(*args, **kwargs):
        if get_ident() != owner:
            attempted.set()
        return acquire(*args, **kwargs)

    monkeypatch.setattr(store._lock, 'acquire', observed)
    return attempted


@pytest.mark.parametrize('name', ['settings', 'profile'])
def test_adapter_waits_for_the_serving_transaction_to_rollback(memory_store, monkeypatch, name):
    store = memory_store
    store.settings.set_setting('adapter-test', 'before')
    query = operation(store, name)
    expected = query()
    attempted = observe_waiter(monkeypatch, store)
    with ThreadPoolExecutor(1) as workers:
        with pytest.raises(RuntimeError, match='abort owner'):
            with atomic_write(store):
                store.conn.execute("UPDATE settings SET value='uncommitted' WHERE key='adapter-test'")
                pending = workers.submit(query)
                assert attempted.wait(5), 'Adapter did not acquire the connection owner lock'
                assert not pending.done(), 'Adapter entered another thread\'s transaction'
                raise RuntimeError('abort owner')
        assert pending.result(5) == expected
    assert store.settings.get_setting('adapter-test') == 'before'


def test_reader_adapter_uses_its_own_connection_while_the_writer_is_busy(file_consumer_store):
    store = file_consumer_store
    store.settings.set_setting('adapter-test', 'committed')
    with store.read_view() as reader, ThreadPoolExecutor(1) as workers:
        with atomic_write(store):
            store.conn.execute("UPDATE settings SET value='uncommitted' WHERE key='adapter-test'")
            assert workers.submit(reader.settings.get_setting, 'adapter-test').result(5) == 'committed'
