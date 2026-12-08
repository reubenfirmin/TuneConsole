"""Last-good typed publications survive interrupted staging and failed cutovers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import sqlite3

import pytest

from tests.publication_support import plan, publish, stage
from tests.store_fixture_support import (
    bounded_consumer_schema, file_consumer_store as file_backed_store,
    native_sql_calls, without_query_timing,
)
from yt_playlist.core import recommendation_pools as pools
from yt_playlist.repos import schema_inspection
from yt_playlist.core.activity import WorkClosing, WorkBudgetExceeded
from yt_playlist.core.migrations import current
from yt_playlist.core.migrations.runner import MigrationError
from yt_playlist.composition.store import Store
from yt_playlist.repos import recommendation_pool_membership, recommendation_publication as publication


pytestmark = pytest.mark.usefixtures('without_query_timing')


@pytest.fixture(scope='session')
def _pristine_current_schema(_pristine_empty_schema):
    return _pristine_empty_schema


@pytest.fixture
def database(file_backed_store):
    return file_backed_store


@pytest.mark.parametrize('kind,name', [
    ('INDEX', 'uq_recommendation_sealed_pool_digest'),
    ('TRIGGER', 'frozen_recommendation_candidates_update'),
    ('TRIGGER', 'recommendation_generation_transition')])
def test_schema_validation_requires_publication_constraints(database, kind, name):
    database.conn.execute(f'DROP {kind} {name}')
    with pytest.raises(MigrationError, match=name):
        current.validate(database.conn)


def test_staging_releases_writer_between_bounded_commits_and_keeps_last_good_visible(database, monkeypatch):
    old = publish(database, plan(database, 'old'))
    prepared = plan(database, 'new', count=3 * publication.BATCH_ROWS + 7,
                    value={'title': 'café 🎵' * 1000})
    original, sizes = publication.staging_write, []
    with ThreadPoolExecutor(1) as foreground:
        @contextmanager
        def observed(repo, **kwargs):
            with original(repo, **kwargs) as conn:
                before = conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0]
                yield conn
                sizes.append(conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0] - before)
            assert not repo._lock.held_by_current_thread and not repo.conn.in_transaction
            assert database.recommendations.head('home')['id'] == old.generation_id
            foreground.submit(database.settings.set_setting, 'foreground', 'saved').result(5)

        monkeypatch.setattr(publication, 'staging_write', observed)
        build = stage(database, prepared)
    monkeypatch.setattr(publication, 'staging_write', original)
    assert max(sizes) == publication.BATCH_ROWS
    assert sum(size > 0 for size in sizes) == 4
    database.recommendations.publish(prepared, build, 11)
    assert database.recommendations.output('home', 'fixture') == {'title': 'café 🎵' * 1000}


def test_interrupted_build_is_reclaimable_after_reopen_and_fresh_build_succeeds(
        native_sql_calls, file_backed_store, monkeypatch):
    from tests.genre_catalog_support import bound_catalog

    bound_catalog(monkeypatch, entries=())
    database = file_backed_store
    path = database._db_path
    prepared = plan(database, 'interrupted', count=400)
    append = recommendation_pool_membership.append

    def interrupted(conn, identity, candidates, start):
        if start == publication.BATCH_ROWS * 2:
            raise WorkClosing('injected shutdown')
        return append(conn, identity, candidates, start)

    monkeypatch.setattr(recommendation_pool_membership, 'append', interrupted)
    with database.recommendations.build(prepared) as build:
        with pytest.raises(WorkClosing, match='injected shutdown'):
            database.recommendations.stage(prepared, build)
    assert database.conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0] == publication.BATCH_ROWS * 2
    database.conn.close()

    monkeypatch.setattr(recommendation_pool_membership, 'append', append)
    database = Store(path)
    try:
        database.conn.execute('PRAGMA synchronous=OFF')
        with schema_inspection.reuse_tables(database.conn):
            database.init_schema()
        # A fresh build with the same pool content_digest publishes immediately after reopen,
        # and cleanup immediately reclaims the abandoned build and its incomplete pool.
        fresh = replace(prepared, external_key='replacement')
        publish(database, fresh)
        while database.recommendations.cleanup():
            pass
        assert len(database.recommendations.page('home', 'all', 'wheelhouse', limit=512)) == 400
        assert database.conn.execute('SELECT count(*) FROM recommendation_generations').fetchone()[0] == 1
        assert database.conn.execute('SELECT count(*) FROM recommendation_pools').fetchone()[0] == 1
    finally:
        database.conn.close()


@pytest.mark.parametrize('outcome', ['success', 'stale', 'failure'])
def test_heads_commit_before_the_settings_acknowledgement(database, outcome):
    old = publish(database, plan(database, 'old'))
    new_plan = plan(database, 'new')
    build = stage(database, new_plan)
    database.settings.set_setting('input', 'old')
    with database.read_snapshot() as snapshot:
        assert snapshot.store.settings.get_setting('input') == 'old'
        assert snapshot.store.recommendations.head('home')['id'] == old.generation_id
        snapshot.release_reader()
        if outcome == 'stale':
            database.settings.set_setting('input', 'changed')
        def finish():
            database.recommendations.publish(new_plan, build, 12)
            if outcome == 'failure':
                raise ValueError('injected cutover failure')
            database.settings.publish_values({'published': 'new'})
        if outcome == 'failure':
            with pytest.raises(ValueError, match='injected cutover'):
                snapshot.publish_ordered(finish, validate_inputs=True)
        else:
            assert snapshot.publish_ordered(finish, validate_inputs=True) is (outcome == 'success')
    succeeded = outcome == 'success'
    for surface in ('home', 'fresh'):
        assert database.recommendations.head(surface)['id'] == (old if outcome == 'stale' else build).generation_id
    assert database.settings.get_setting('published') == ('new' if succeeded else None)
    assert not database.conn.in_transaction


def test_changed_head_rejects_old_snapshot_but_private_staging_does_not(database):
    old = publish(database, plan(database, 'old'))
    prepared = plan(database, 'new', value={'title': 'old'})
    with database.read_snapshot() as snapshot:
        assert snapshot.store.recommendations.mix_head_ids()['home'] == old.generation_id
        snapshot.release_reader()
        build = stage(database, prepared)
        assert snapshot.publish_ordered(lambda: database.settings.publish_values({'same': 'accepted'}), validate_inputs=True)
    with database.read_snapshot() as snapshot:
        assert snapshot.store.recommendations.mix_head_ids()['home'] == old.generation_id
        snapshot.release_reader()
        database.recommendations.publish(prepared, build, 12)
        assert not snapshot.publish_ordered(lambda: database.settings.publish_values({'stale': 'forbidden'}), validate_inputs=True)
    assert database.settings.get_setting('same') == 'accepted'
    assert database.settings.get_setting('stale') is None


def test_cleanup_is_bounded_keeps_active_generation_and_preserves_pinned_reader(database):
    old = publish(database, plan(database, 'old', count=1100))
    new_plan = plan(database, 'new', count=1)
    # A reporting reader can observe later commits. This contract explicitly
    # owns the pinned generation while its old rows and files are retired.
    with database.read_snapshot() as snapshot:
        reader = snapshot.store
        assert reader.recommendations.head('home')['id'] == old.generation_id
        new = publish(database, new_plan)
        for _ in range(20):
            retired = publication.cleanup_generations(database.recommendations.repository)
            assert retired.rows <= publication.CLEANUP_ROWS
            retired_pools = publication.cleanup_pools(database.recommendations.repository)
            assert retired_pools.rows <= publication.CLEANUP_ROWS
            if not retired and not retired_pools:
                break
        else:
            pytest.fail('Bounded cleanup did not finish')
        assert len(reader.recommendations.page('home', 'all', 'wheelhouse', after=1023)) == 76
        assert reader.recommendations.output('home', 'fixture') == {'title': 'old'}
    assert database.recommendations.head('home')['id'] == new.generation_id
    assert database.recommendations.output('home', 'fixture') == {'title': 'new'}
    assert not database.conn.execute('PRAGMA foreign_key_check').fetchall()


def test_low_disk_space_during_staging_keeps_last_good_publication(database, monkeypatch):
    old = publish(database, plan(database, 'old'))
    prepared = plan(database, 'new', count=400)
    append = recommendation_pool_membership.append
    def full(conn, identity, candidates, start):
        if start >= publication.BATCH_ROWS:
            raise RuntimeError('injected full disk')
        return append(conn, identity, candidates, start)
    monkeypatch.setattr(recommendation_pool_membership, 'append', full)
    with pytest.raises(RuntimeError, match='injected full disk'):
        stage(database, prepared)
    assert database.recommendations.head('home')['id'] == old.generation_id
    assert not database.conn.in_transaction


def test_incomplete_build_cannot_publish_or_seal_with_rank_gap(database):
    prepared = plan(database, 'incomplete', count=400)
    with database.recommendations.build(prepared) as build:
        with database.conn:
            database.conn.execute('BEGIN IMMEDIATE')
            identity = publication._create_pool(database.conn, prepared.slots[0].pool)
            recommendation_pool_membership.append(database.conn, identity, prepared.slots[0].pool.candidates[:128], 0)
        with pytest.raises(sqlite3.IntegrityError, match='incomplete'):
            database.recommendations.publish(prepared, build, 12)
        with database.conn:
            database.conn.execute('BEGIN IMMEDIATE')
            recommendation_pool_membership.append(database.conn, identity, prepared.slots[0].pool.candidates[256:257], 256)
        # Private rows may arrive out of order; a gap must never be sealed or served.
        with pytest.raises(ValueError, match='incomplete membership'):
            recommendation_pool_membership.verify(database.conn, identity, prepared.slots[0].pool)
        with pytest.raises(sqlite3.IntegrityError), database.conn:
            database.conn.execute('UPDATE recommendation_pools SET complete=1 WHERE id=?', (identity,))
    assert database.recommendations.head('home') is None


def test_concurrent_builds_sharing_same_pool_digest_both_succeed(database):
    first_plan = plan(database, 'concurrent-1')
    second_plan = replace(first_plan, external_key='concurrent-2')
    with database.recommendations.build(first_plan) as build1, database.recommendations.build(second_plan) as build2:
        id1, sealed1, _ = database.recommendations.repository.begin_pool(build1, first_plan.slots[0].pool)
        id2, sealed2, _ = database.recommendations.repository.begin_pool(build2, second_plan.slots[0].pool)
        assert not sealed1 and not sealed2 and id1 != id2
        attached1 = database.recommendations.repository.attach_pool(
            build1, first_plan.slots[0], id1, first_plan.slots[0].pool.content_digest)
        # Second build encounters the sealed-pool unique conflict and seamlessly attaches build1's sealed pool.
        attached2 = database.recommendations.repository.attach_pool(
            build2, second_plan.slots[0], id2, second_plan.slots[0].pool.content_digest)
        assert attached1 == id1 and attached2 == id1
    while database.recommendations.cleanup():
        pass
    assert database.conn.execute('SELECT count(*) FROM recommendation_pools').fetchone()[0] == 0


def test_abandoned_build_cleans_up_immediately_without_partial_exposure(database):
    prepared = plan(database, 'abandoned', count=400)
    stage(database, prepared)
    # Once the build context has exited without publishing, cleanup reclaims it immediately (no lease wait).
    assert database.recommendations.cleanup()
    while database.recommendations.cleanup():
        pass
    assert database.recommendations.head('home') is None
    replacement = publish(database, replace(prepared, external_key='replacement'))
    assert database.recommendations.head('home')['id'] == replacement.generation_id
    assert len(database.recommendations.page('home', 'all', 'wheelhouse', limit=512)) == 400


def test_retired_replacement_cannot_replace_the_domain_owner(database):
    old = publish(database, plan(database, 'old'))
    with pytest.raises(ValueError, match='Unknown recommendation surface'):
        database.rec_proposals.put_proposals('mode_bundles', {'replacement': True}, 3)
    assert not database.conn.execute("SELECT 1 FROM sqlite_schema WHERE name='rec_proposals'").fetchone()
    assert database.recommendations.head('home')['id'] == old.generation_id


def test_database_rejects_mutating_or_cleaning_published_state(database):
    publish(database, plan(database, 'published'))
    for sql in ('UPDATE recommendation_candidates SET score=score', 'DELETE FROM recommendation_candidates',
                "UPDATE recommendation_generations SET status='building'",
                'DELETE FROM collection_file_writes WHERE chunk_id IS NOT NULL'):
        with pytest.raises(sqlite3.IntegrityError), database.conn:
            database.conn.execute(sql)
    assert database.recommendations.output('home', 'fixture') == {'title': 'published'}


@pytest.mark.parametrize('value,expected', [(None, False), ({}, False), ([], True), ({'all': {}}, True)])
def test_presence_matches_output_contract_without_reading_files(database, monkeypatch, value, expected):
    database.rec_proposals.put_proposals('trend_rollups', value, 1)
    from yt_playlist.repos import recommendation_outputs
    monkeypatch.setattr(recommendation_outputs, 'read', lambda *a, **k: pytest.fail('Presence loaded output bytes'))
    assert database.rec_proposals.has_proposals('trend_rollups') is expected


def test_shared_pool_projection_does_not_inflate_mode_copies(database, monkeypatch):
    prepared = plan(database, 'shared', count=100)
    prepared = replace(prepared, slots=(*prepared.slots,
        publication.Slot('home', 'smaller-genre', 'wheelhouse', prepared.slots[0].pool)))
    publish(database, prepared)
    from yt_playlist.core import json_cache
    monkeypatch.setattr(json_cache, 'unpack', lambda *a: pytest.fail('Typed projection decoded a global bundle'))
    assert database.conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0] == 100
    assert database.recommendations.page('home', 'all', 'wheelhouse') == database.recommendations.page('home', 'smaller-genre', 'wheelhouse')
