"""Daily collection yields between bounded batches without losing file custody."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import json
import logging
from yt_playlist.core import sqlite as sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from tests.core.test_action_work_migration import backup
from tests.file_custody_support import expire_file as expired
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, native_sql_calls, without_query_timing,
)
from yt_playlist.core import collection_recovery as recovery
from yt_playlist.repos import collection_documents
from yt_playlist.controllers.collection_retention import CollectionCollector
from yt_playlist.core import activity, fao, work_budget
from yt_playlist.core.activity import Activity, WorkBudgetExceeded
from yt_playlist.composition.store import Store


def finish(store, limit=2000):
    for _ in range(limit):
        store.retention.maintain_collection_recovery()
        if not store.retention.collection_recovery_pending():
            return
    pytest.fail('Bounded collection did not complete')


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema((('rock', 'Rock'), ('jazz', 'Jazz'))) as source:
        assert source.execute('PRAGMA query_only').fetchone()[0] == 1
        assert source.execute("SELECT 1 FROM sqlite_temp_schema WHERE type='trigger' LIMIT 1").fetchone()
        assert not source.execute('PRAGMA foreign_key_check').fetchone()
        assert source.execute('SELECT max(version) FROM schema_changes').fetchone()[0] > 0
        yield source


@pytest.fixture
def file_backed_store(tmp_path, _pristine_current_schema):
    with _file_consumer_store(tmp_path, _pristine_current_schema) as store:
        yield store


def seed_recipe_owners(store, owners):
    # Collection scans SQL custody, not the recipe controller's write policy.
    # Publish real distinct files and insert their complete lower input in one
    # SQL batch instead of admitting and committing each recipe separately.
    rows = []
    with store.conn.atomic():
        for i in range(owners):
            reference = collection_documents.publish(store.conn, 'playlist-recipe', i + 1, {'model': 'fixture', 'value': i})
            rows.append((i + 1, f'owned-{i}', f'{i:032x}', *reference))
        store.conn.executemany(
            "INSERT INTO playlist_scopes(id,provider_playlist_id,kind) VALUES (?,?,'shared')",
            [(f'owned-{i}', f'owned-{i}') for i in range(owners)])
        store.conn.executemany(
            'UPDATE playlist_scopes SET recipe_id=?,recipe_revision=?,recipe_created_at=1,'
            "recipe_model='fixture',recipe_recovery_filename=?,recipe_recovery_digest=?,recipe_recovery_bytes=? "
            'WHERE id=?', [(row[0], *row[2:], row[1]) for row in rows])
    rows = store.conn.execute('SELECT recipe_id,id,recipe_created_at,recipe_model,recipe_recovery_filename,'
                              'recipe_recovery_digest,recipe_recovery_bytes FROM playlist_scopes ORDER BY recipe_id').fetchall()
    assert len(rows) == owners
    assert len({row[4] for row in rows}) == owners
    for i, row in enumerate(rows):
        assert tuple(row[:4]) == (i + 1, f'owned-{i}', 1, 'fixture')
        assert recovery.read(*row[4:], kind='playlist-recipe', owner=i + 1) == {'model': 'fixture', 'value': i}
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
    return owners


def expired_recipe(store, identity, value):
    with store.conn.atomic():
        path = Path(collection_documents.publish(store.conn, 'playlist-recipe', identity, value)[0])
    expired(path)
    return path


def recipe_filenames(conn):
    return {Path(row[0]) for row in conn.execute(
        'SELECT recipe_recovery_filename FROM playlist_scopes WHERE recipe_revision IS NOT NULL')}


@pytest.mark.parametrize('owners,batch_size', [(16, 8), (1024, 32)], ids=['16', '1024'])
def test_batches_bound_candidates_and_allow_read_write_between_turns(
        file_backed_store, monkeypatch, owners, batch_size, record_property):
    store = file_backed_store
    assert seed_recipe_owners(store, owners) == owners
    monkeypatch.setattr(CollectionCollector, 'LIMIT', batch_size)
    held = recipe_filenames(store.conn)
    assert len(held) == owners
    orphaned = {expired_recipe(store, f'orphan-{i}', {'value': i})
                for i in range(45)}
    queries, elapsed = [], []
    store.conn.set_trace_callback(queries.append)
    with closing(sqlite3.connect(store._db_path, timeout=0)) as other:
        other.execute('PRAGMA synchronous=OFF')
        try:
            for tick in range(2000):
                started = time.monotonic()
                removed = store.retention.maintain_collection_recovery()
                elapsed.append(time.monotonic() - started)
                assert 0 <= removed <= batch_size
                # Check that each turn releases both the reader and writer to a separate connection.
                assert other.execute('SELECT count(recipe_id) FROM playlist_scopes').fetchone()[0] == owners
                with other:
                    other.execute("INSERT INTO settings VALUES ('gc-probe','usable') "
                                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
                if tick == 3:
                    store.retention.collections.close()  # A stopped worker loses only its disposable cursor.
                    continue
                if not store.retention.collection_recovery_pending():
                    break
            else:
                pytest.fail('Collection stopped making progress')
        finally:
            store.conn.set_trace_callback(None)
            store.retention.collections.close()
    assert all(path.exists() for path in held)
    assert not any(path.exists() for path in orphaned)
    ownership = [sql for sql in queries if sql.startswith('WITH page AS MATERIALIZED')]
    assert ownership and all(' LIMIT 2048)' in sql for sql in ownership)
    record_property('owner_count', owners)
    record_property('maximum_turn_seconds', max(elapsed))
    record_property('turn_count', len(elapsed))


def test_snapshot_and_retained_action_backup_survive_collection(file_backed_store, tmp_path):
    store = file_backed_store
    account = store.accounts.upsert_account('Owner', None, True)
    store.playlists.upsert_playlist(account, 'SOURCE', 'Source', 2, '', 1)
    original_backup = backup(tmp_path, account, 'SOURCE')
    undo = {'deletions': [{'identity': account, 'ytm': 'SOURCE', 'phase': 'pending',
                          'backup': original_backup}]}
    action = store.actions.record_action('delete_playlist', '{}', '{}', 'delete_pending', json.dumps(undo), 2)
    retained = Path(store.actions.repository.backups(action)[0]['retained_filename'])
    exact = retained.read_bytes()
    store.playlist_recipes.set_recipe('P', {'model': 'old'}, 1)
    old = Path(store.conn.execute("SELECT recipe_recovery_filename FROM playlist_scopes WHERE id='P'").fetchone()[0])
    expired(old)
    with store.read_snapshot() as snapshot:
        reader = snapshot.store
        assert reader.playlist_recipes.get_recipe('P') == {'model': 'old'}
        store.playlist_recipes.set_recipe('P', {'model': 'new'}, 2)
        store.retention.maintain_collection_recovery()
        assert old.exists() and store.retention.collection_recovery_pending()
        assert reader.playlist_recipes.get_recipe('P') == {'model': 'old'}
    finish(store)
    assert not old.exists()
    assert retained.read_bytes() == exact
    assert store.playlist_recipes.get_recipe('P') == {'model': 'new'}


def test_cleanup_after_restart_keeps_the_replacement_selected_during_a_read(tmp_path, _pristine_current_schema):
    with _file_consumer_store(tmp_path, _pristine_current_schema) as store:
        database = store._db_path
        selected = "SELECT recipe_recovery_filename FROM playlist_scopes WHERE id='P'"
        store.playlist_recipes.set_recipe('P', {'model': 'old'}, 1)
        old = Path(store.conn.execute(selected).fetchone()[0])
        expired(old)
        with store.read_view(pinned=True) as reader:
            assert reader.playlist_recipes.get_recipe('P') == {'model': 'old'}
            store.playlist_recipes.set_recipe('P', {'model': 'new'}, 2)
            current = Path(store.conn.execute(selected).fetchone()[0])
            expired(current)
            store.retention.maintain_collection_recovery()
            assert old.exists() and current.exists()
            assert reader.playlist_recipes.get_recipe('P') == {'model': 'old'}
        store.retention.collections.close()

    restarted = Store(database)
    with closing(restarted.conn):
        restarted.init_schema()
        finish(restarted)
        assert not old.exists() and current.exists()
        assert restarted.playlist_recipes.get_recipe('P') == {'model': 'new'}


@pytest.mark.parametrize('rollback', [False, True])
def test_inflight_publication_keeps_file_until_its_writer_finishes(
        file_backed_store, monkeypatch, rollback):
    store = file_backed_store
    writer = Store(store._db_path)
    writer._bind_repositories()
    entered, release = threading.Event(), threading.Event()
    paths = []
    publish = writer.playlist_recipes.files.publish_reserved

    def held_publish(*args, **kwargs):
        result = publish(*args, **kwargs)
        assert not writer.conn.in_transaction
        paths.append(Path(result[0]))
        expired(paths[-1])
        entered.set()
        assert release.wait(15)
        if rollback:
            raise RuntimeError('Interrupted publication')
        return result

    monkeypatch.setattr(writer.playlist_recipes.files, 'publish_reserved', held_publish)
    try:
        with ThreadPoolExecutor(1) as executor:
            job = executor.submit(writer.playlist_recipes.set_recipe, 'P', {'model': 'inflight'}, 1)
            try:
                assert entered.wait(5)
                assert store.retention.maintain_collection_recovery() == 0
                assert paths[0].exists()
                assert not store.conn.in_transaction
            finally:
                release.set()
            if rollback:
                with pytest.raises(RuntimeError, match='Interrupted publication'):
                    job.result(timeout=10)
            else:
                job.result(timeout=10)
        finish(store)
        assert paths[0].exists() is not rollback
    finally:
        release.set()
        writer.conn.close()
        store.retention.collections.close()


def test_interrupted_batch_retains_cursor_and_releases_all_protection(file_backed_store, monkeypatch):
    store = file_backed_store
    orphan = expired_recipe(store, 'orphan', {'exact': [1, 1, 2]})
    with monkeypatch.context() as interrupted:
        from yt_playlist.repos import collection_retention
        interrupted.setattr(collection_retention, 'check_cancellable_work',
                            lambda: (_ for _ in ()).throw(WorkBudgetExceeded('Controlled deadline')))
        assert store.retention.maintain_collection_recovery() == 0
    assert orphan.exists() and store.retention.collection_recovery_pending() and not store.conn.in_transaction
    store.settings.set_setting('after interrupted collection', 'usable')
    finish(store)
    assert not orphan.exists()


@pytest.mark.parametrize('interruption', ['file', 'receipts'])
def test_interrupted_recipe_cleanup_finishes_deleted_file_receipts(file_backed_store, monkeypatch, interruption):
    store = file_backed_store
    versions = []
    for version in range(3):
        store.playlist_recipes.set_recipe('P', {'model': f'v{version}'}, version + 1)
        versions.append(next(iter(recipe_filenames(store.conn))))
    for path in versions[:-1]:
        expired(path)

    def receipts():
        return {row[0] for row in store.conn.execute(
            "SELECT id FROM collection_file_writes WHERE kind='playlist-recipe'")}

    clock = [0]
    delete = fao.delete

    def slow_delete(path, **kwargs):
        deleted = delete(path, **kwargs)
        if deleted:
            clock[0] = 1
        return deleted

    def interrupt_receipts(ids):
        raise WorkBudgetExceeded('Interrupted receipt cleanup')

    with monkeypatch.context() as paused:
        paused.setattr(work_budget, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
        if interruption == 'file':
            paused.setattr(fao, 'delete', slow_delete)
        else:
            paused.setattr(store.retention.collections.repository, 'delete_receipts', interrupt_receipts)
        assert store.retention.maintain_collection_recovery() == (1 if interruption == 'file' else 2)
    assert store.retention.collection_recovery_pending()
    assert receipts() == {int(path.stem) for path in versions}
    finish(store)
    assert not any(path.exists() for path in versions[:-1])
    assert versions[-1].is_file()
    assert receipts() == {int(versions[-1].stem)}


@pytest.fixture
def deadline_store(native_sql_calls, without_query_timing, tmp_path):
    # Preserve all 1,024 owners and the unchanged 1,000-opcode callback interval. The
    # test observes that callback interrupting SQL rather than assuming size.
    # No captured Store view participates in this SQL progress-handler check.
    # The snapshot-retention owner above keeps the real TEMP guard input.
    with bounded_consumer_schema((('rock', 'Rock'), ('jazz', 'Jazz')), snapshot_guards=False) as source:
        with _file_consumer_store(tmp_path, source, snapshot_guards=False) as store:
            assert seed_recipe_owners(store, 1024) == 1024
            yield store


def test_sql_deadline_interrupts_owner_scan_and_preserves_its_batch(
        deadline_store, monkeypatch):
    store = deadline_store
    orphan = expired_recipe(store, 'orphan', {'value': 'unowned'})
    clock, interrupted_queries, interrupted_progress = [0], [], []

    def trace(sql):
        if sql.startswith('WITH page AS MATERIALIZED') and 'recipe_recovery_filename FROM playlist_scopes' in sql:
            interrupted_queries.append(sql)
            clock[0] = 1  # Expire only after SQLite has begun the actual owner query.

    def progress():
        interrupted = activity.interrupt_query()
        if interrupted:
            interrupted_progress.append(interrupted_queries[-1])
        return interrupted

    with monkeypatch.context() as deadline:
        deadline.setattr(work_budget, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
        store.conn.set_trace_callback(trace)
        store.conn.set_progress_handler(progress, 1000)
        try:
            for _ in range(100):
                store.retention.maintain_collection_recovery()
                if interrupted_queries:
                    break
        finally:
            store.conn.set_trace_callback(None)
            store.conn.set_progress_handler(activity.interrupt_query, 1000)
    assert interrupted_queries and interrupted_progress and orphan.exists()
    assert store.retention.collection_recovery_pending() and store.retention.database._collection_orphans.files.batch
    assert not store.conn.in_transaction
    store.settings.set_setting('after SQL deadline', 'usable')
    finish(store)
    assert not orphan.exists()
    assert store.conn.execute('SELECT count(recipe_id) FROM playlist_scopes').fetchone()[0] == 1024


def test_worker_continues_local_batches_without_clients(file_backed_store, monkeypatch):
    from yt_playlist.controllers.recommendation_jobs import CollectionCommands
    from yt_playlist.library import generated_acquisition as playlist_generated
    from yt_playlist.rec import discover, rec_worker

    store = file_backed_store
    monkeypatch.setattr(CollectionCollector, 'LIMIT', 1)
    account = store.accounts.upsert_account('Disconnected', None, True)
    created = -8 * 86400  # Expired before the worker's first sweep at time zero.
    local = store.playlists.create_video_playlist('Unplayed local mix',
        [{'video_id': 'local-song', 'title': 'Song', 'artist': 'Artist'}],
        account_id=account, generated=True, now=created)
    mirrored = store.playlists.upsert_playlist(
        account, 'REMOTE', 'Unplayed mirrored mix', 1, '', created, created_at=created)
    source = store.tracks.upsert_track('remote-song', 'Song', 'Artist', None, None, 0)
    store.playlists.set_playlist_tracks(mirrored, [source])
    store.playlists.mark_generated_playlist('REMOTE')
    before = store.playlists.device_playlist(mirrored)
    orphaned = [expired_recipe(store, f'orphan-{i}', {'value': i})
                for i in range(3)]
    clock, batches, discoveries, generated_batches = [0], [], [], []
    maintain = store.retention.collections.maintain
    generated = playlist_generated.gc_generated_playlists

    def collect():
        batches.append(clock[0])
        return maintain()

    def collect_generated(store, clients, now, **kwargs):
        assert clients == {}
        result = generated(store, clients, now, **kwargs)
        generated_batches.append(result)
        return result

    monkeypatch.setattr(store.retention.collections, 'maintain', collect)
    monkeypatch.setattr(playlist_generated, 'gc_generated_playlists', collect_generated)
    monkeypatch.setattr(discover, 'gc_discovery', lambda ctx, now: discoveries.append(now) or {})
    worker = rec_worker.RecWorker.__new__(rec_worker.RecWorker)
    worker.ctx = SimpleNamespace(store=store, client_provider=lambda: {},
        now_fn=lambda: clock[0], logger=logging.getLogger(__name__))
    worker.work = Activity()
    worker._stop = threading.Event()
    commands = CollectionCommands.for_context(worker.ctx, worker.work)
    commands.generated(True)
    commands.discoveries()
    for _ in range(20):
        commands.recovery()
        store.settings.set_setting('between local batches', str(clock[0]))
        if not commands.recovery_pending():
            break
        clock[0] += 60
    else:
        pytest.fail('Local collection did not finish')
    assert len(batches) > 1 and batches[0] == 0 and max(batches) < 86400
    assert discoveries == [0]
    assert not any(path.exists() for path in orphaned)
    assert len(generated_batches) == 1
    assert [row['playlist_id'] for row in generated_batches[0]] == [local]
    assert Path(generated_batches[0][0]['backup']).exists()
    assert store.playlists.get_playlist(local) is None
    assert store.playlists.device_playlist(mirrored) == before
    assert not store.playlists.cleanup_attempts()
