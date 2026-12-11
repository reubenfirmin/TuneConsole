"""Independent durable-state observations across bounded staging transactions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tests.core.test_predecessor_writes import consumer_installed as installed
from tests.publication_support import output_plan, plan, publish
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, native_sql_calls,
    reuse_reporting_reader,
)
from yt_playlist.core import db_checkpoint
from yt_playlist.repos import recommendation_outputs as outputs
from yt_playlist.core.activity import WorkClosing
from yt_playlist.composition.store import Store
from yt_playlist.repos import recommendation_publication as publication, recommendation_pool_membership as pools


@pytest.fixture(scope='module')
def staging_schema():
    with bounded_consumer_schema(()) as schema:
        yield schema


@pytest.fixture
def output_staging_store(tmp_path, staging_schema, native_sql_calls, monkeypatch):
    # Keep real revision guards, independent readers, files and transactions.
    # Catalog bootstrap and SQL diagnostics are below this staging contract.
    with _file_consumer_store(tmp_path, staging_schema) as store:
        with reuse_reporting_reader(store, monkeypatch):
            yield store


def manifest(store, generation):
    # Observe only committed state from an independent connection.
    with closing(sqlite3.connect(store._db_path.as_uri() + '?mode=ro', uri=True)) as reader:
        return reader.execute('SELECT chunk_key,filename,content_digest,byte_size FROM recommendation_chunks '
                              'WHERE generation_id=? ORDER BY chunk_key', (generation,)).fetchall()


def test_failed_first_candidate_batch_rolls_back_its_new_pool_header(file_backed_store, monkeypatch):
    store = file_backed_store
    prepared = plan(store, 'first-batch', count=130)

    def interrupted(*args, **kwargs):
        raise WorkClosing('first batch interrupted')

    monkeypatch.setattr(pools, 'append', interrupted)
    with store.recommendations.build(prepared) as build:
        with pytest.raises(WorkClosing, match='first batch interrupted'):
            store.recommendations.stage(prepared, build)
    assert not store.conn.execute('SELECT 1 FROM recommendation_pools WHERE content_digest=?',
                                  (prepared.slots[0].pool.content_digest,)).fetchone()
    assert not publication.active_generations(store)
    assert not publication.active_pools(store)
    assert store.recommendations.head('home') is None
    assert not store.conn.in_transaction


def test_failed_slot_attachment_leaves_unsealed_pool_without_blocking_fresh_build(file_backed_store):
    from dataclasses import replace

    store = file_backed_store
    previous = publish(store, plan(store, 'previous'))
    prepared = plan(store, 'attachment-failure', count=130)
    store.conn.execute('CREATE TEMP TRIGGER reject_slot BEFORE INSERT ON recommendation_surface_pools '
        "BEGIN SELECT RAISE(ABORT, 'attachment interrupted'); END")
    with store.recommendations.build(prepared) as build:
        with pytest.raises(sqlite3.IntegrityError, match='attachment interrupted'):
            store.recommendations.stage(prepared, build)
    pool_id, complete = store.conn.execute('SELECT id,complete FROM recommendation_pools WHERE content_digest=?',
                                           (prepared.slots[0].pool.content_digest,)).fetchone()
    assert complete == 0
    assert store.conn.execute('SELECT count(*) FROM recommendation_candidates WHERE pool_id=?',
                              (pool_id,)).fetchone()[0] == 130
    assert store.recommendations.head('home')['id'] == previous.generation_id
    store.conn.execute('DROP TRIGGER reject_slot')
    # A clean replacement build with the same content_digest succeeds immediately despite the unsealed pool.
    fresh = replace(prepared, external_key='attachment-retry')
    with store.recommendations.build(fresh) as replacement:
        store.recommendations.stage(fresh, replacement)
        store.recommendations.publish(fresh, replacement, 12)
    assert store.recommendations.head('home')['id'] == replacement.generation_id
    assert len(store.recommendations.page('home', 'all', 'wheelhouse', limit=256)) == 130
    while store.recommendations.cleanup():
        pass
    assert store.conn.execute('SELECT count(*) FROM recommendation_pools').fetchone()[0] == 1


def test_cancelled_output_batch_keeps_only_committed_prefix_and_allows_fresh_replacement(
        output_staging_store, monkeypatch):
    from dataclasses import replace

    store = output_staging_store
    previous = publish(store, plan(store, 'previous'))
    prepared = output_plan(store, 'interrupted-files', 35)
    real_publish = store.recommendations.files.publish_reserved
    produced = []

    def interrupted(identity, encoded, **kwargs):
        assert not store._lock.held_by_current_thread and not store.conn.in_transaction
        if len(produced) == 18:
            raise WorkClosing('file publication interrupted')
        result = real_publish(identity, encoded, **kwargs)
        produced.append(result)
        return result

    monkeypatch.setattr(store.recommendations.files, 'publish_reserved', interrupted)
    with store.recommendations.build(prepared) as build:
        with pytest.raises(WorkClosing, match='file publication interrupted'):
            store.recommendations.stage(prepared, build)
    committed = manifest(store, build.generation_id)
    assert len(committed) == 16
    assert all(Path(filename).is_file() for filename, _, _ in produced[:16])
    assert all(not Path(filename).exists() for filename, _, _ in produced[16:])
    assert store.recommendations.head('home')['id'] == previous.generation_id

    monkeypatch.setattr(store.recommendations.files, 'publish_reserved', real_publish)
    fresh = replace(prepared, external_key='interrupted-files-fresh')
    with store.recommendations.build(fresh) as replacement:
        store.recommendations.stage(fresh, replacement)
        store.recommendations.publish(fresh, replacement, 12)
    assert len(manifest(store, replacement.generation_id)) == 35
    for index in range(35):
        assert store.recommendations.output('home', f'chunk-{index:02d}') == {'title': f'Output {index}'}
    while store.recommendations.cleanup():
        pass
    assert not store.conn.execute('SELECT 1 FROM recommendation_generations WHERE id=?',
                                  (build.generation_id,)).fetchone()


def test_failed_manifest_transaction_reclaims_after_reopen_and_allows_fresh_build(file_backed_store):
    from dataclasses import replace

    store = file_backed_store
    prepared = output_plan(store, 'interrupted-owner', 35)
    store.conn.execute("CREATE TEMP TRIGGER reject_output BEFORE UPDATE OF chunk_id ON collection_file_writes "
        "WHEN NEW.chunk_id IS NOT NULL AND NEW.owner_id->>3='chunk-17' "
        "BEGIN SELECT RAISE(ABORT, 'owner interrupted'); END")
    with store.recommendations.build(prepared) as build:
        with pytest.raises(sqlite3.IntegrityError, match='owner interrupted'):
            store.recommendations.stage(prepared, build)
    committed = manifest(store, build.generation_id)
    assert len(committed) == 16
    assert store.recommendations.head('home') is None
    path = store._db_path
    store.conn.close()
    reopened = Store(path)
    try:
        reopened.init_schema()
        assert manifest(reopened, build.generation_id) == committed
        # After reopen, the abandoned building generation is immediately reclaimable.
        while reopened.recommendations.cleanup():
            pass
        assert manifest(reopened, build.generation_id) == []
        fresh = replace(prepared, external_key='interrupted-owner-fresh')
        with reopened.recommendations.build(fresh) as replacement:
            reopened.recommendations.stage(fresh, replacement)
            assert len(manifest(reopened, replacement.generation_id)) == 35
            reopened.recommendations.publish(fresh, replacement, 12)
        assert reopened.recommendations.output('home', 'chunk-17') == {'title': 'Output 17'}
        assert not reopened.conn.execute('PRAGMA foreign_key_check').fetchall()
    finally:
        reopened.conn.close()


def test_cancellation_between_manifest_rows_rolls_back_the_whole_batch(file_backed_store, monkeypatch):
    from dataclasses import replace

    store = file_backed_store
    prepared = output_plan(store, 'cancel-owner-rows', 17)
    original, calls = publication._output, []

    def interrupted(conn, *args):
        original(conn, *args)
        calls.append(True)
        if len(calls) == 2:
            raise WorkClosing('cancelled between owner rows')

    monkeypatch.setattr(publication, '_output', interrupted)
    with store.recommendations.build(prepared) as build:
        with pytest.raises(WorkClosing, match='cancelled between owner rows'):
            store.recommendations.stage(prepared, build)
    assert manifest(store, build.generation_id) == []
    assert not store.conn.in_transaction
    assert store.recommendations.head('home') is None
    monkeypatch.setattr(publication, '_output', original)
    fresh = replace(prepared, external_key='cancel-owner-rows-fresh')
    with store.recommendations.build(fresh) as replacement:
        store.recommendations.stage(fresh, replacement)
    assert len(manifest(store, replacement.generation_id)) == 17


def test_process_exit_before_manifest_commit_allows_immediate_cleanup_and_fresh_publication(output_staging_store):
    from dataclasses import replace

    store = output_staging_store
    previous = publish(store, plan(store, 'previous'))
    prepared = output_plan(store, 'process-exit', 35)
    # The child exits immediately after its eighteenth durable file, before
    # any owner from the second batch is committed or its contexts unwind.
    child = subprocess.run([sys.executable, '-c', '''
import os
import sys
from tests.publication_support import output_plan
from yt_playlist.repos import schema_inspection
from yt_playlist.composition.store import Store

store = Store(sys.argv[1])
with schema_inspection.reuse_tables(store.conn):
    store.init_schema()
prepared = output_plan(store, 'process-exit', 35)
original, produced = store.recommendations.files.publish_reserved, []
def exit_after_file(*args, **kwargs):
    result = original(*args, **kwargs)
    produced.append(result)
    if len(produced) == 18:
        os._exit(73)
    return result
store.recommendations.files.publish_reserved = exit_after_file
with store.recommendations.build(prepared) as build:
    store.recommendations.stage(prepared, build)
raise AssertionError('Expected abrupt process exit')
''', str(store._db_path)], capture_output=True, text=True, timeout=40)
    assert child.returncode == 73, child.stderr
    abandoned_id = store.conn.execute(
        'SELECT id FROM recommendation_generations WHERE external_key=?', ('process-exit',)).fetchone()[0]
    committed = manifest(store, abandoned_id)
    assert len(committed) == 16
    assert store.recommendations.head('home')['id'] == previous.generation_id
    # Parent immediately reclaims the crashed child's abandoned generation (0s wait) and publishes fresh output.
    fresh = replace(prepared, external_key='process-exit-fresh')
    with store.recommendations.build(fresh) as replacement:
        store.recommendations.stage(fresh, replacement)
        assert len(manifest(store, replacement.generation_id)) == 35
        store.recommendations.publish(fresh, replacement, 12)
    while store.recommendations.cleanup():
        pass
    assert not store.conn.execute('SELECT 1 FROM recommendation_generations WHERE id=?', (abandoned_id,)).fetchone()
    assert store.recommendations.output('home', 'chunk-18') == {'title': 'Output 18'}
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()


def test_file_collector_cannot_retire_a_batch_before_its_manifest_commit(file_backed_store, monkeypatch):
    store = file_backed_store
    prepared = output_plan(store, 'file-custody', 20)
    real_publish, published, attempts = store.recommendations.files.publish_reserved, [], []

    def collect(root):
        collector = outputs.OrphanCollector(root)
        try:
            with closing(sqlite3.connect(store._db_path)) as connection:
                return collector.step(connection)
        finally:
            collector.close()

    with store.recommendations.build(prepared) as build, ThreadPoolExecutor(1) as maintenance:
        def observed(identity, encoded, **kwargs):
            assert not store._lock.held_by_current_thread and not store.conn.in_transaction
            result = real_publish(identity, encoded, **kwargs)
            published.append(result)
            if len(published) == 16:
                assert manifest(store, build.generation_id) == []
                progress = maintenance.submit(collect, store.recommendations.files.root).result(3)
                attempts.append(progress)
                assert progress.blocked and progress.files == 0
                assert all(Path(filename).is_file() for filename, _, _ in published)
            return result

        monkeypatch.setattr(store.recommendations.files, 'publish_reserved', observed)
        store.recommendations.stage(prepared, build)
    assert len(attempts) == 1
    assert len(manifest(store, build.generation_id)) == 20
    assert outputs.collect_orphans(store.conn) == 0


def test_batched_manifests_yield_to_foreground_and_preserve_pinned_last_good(file_backed_store, monkeypatch):
    store = file_backed_store
    previous = publish(store, plan(store, 'previous'))
    prepared = output_plan(store, 'bounded-manifests', 35)
    original, counts = publication.staging_write, []
    with store.read_view() as pinned, ThreadPoolExecutor(1) as foreground:
        assert pinned.recommendations.head('home')['id'] == previous.generation_id

        @contextmanager
        def observed(repo, **kwargs):
            with original(repo, **kwargs) as conn:
                yield conn
            assert not repo._lock.held_by_current_thread and not conn.in_transaction
            generation = conn.execute('SELECT id FROM recommendation_generations WHERE external_key=?',
                                      (prepared.external_key,)).fetchone()[0]
            current = len(manifest(store, generation))
            counts.append(current)
            assert pinned.recommendations.head('home')['id'] == previous.generation_id
            foreground.submit(store.settings.set_setting, 'foreground-during-output-stage', 'saved').result(5)

        monkeypatch.setattr(publication, 'staging_write', observed)
        with store.recommendations.build(prepared) as build:
            store.recommendations.stage(prepared, build)
    increments = [right - left for left, right in zip([0] + counts, counts)]
    assert [size for size in increments if size] == [16, 16, 3]
    assert store.settings.get_setting('foreground-during-output-stage') == 'saved'
    assert store.recommendations.head('home')['id'] == previous.generation_id


def test_staging_checkpoint_failure_keeps_durable_success_and_original_policy(file_backed_store, monkeypatch):
    store = file_backed_store
    prepared = output_plan(store, 'checkpoint-unavailable', 17)
    store.conn.execute('PRAGMA wal_autocheckpoint=17')
    synchronous = store.conn.execute('PRAGMA synchronous').fetchone()[0]
    attempted = []

    def unavailable(*args, **kwargs):
        assert not store._lock.held_by_current_thread and not store.conn.in_transaction
        assert store.conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0] == 17
        assert store.conn.execute('PRAGMA synchronous').fetchone()[0] == synchronous
        attempted.append(args)
        raise sqlite3.OperationalError('controlled unavailable checkpoint')

    checkpoint_sqlite = SimpleNamespace(**vars(sqlite3))
    checkpoint_sqlite.connect = unavailable
    monkeypatch.setattr(db_checkpoint, 'sqlite3', checkpoint_sqlite)
    with store.recommendations.build(prepared) as build:
        store.recommendations.stage(prepared, build)
        assert attempted
        assert len(manifest(store, build.generation_id)) == 17
        assert store.conn.execute('SELECT status FROM recommendation_generations WHERE id=?',
                                  (build.generation_id,)).fetchone()[0] == 'building'
        store.recommendations.publish(prepared, build, 12)
    assert store.recommendations.output('home', 'chunk-16') == {'title': 'Output 16'}


@pytest.mark.usefixtures('native_sql_calls')
def test_staging_keeps_installed_layouts_writable_without_changing_migration_history(installed):
    store, _ = installed
    first = publish(store, plan(store, 'last-good'))
    prepared = output_plan(store, 'installed-batches', 17)
    with store.recommendations.build(prepared) as build, store.read_snapshot() as pinned:
        assert pinned.store.recommendations.head('home')['id'] == first.generation_id
        store.recommendations.stage(prepared, build)
        assert store.recommendations.head('home')['id'] == first.generation_id
        store.recommendations.publish(prepared, build, 12)
        assert pinned.store.recommendations.head('home')['id'] == first.generation_id
    assert store.recommendations.head('home')['id'] == build.generation_id
    assert store.recommendations.output('home', 'chunk-16') == {'title': 'Output 16'}
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
