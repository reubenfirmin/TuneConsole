"""Reader lifetime, committed visibility and bounded analytics admission."""
from concurrent.futures import ThreadPoolExecutor
from yt_playlist.core import sqlite as sqlite3
import threading

import pytest

from yt_playlist.core import activity, db_reads
from yt_playlist.core.read_role import background_reads
from yt_playlist.core.db_diagnostics import DiagnosticConnection
from yt_playlist.core.file_collection import collector
from yt_playlist.repos.metadata_runtime_files import directory as metadata_runtime_directory
from yt_playlist.composition.store import Store
from yt_playlist.composition import file_owners
from yt_playlist.repos.base import Repo, snapshot_read


@pytest.fixture(params=['file', 'memory'])
def database(request):
    store = request.getfixturevalue('file_backed_store' if request.param == 'file' else 'memory_store')
    store.settings.set_setting('input', 'old')
    return store


class Analytics(Repo):
    @snapshot_read
    def value(self):
        return self.nested_value()

    @snapshot_read
    def nested_value(self):
        return self.conn.execute("SELECT value FROM settings WHERE key='input'").fetchone()[0]


def test_analytics_does_not_capture_publication_revisions_and_reuses_reader(database, monkeypatch):
    database._close_reader_pool(permanent=False)
    def capture(*args, **kwargs):
        pytest.fail('Read-only analytics copied publication revisions')
    monkeypatch.setattr(database._snapshot_revisions, 'capture', capture)
    original, connections = database._make_reader, []
    def make_reader(**options):
        reader = original(**options)
        connections.append(reader.conn)
        return reader
    monkeypatch.setattr(database, '_make_reader', make_reader)
    assert Analytics(database).value() == 'old'
    assert Analytics(database).value() == 'old'
    if database._db_path is not None:
        assert len(connections) == 1
        assert not connections[0].in_transaction
        database.conn.close()
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            connections[0].execute('SELECT 1')
    else:
        assert len(connections) == 2
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            connections[0].execute('SELECT 1')


def test_in_memory_private_reader_preserves_published_group_membership(store):
    from tests.group_support import recordings, publish_current
    from tests.recommendation_support import seed_publication_subjects
    from yt_playlist.repos import live_group_queries

    tracks = recordings([('House', 3, .1)])
    seed_publication_subjects(store, [dict(key=track.key, video_id=f'video-{index}',
        title=f'Song {index}', artist=f'Artist {index}', genre='House')
        for index, track in enumerate(tracks)])
    assert publish_current(store, tracks)
    expected = live_group_queries.member_keys(store.conn)
    assert set(expected) == {track.key for track in tracks}

    with store.read_view() as reader:
        assert live_group_queries.member_keys(reader.conn) == expected
        assert reader.taste_groups.head() == store.taste_groups.head()


def test_file_reader_pins_committed_state_without_copying_database(file_backed_store, tmp_path, monkeypatch):
    store = file_backed_store
    store.settings.set_setting('input', 'old')
    def backup(*args, **kwargs):
        pytest.fail('File-backed analytics copied the database')
    monkeypatch.setattr(DiagnosticConnection, 'backup', backup)
    before = set(tmp_path.iterdir())
    try:
        with store.read_snapshot() as snapshot:
            reader = snapshot.store
            assert reader.conn is not store.conn
            store.settings.set_setting('input', 'new')
            assert reader.settings.get_setting('input') == 'old'
            with pytest.raises(sqlite3.DatabaseError, match='not authorized'):
                reader.conn.execute("INSERT INTO settings VALUES ('forbidden','write')")
        assert store.settings.get_setting('forbidden') is None
        assert Analytics(store).value() == 'new'
        added = set(tmp_path.iterdir()) - before
        domains = {
            'policies', 'groups', 'recommendations', 'evidence', 'served', 'collections',
            'metadata', 'metadata-runtime', 'archives', 'policy-history', *file_owners.owners(),
        }
        assert added <= {tmp_path / ('store.db.' + domain) for domain in domains}
        # Empty owner stores still establish their reader-lifetime lock before
        # pinning SQL. They must not create a database or output snapshot.
        for directory in added:
            assert {path.name for path in directory.iterdir()} == {'.readers.lock'}
    finally:
        store.conn.close()


def test_releasing_reader_allows_wal_checkpoint_to_finish(file_backed_store):
    store = file_backed_store
    store.settings.set_setting('input', 'old')
    try:
        store.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        with store.read_snapshot() as snapshot:
            reader = snapshot.store
            for n in range(5):
                store.settings.set_setting('input', str(n))
            assert reader.settings.get_setting('input') == 'old'
            _, frames, checkpointed = store.conn.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
            assert frames > checkpointed
        _, frames, checkpointed = store.conn.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
        assert frames == checkpointed
    finally:
        store.conn.close()


def test_setup_failure_closes_connection(database, monkeypatch):
    connections = []
    def configure(reader):
        connections.append(reader.conn)
        raise ValueError('reader setup failed')
    monkeypatch.setattr(Store, '_configure_connection', configure)
    with pytest.raises(ValueError, match='setup failed'), database.read_view():
        pytest.fail('Reader setup unexpectedly succeeded')
    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        connections[0].execute('SELECT 1')


@pytest.mark.parametrize('failure', [ValueError, activity.WorkClosing])
def test_error_closes_reader_and_closes_reader(database, failure):
    with pytest.raises(failure), database.read_view() as reader:
        raise failure('stop')
    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        reader.conn.execute('SELECT 1')


def test_query_timeout_closes_connection_and_closes_reader(database, monkeypatch):
    clock = [activity.time.monotonic()]
    monkeypatch.setattr(activity.time, 'monotonic', lambda: clock[0])
    with pytest.raises(activity.WorkBudgetExceeded), database.read_view() as reader:
        clock[0] += db_reads.READ_SECONDS + 1
        reader.conn.execute('WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL '
            'SELECT x+1 FROM n WHERE x<100000000) SELECT SUM(x) FROM n').fetchone()
    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        reader.conn.execute('SELECT 1')


def test_waiting_for_metadata_file_lease_is_bounded_and_recovers(file_backed_store):
    store = file_backed_store
    store.settings.set_setting('input', 'old')
    root = metadata_runtime_directory(store.conn)

    def read_value():
        with store.read_view(seconds=.05) as reader:
            return reader.settings.get_setting('input')

    with ThreadPoolExecutor(1) as workers:
        with collector(root) as acquired:
            assert acquired
            pending = workers.submit(read_value)
            with pytest.raises(activity.WorkBudgetExceeded):
                pending.result(timeout=2)
        with store.read_view() as reader:
            assert reader.settings.get_setting('input') == 'old'


def test_worker_snapshot_outlives_request_deadline_but_cancellation_releases_it(database, monkeypatch):
    clock = [activity.time.monotonic()]
    cancelled = [False]
    monkeypatch.setattr(activity.time, 'monotonic', lambda: clock[0])
    with (pytest.raises(activity.WorkClosing), activity.cancellable_work(lambda: cancelled[0]),
          background_reads()):
        with database.read_view() as reader:
            clock[0] += db_reads.READ_SECONDS + 1
            assert reader.settings.get_setting('input') == 'old'
            cancelled[0] = True
            reader.settings.get_setting('input')
    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        reader.conn.execute('SELECT 1')


def test_nested_budget_does_not_extend_callers_deadline(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(activity.time, 'monotonic', lambda: clock[0])
    with pytest.raises(activity.WorkBudgetExceeded), activity.work_budget(2):
        with activity.work_budget(10):
            clock[0] += 3
            activity.check_cancellable_work()


def test_read_inside_owned_write_transaction_keeps_uncommitted_visibility(database, monkeypatch):
    def make_reader(**options):
        pytest.fail('Transaction read opened another connection')
    with monkeypatch.context() as patch:
        patch.setattr(database, '_make_reader', make_reader)
        with database._lock:
            database.conn.execute("UPDATE settings SET value='uncommitted' WHERE key='input'")
            try:
                assert Analytics(database).value() == 'uncommitted'
            finally:
                database.conn.rollback()
    assert database.settings.get_setting('input') == 'old'


@pytest.mark.parametrize('operation', ['summary', 'counts', 'playlist'])
def test_slow_analytics_allows_foreground_write(file_backed_store, monkeypatch, operation):
    store = file_backed_store
    store.tracks.upsert_track('v', 'Song', 'Artist', 'Release', 100, album_browse_id='B')
    store._close_reader_pool(permanent=False)
    started, release = threading.Event(), threading.Event()
    original = store._make_reader
    def make_reader(**options):
        reader = original(**options)
        def trace(sql):
            if 'WITH membership AS MATERIALIZED' in sql or 'WITH observations AS' in sql:
                started.set()
                assert release.wait(5), 'Foreground write blocked behind analytics'
        reader.conn.set_trace_callback(trace)
        return reader
    monkeypatch.setattr(store, '_make_reader', make_reader)
    def calculate():
        if operation == 'playlist':
            return store.charts.get_playlist_playback_stats()
        method = (store.collection.album_listening_summary if operation == 'summary'
                  else store.collection.album_listening_counts)
        return method(['B'])
    try:
        with ThreadPoolExecutor(2) as pool:
            pending = pool.submit(calculate)
            try:
                assert started.wait(5)
                assert pool.submit(store.settings.set_setting, 'foreground', 'saved').result(2) is None
            finally:
                release.set()
            assert pending.result(5) is not None
        assert store.settings.get_setting('foreground') == 'saved'
    finally:
        store.conn.close()


def test_pooled_reader_sees_updated_prepared_mix_listening(file_backed_store):
    store = file_backed_store
    try:
        with store.read_view() as first:
            first_conn = first.conn
            assert first._prepared_mix_listening is None
        marker = object()
        store._prepared_mix_listening = marker
        with store.read_view() as reused:
            assert reused.conn is first_conn
            assert reused._prepared_mix_listening is marker
    finally:
        store.conn.close()


def test_top_level_pinned_read_view_tracks_pinned_epoch(file_backed_store):
    store = file_backed_store
    try:
        with store.read_view(pinned=True) as reader:
            assert reader.conn.in_transaction
            pinned = reader.conn._pinned_epoch
            assert pinned is not None
            assert store.db_epoch(reader.conn) == pinned
            store.settings.set_setting('after_pin', '1')
            # Once a newer write commits, the pinned reader's epoch no longer matches current.
            assert store.db_epoch(reader.conn) is None
        assert reader.conn._pinned_epoch is None
    finally:
        store.conn.close()


def test_memory_reader_db_epoch_invalidates_after_concurrent_write(memory_store):
    """#2428: a :memory: reader copy must not return the writer's newer epoch or poison shared caches."""
    store = memory_store
    with store.read_view() as reader:
        initial = store.db_epoch(reader.conn)
        assert initial is not None
        assert initial == store.db_epoch()
        store.settings.set_setting('after_memory_copy', '1')
        assert store.db_epoch(reader.conn) is None
        # Querying a db_epoch-cached repository method on the stale reader must not store stale data
        # under the writer's newer epoch.
        store._local_display_metadata = None
        reader.tracks.local_display_metadata()
        assert getattr(store, '_local_display_metadata', None) is None


def test_pin_reader_does_not_stamp_stale_wal_snapshot_when_write_races_pin(file_backed_store, monkeypatch):
    """#2423: if a local commit lands between establish_committed_view and _sync_data_version,
    _pin_reader must leave _pinned_epoch=None so db_epoch never stamps stale v1 rows with the v2 epoch."""
    from yt_playlist.core import sqlite_database

    store = file_backed_store
    try:
        store.settings.set_setting('race_key', 'v1')
        real_establish = sqlite_database.establish_committed_view
        raced = []

        def establish_with_concurrent_commit(conn, *, pinned):
            real_establish(conn, pinned=pinned)
            if pinned and not raced:
                raced.append(True)
                store.settings.set_setting('race_key', 'v2')

        monkeypatch.setattr(sqlite_database, 'establish_committed_view', establish_with_concurrent_commit)
        with store.read_view(pinned=True) as reader:
            assert raced == [True]
            assert reader.settings.get_setting('race_key') == 'v1'
            assert reader.conn._pinned_epoch is None
            assert store.db_epoch(reader.conn) is None
        # Subsequent uncontended pinned read sees v2 and stamps the live epoch cleanly.
        with store.read_view(pinned=True) as reader:
            assert reader.settings.get_setting('race_key') == 'v2'
            assert reader.conn._pinned_epoch is not None
            assert store.db_epoch(reader.conn) == reader.conn._pinned_epoch
    finally:
        store.conn.close()
