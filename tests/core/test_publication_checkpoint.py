"""Maintenance checkpoints respect SQLite's threshold outside the serving lock."""
from concurrent.futures import ThreadPoolExecutor
from yt_playlist.core import sqlite as sqlite3
from types import SimpleNamespace

import pytest

from yt_playlist.core import db_checkpoint, db_snapshot
from yt_playlist.core.activity import WorkClosing


def publish_setting(store, key, value):
    """Write inside the snapshot's transaction, without starting another owner."""
    store.conn.execute('INSERT INTO settings(key,value) VALUES (?,?) '
                       'ON CONFLICT(key) DO UPDATE SET value=excluded.value '
                       'WHERE value IS NOT excluded.value', (key, value))


@pytest.fixture
def database(file_backed_store):
    file_backed_store.conn.execute('PRAGMA wal_autocheckpoint=17')
    return file_backed_store


@pytest.mark.parametrize('ordered', [False, True])
def test_checkpoint_counts_current_pages_after_wal_reuse(database, monkeypatch, ordered):
    store = database
    store.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    wal = store._db_path.with_name(store._db_path.name + '-wal')
    checkpoints = []
    passive = db_checkpoint.passive_wal_checkpoint

    def observe(conn):
        assert not store._lock.held_by_current_thread
        result = passive(conn)
        checkpoints.append(result)
        return result

    monkeypatch.setattr(db_checkpoint, 'passive_wal_checkpoint', observe)

    def write(value):
        with store.read_snapshot() as snapshot:
            if ordered:
                assert snapshot.publish_ordered(lambda: store.settings.set_setting('model', value))
            else:
                assert snapshot.publish(lambda: publish_setting(store, 'model', value))

    for index in range(40):
        write(str(index))
        if index == 0:
            assert not checkpoints
        if checkpoints:
            break
    assert len(checkpoints) == 1
    busy, pages, copied = checkpoints[0]
    assert not busy and pages == copied >= 17
    size = wal.stat().st_size
    write('next')
    assert wal.stat().st_size == size
    assert len(checkpoints) == 1
    assert store.settings.get_setting('model') == 'next'


@pytest.mark.parametrize('failure', [None, 'rollback', 'cancel', 'stale'])
def test_checkpoint_observes_finished_transaction_without_holding_serving_lock(database, monkeypatch, failure):
    store = database
    store.settings.set_setting('model', 'old')
    synchronous = store.conn.execute('PRAGMA synchronous').fetchone()[0]
    observed = []

    def read_after_publication():
        if not store._lock.acquire(False):
            return 'serving lock held'
        try:
            return store.settings.get_setting('model')
        finally:
            store._lock.release()

    def checkpoint(path, pages, *, timings):
        assert pages == 17
        assert path == store._db_path
        assert not store.conn.in_transaction
        assert store.conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0] == 17
        assert store.conn.execute('PRAGMA synchronous').fetchone()[0] == synchronous
        with ThreadPoolExecutor(1) as pool:
            observed.append(pool.submit(read_after_publication).result(2))

    monkeypatch.setattr(db_snapshot, 'checkpoint_wal', checkpoint)
    with store.read_snapshot() as snapshot:
        snapshot.store.settings.get_setting('model')
        if failure == 'stale':
            store.settings.set_setting('model', 'latest')

        def publish():
            assert store.conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0] == 0
            assert store.conn.execute('PRAGMA synchronous').fetchone()[0] == synchronous
            publish_setting(store, 'model', 'new')
            if failure == 'rollback':
                raise ValueError('publication failed')
            if failure == 'cancel':
                raise WorkClosing('cancelled')

        if failure in ('rollback', 'cancel'):
            with pytest.raises(WorkClosing if failure == 'cancel' else ValueError):
                snapshot.publish(publish, validate_inputs=True)
        else:
            assert snapshot.publish(publish, validate_inputs=True) == (failure is None)
    assert observed == ([] if failure else ['new'])
    assert store.settings.get_setting('model') == ('latest' if failure == 'stale' else 'old' if failure else 'new')
    assert store.conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0] == 17


def test_checkpoint_error_does_not_report_a_committed_model_as_failed(database, monkeypatch):
    store = database
    store.conn.execute('PRAGMA wal_autocheckpoint=1')
    attempted = []
    with store.read_snapshot() as snapshot:
        def unavailable(*args, **kwargs):
            attempted.append((args, kwargs))
            raise sqlite3.OperationalError('checkpoint unavailable')

        # Replace only the checkpoint module's view of SQLite. Coverage and other
        # readers must still be able to open their own databases during this test.
        checkpoint_sqlite = SimpleNamespace(**vars(sqlite3))
        checkpoint_sqlite.connect = unavailable
        monkeypatch.setattr(db_checkpoint, 'sqlite3', checkpoint_sqlite)
        assert snapshot.publish(lambda: publish_setting(store, 'model', 'new'))
    assert len(attempted) == 1
    assert attempted[0][0] == (store._db_path.as_uri() + '?mode=rw',)
    assert store.settings.get_setting('model') == 'new'
    assert store.conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0] == 1


def test_explicit_inline_publication_keeps_existing_checkpoint_policy(database, monkeypatch):
    monkeypatch.setattr(db_snapshot, 'checkpoint_wal', lambda path: pytest.fail('unexpected checkpoint'))
    with database.read_snapshot() as snapshot:
        assert snapshot.publish(lambda: publish_setting(database, 'model', 'new'),
                                defer_checkpoint=False)
    assert database.conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0] == 17


def test_projection_outputs_and_settings_are_committed_before_checkpoint(database, monkeypatch):
    observed = []
    expected = {'generation': '2'}

    def checkpoint(path, pages, *, timings):
        assert pages == 17
        assert path == database._db_path
        assert not database.conn.in_transaction
        # A foreground reader sees matching output and metadata before checkpoint work.
        def read():
            if not database._lock.acquire(False):
                return 'serving lock held'
            try:
                with database.read_snapshot() as snapshot:
                    output = snapshot.store.rec_proposals.get_proposals('trend_rollups')
                    return (output,
                            snapshot.store.settings.get_setting('projection-version'))
            finally:
                database._lock.release()
        with ThreadPoolExecutor(1) as pool:
            observed.append(pool.submit(read).result(2))

    monkeypatch.setattr(db_snapshot, 'checkpoint_wal', checkpoint)
    with database.read_snapshot() as snapshot:
        def publish():
            assert database.conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0] == 0
            database.trends.publish_rollup('{"generation":"2"}', 2.)
            database.settings.set_setting('projection-version', '2')
        assert snapshot.publish_ordered(publish)
    assert observed == [(expected, '2')]
    assert database.conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0] == 17


def test_unchanged_publication_does_not_checkpoint(database, monkeypatch):
    database.settings.set_setting('model', 'same')
    monkeypatch.setattr(db_snapshot, 'checkpoint_wal', lambda path: pytest.fail('unexpected checkpoint'))
    with database.read_snapshot() as snapshot:
        assert snapshot.publish(lambda: publish_setting(database, 'model', 'same'))
    assert database.conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0] == 17


def test_explicitly_disabled_checkpoint_policy_is_preserved(database, monkeypatch):
    database.conn.execute('PRAGMA wal_autocheckpoint=0')
    monkeypatch.setattr(db_snapshot, 'checkpoint_wal', lambda path: pytest.fail('unexpected checkpoint'))
    with database.read_snapshot() as snapshot:
        assert snapshot.publish(lambda: publish_setting(database, 'model', 'new'))
    assert database.settings.get_setting('model') == 'new'
    assert database.conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0] == 0


def test_in_memory_publication_does_not_attempt_a_file_checkpoint(memory_store, monkeypatch):
    store = memory_store
    assert store._db_path is None
    assert store.conn.execute('PRAGMA journal_mode').fetchone()[0] == 'memory'
    policy = store.conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0]
    monkeypatch.setattr(db_snapshot, 'checkpoint_wal', lambda path: pytest.fail('unexpected checkpoint'))
    with store.read_snapshot() as snapshot:
        assert snapshot.publish(lambda: publish_setting(store, 'model', 'new'))
    assert store.settings.get_setting('model') == 'new'
    assert store.conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0] == policy


def test_cancellation_during_policy_cleanup_does_not_discredit_commit(database, monkeypatch):
    original = type(database.conn).execute
    interrupted = False

    def execute(conn, sql, *args):
        nonlocal interrupted
        if conn is database.conn and sql == 'PRAGMA wal_autocheckpoint=17' and not interrupted:
            interrupted = True
            error = sqlite3.OperationalError('interrupted')
            error.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT
            raise error
        return original(conn, sql, *args)

    monkeypatch.setattr(type(database.conn), 'execute', execute)
    with database.read_snapshot() as snapshot:
        assert snapshot.publish(lambda: publish_setting(database, 'model', 'new'))
    assert interrupted
    assert database.settings.get_setting('model') == 'new'
    assert database.conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0] == 17
