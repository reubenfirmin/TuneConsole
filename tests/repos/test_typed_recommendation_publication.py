"""Real SQL for bounded ranks, private leases, publication and shared lifetime."""
from dataclasses import replace
import sqlite3

import pytest

from tests.recommendation_support import seed_compact_group_history
from tests.file_custody_support import expire_file
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, native_sql_calls,
    reuse_reporting_reader, without_query_timing,
)
from yt_playlist.core import recommendation_pools as pools
from yt_playlist.repos import recommendation_outputs as outputs
from yt_playlist.repos import recommendation_custody, recommendation_pool_membership
from yt_playlist.core.activity import WorkClosing, WorkBudgetExceeded
from yt_playlist.repos import recommendation_publication as publication


pytestmark = pytest.mark.usefixtures('without_query_timing', 'native_sql_calls')


@pytest.fixture
def recommendations(tmp_path, _pristine_current_schema, monkeypatch):
    # Publication consumes real current groups, without replaying the retired
    # v69 input and three group/policy/recommendation conversion boundaries.
    with _file_consumer_store(tmp_path, _pristine_current_schema) as store:
        with reuse_reporting_reader(store, monkeypatch):
            seed_compact_group_history(store)
        assert {group['group_id'] for group in store.taste_groups.head()['groups']} == {
            'first-leaf', 'second-leaf'}
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
        yield store


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema((('house', 'House'),)) as schema:
        yield schema


@pytest.fixture
def recommendation_reads(recommendations, monkeypatch):
    # Keep actual SQL publication and its snapshots; reporting consumes one
    # ordinary private reader rather than rebuilding repositories for each read.
    with reuse_reporting_reader(recommendations, monkeypatch):
        yield recommendations


def plan(store, key='one', *, candidates=None, fingerprint='a' * 64, group=1):
    pool = pools.prepare('wheelhouse', fingerprint, 'card',
                         candidates if candidates is not None else [pools.Candidate(1, .9), pools.Candidate(2, .7)])
    return publication.Plan(key, 1, 10,
        (publication.Slot('home', 'all', 'wheelhouse', pool), publication.Slot('home', 'small-genre', 'wheelhouse', pool)),
        (publication.Output('home', 'framing', outputs.encode('home', 'framing', {'title': key})),))


def publish(store, prepared):
    with store.recommendations.build(prepared) as build:
        store.recommendations.stage(prepared, build)
        store.recommendations.publish(prepared, build, 11)
        return build


def collect(store):
    for _ in range(200):
        if not store.recommendations.cleanup():
            break
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
    else:
        pytest.fail('Bounded recommendation cleanup did not finish')


def test_partial_rows_are_hidden_until_one_atomic_head_switch(recommendation_reads):
    store = recommendation_reads
    prepared = plan(store)
    prepared = replace(prepared, slots=prepared.slots + tuple(
        replace(prepared.slots[0], mode_key=f'genre-{i}') for i in range(18)))
    with store.recommendations.build(prepared) as build:
        assert store.recommendations.head('home') is None
        assert store.recommendations.page('home', 'all', 'wheelhouse') == []
        store.recommendations.stage(prepared, build)
        assert store.recommendations.head('home') is None
        assert store.conn.execute('SELECT status FROM recommendation_generations').fetchone()[0] == 'building'
        with pytest.raises(RuntimeError, match='idle connection'), store.conn:
            store.conn.execute('BEGIN IMMEDIATE')
            store.recommendations.publish(prepared, build, 11)
        store.recommendations.publish(prepared, build, 11)
    assert store.recommendations.head('home')['id'] == build.generation_id
    assert [row['key'] for row in store.recommendations.page('home', 'small-genre', 'wheelhouse')] == ['one', 'two']
    assert [row['key'] for row in store.recommendations.page('home', 'genre-17', 'wheelhouse')] == ['one', 'two']
    assert len(store.recommendations.selections('home', 'wheelhouse')) == 20
    assert store.recommendations.output('home', 'framing') == {'title': 'one'}
    assert not store.conn.execute("SELECT 1 FROM recommendation_generations WHERE status='building'").fetchone()
    assert store.conn.execute('SELECT count(*) FROM recommendation_pools').fetchone()[0] == 1
    assert store.conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0] == 2


def test_queried_bundle_framing_is_typed_and_frozen_with_its_generation(recommendations):
    store = recommendations
    framing = publication.Framing(presence=2047, comfort_pool=17, year_low=1987, year_high=2004,
        full_pools=True, unmodeled=False, musical_generation='musical-input-sha', radio_generation='model-7',
        radio_space='embedding-space', intensity_version=1, radio_profile_version='profile-2',
        vibe_version='vibes-5', vibe_profile_version='profile-2')
    prepared = replace(plan(store), framing=framing)
    build = publish(store, prepared)
    actual = store.recommendations.framing('home')
    assert actual['generation_id'] == build.generation_id
    assert (actual['year_low'], actual['year_high'], actual['comfort_pool'], actual['radio_space']) == (1987, 2004, 17, 'embedding-space')
    for sql in ('UPDATE recommendation_generations SET comfort_pool=0',
                'UPDATE recommendation_generations SET presence=NULL'):
        with pytest.raises(sqlite3.IntegrityError), store.conn:
            store.conn.execute(sql)
    with pytest.raises(ValueError, match='framing'):
        with store.recommendations.build(replace(prepared, external_key='bad-year-bands',
                                                 framing=replace(framing, year_high=1900))):
            pass


def test_publication_checkpoints_release_the_writer_between_candidate_prefixes(recommendations):
    store = recommendations
    count = publication.BATCH_ROWS + 1
    with store.conn:
        store.conn.executemany('INSERT INTO recordings(id,identity_key) VALUES (?,?)',
                               [(i, f'recording-{i}') for i in range(3, count + 1)])
    prepared = plan(store, candidates=[pools.Candidate(i, 1 / i) for i in range(1, count + 1)])
    with store.recommendations.build(prepared) as build:
        prefixes = []

        def flush_measurements():
            assert not store.conn.in_transaction
            assert store.recommendations.head('home') is None
            prefixes.append(store.conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0])
            store.rec_ledger.bump_card_view('card', len(prefixes))

        assert store.recommendations.stage(prepared, build, checkpoint=flush_measurements)
        assert publication.BATCH_ROWS in prefixes
        assert prefixes[-1] == count
        store.recommendations.publish(prepared, build, 12)
    assert store.recommendations.head('home')['id'] == build.generation_id


@pytest.mark.parametrize('interruption', ['closing', 'superseded'])
def test_interrupted_build_does_not_block_fresh_build_with_same_pool_digest(recommendations, monkeypatch, interruption):
    store = recommendations
    with store.conn:
        store.conn.executemany('INSERT INTO recordings(id,identity_key) VALUES (?,?)',
                               [(i, f'recording-{i}') for i in range(3, 303)])
    prepared = plan(store, 'interrupted', candidates=[pools.Candidate(i, 1 / i) for i in range(1, 303)])
    original, interrupted = recommendation_pool_membership.append, False

    def append(conn, pool, candidates, start):
        nonlocal interrupted
        if start and not interrupted:
            interrupted = True
            raise WorkClosing('controlled interrupted publication')
        result = original(conn, pool, candidates, start)
        if interruption == 'superseded':
            interrupted = True
        return result

    monkeypatch.setattr(recommendation_pool_membership, 'append', append)
    with store.recommendations.build(prepared) as build:
        if interruption == 'closing':
            with pytest.raises(WorkClosing):
                store.recommendations.stage(prepared, build)
        else:
            assert store.recommendations.stage(prepared, build, still_current=lambda: not interrupted) is False
    assert store.conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0] == publication.BATCH_ROWS
    assert store.recommendations.head('home') is None

    # A fresh build with the exact same pool content_digest succeeds immediately,
    # even before cleanup drains the abandoned incomplete build and pool.
    monkeypatch.setattr(recommendation_pool_membership, 'append', original)
    fresh = replace(prepared, external_key='fresh-replacement')
    published = publish(store, fresh)
    assert store.recommendations.head('home')['id'] == published.generation_id
    after, identities = -1, []
    while page := store.recommendations.page('home', 'all', 'wheelhouse', after=after, limit=31):
        assert len(page) <= 31
        identities.extend(row['recording_id'] for row in page)
        after = page[-1]['rank']
    assert identities == list(range(1, 303))
    # The abandoned build and its incomplete pool are immediately reclaimable with 0s wait.
    collect(store)
    assert store.conn.execute('SELECT count(*) FROM recommendation_generations').fetchone()[0] == 1
    assert store.conn.execute('SELECT count(*) FROM recommendation_pools').fetchone()[0] == 1


def test_retiring_orphan_pool_does_not_block_fresh_build_with_same_digest(recommendations):
    store = recommendations
    with store.conn:
        store.conn.executemany('INSERT INTO recordings(id,identity_key) VALUES (?,?)',
                               [(i, f'recording-{i}') for i in range(3, 103)])
    first_plan = plan(store, 'first', candidates=[pools.Candidate(i, 1 / i) for i in range(1, 103)])
    publish(store, first_plan)
    other_pool = pools.prepare('other', 'b' * 64, 'card', [pools.Candidate(1, .5)])
    publish(store, replace(first_plan, external_key='other',
                           slots=(publication.Slot('home', 'all', 'wheelhouse', other_pool),)))
    # Retire the first generation and start draining its pool (retiring=1, rows still present).
    while store.recommendations.cleanup_generations():
        pass
    retired = store.recommendations.cleanup_pools(row_limit=10)
    assert retired.rows == 10
    assert store.conn.execute(
        'SELECT retiring FROM recommendation_pools WHERE content_digest=?',
        (first_plan.slots[0].pool.content_digest,)).fetchone()[0] == 1

    # A fresh build computing that exact same content_digest succeeds without waiting for cleanup.
    fresh = replace(first_plan, external_key='fresh-during-retiring')
    published = publish(store, fresh)
    assert store.recommendations.head('home')['id'] == published.generation_id
    assert len(store.recommendations.page('home', 'all', 'wheelhouse', limit=200)) == 102
    collect(store)
    assert store.conn.execute('SELECT count(*) FROM recommendation_pools').fetchone()[0] == 1


def test_staging_rejects_wrong_scores_before_sealing_and_allows_fresh_build(recommendations):
    store = recommendations
    prepared = plan(store)
    with store.recommendations.build(prepared) as build:
        identity, sealed, count = store.recommendations.repository.begin_pool(build, prepared.slots[0].pool)
        assert not sealed and count == 2
        with store.conn:
            store.conn.execute('UPDATE recommendation_candidates SET score=.1 WHERE pool_id=? AND rank=0', (identity,))
        with pytest.raises(ValueError, match='incomplete membership'):
            store.recommendations.repository.verify_pool(identity, prepared.slots[0].pool)
    assert store.recommendations.head('home') is None
    assert not store.conn.execute('SELECT 1 FROM recommendation_surface_pools').fetchone()
    assert tuple(store.conn.execute('SELECT complete FROM recommendation_pools').fetchone()) == (0,)
    assert tuple(store.conn.execute('SELECT status FROM recommendation_generations').fetchone()) == ('building',)
    # A clean replacement build publishes immediately and cleanup removes the broken build.
    fresh = replace(prepared, external_key='repaired')
    publish(store, fresh)
    collect(store)
    assert [row['score'] for row in store.recommendations.page('home', 'all', 'wheelhouse')] == [.9, .7]


def test_changed_pool_does_not_replace_unchanged_ranking_facts(recommendations):
    store = recommendations
    first = plan(store)
    publish(store, first)
    unchanged = store.recommendations.pool('home', 'all', 'wheelhouse')['id']
    original = [tuple(row) for row in store.conn.execute('SELECT * FROM recommendation_candidates ORDER BY rank')]
    changed = pools.prepare('explore', 'b' * 64, 'card', [pools.Candidate(2, .8)])
    second = replace(first, external_key='two', input_revision=2, slots=first.slots +
                     (publication.Slot('home', 'all', 'explore', changed),))
    publish(store, second)
    collect(store)
    assert store.recommendations.pool('home', 'all', 'wheelhouse')['id'] == unchanged
    assert [tuple(row) for row in store.conn.execute('SELECT * FROM recommendation_candidates WHERE pool_id=? ORDER BY rank',
                                                   (unchanged,))] == original
    assert store.conn.execute('SELECT count(*) FROM recommendation_pools').fetchone()[0] == 2
    assert store.conn.execute('SELECT count(*) FROM recommendation_generations').fetchone()[0] == 1


def test_active_build_is_protected_from_cleanup_and_reclaimed_immediately_on_exit(recommendations):
    store = recommendations
    prepared = plan(store)
    with store.recommendations.build(prepared) as build:
        identity, sealed, _count = store.recommendations.repository.begin_pool(build, prepared.slots[0].pool)
        assert not sealed
        # Cleanup skips both the live in-process generation and its unfinished pool.
        assert not store.recommendations.retirement_pending()
        assert not store.recommendations.cleanup()
        assert store.conn.execute('SELECT status FROM recommendation_generations WHERE id=?',
                                  (build.generation_id,)).fetchone()[0] == 'building'
        assert store.conn.execute('SELECT retiring FROM recommendation_pools WHERE id=?',
                                  (identity,)).fetchone()[0] == 0
    # Once the build context exits without publishing, both are immediately reclaimable (no 60s wait).
    assert store.recommendations.retirement_pending()
    collect(store)
    assert store.conn.execute('SELECT count(*) FROM recommendation_generations').fetchone()[0] == 0
    assert store.conn.execute('SELECT count(*) FROM recommendation_pools').fetchone()[0] == 0


def test_late_snapshot_conflict_and_late_sql_failure_leave_last_good_head(recommendations):
    store = recommendations
    previous = publish(store, plan(store))
    store.settings.set_setting('schema-publication-guard', 'before')
    with store.read_snapshot() as snapshot:
        assert snapshot.store.settings.get_setting('schema-publication-guard') == 'before'
        second = plan(store, 'two')
        snapshot.release_reader()
        with store.recommendations.build(second) as build:
            store.recommendations.stage(second, build)
            store.settings.set_setting('schema-publication-guard', 'after')
            assert not snapshot.publish_ordered(
                lambda: store.recommendations.publish(second, build, 12), validate_inputs=True)
            assert store.recommendations.head('home')['id'] == previous.generation_id
            with store.conn:
                store.conn.execute("CREATE TEMP TRIGGER controlled_head_failure BEFORE UPDATE OF selected "
                                   "ON recommendation_generation_surfaces WHEN NEW.selected=1 "
                                   "BEGIN SELECT RAISE(ABORT,'controlled head failure'); END")
            with pytest.raises(sqlite3.IntegrityError, match='controlled head failure'):
                store.recommendations.publish(second, build, 12)
            assert store.recommendations.head('home')['id'] == previous.generation_id
            assert store.conn.execute('SELECT status FROM recommendation_generations WHERE id=?',
                                      (build.generation_id,)).fetchone()[0] == 'building'
            with store.conn:
                store.conn.execute('DROP TRIGGER controlled_head_failure')
            store.recommendations.publish(second, build, 12)
    assert store.recommendations.head('home')['id'] == build.generation_id


def test_changed_inputs_during_output_files_stop_staging_and_keep_last_good_head(recommendations, monkeypatch):
    store = recommendations
    previous = publish(store, plan(store))
    store.settings.set_setting('output-publication-guard', 'before')
    documents = tuple(publication.Output('home', f'part-{i}',
        outputs.encode('home', f'part-{i}', {'part': i}))
        for i in range(publication.OUTPUT_BATCH_ROWS * 2 + 2))
    prepared = replace(plan(store, 'obsolete-output-build'), outputs=documents)
    original_publish, changed = store.recommendations.files.publish_reserved, []

    def publish_file(*args, **kwargs):
        result = original_publish(*args, **kwargs)
        if not changed:
            # A real strict input changes while durable files are still private.
            # This runs outside the manifest writer transaction.
            store.settings.set_setting('output-publication-guard', 'after')
            changed.append(True)
        return result

    with store.read_snapshot() as snapshot:
        assert snapshot.store.settings.get_setting('output-publication-guard') == 'before'
        snapshot.release_reader()
        with store.recommendations.build(prepared) as build:
            with monkeypatch.context() as boundary:
                boundary.setattr(store.recommendations.files, 'publish_reserved', publish_file)
                assert store.recommendations.stage(
                    prepared, build, still_current=snapshot.is_current) is False
            assert changed == [True]
            staged = store.conn.execute(
                'SELECT chunk_key FROM recommendation_chunks WHERE generation_id=?', (build.generation_id,)).fetchall()
            assert 0 < len(staged) < len(documents), 'Obsolete work must stop before staging every output'
            assert not snapshot.publish_ordered(
                lambda: store.recommendations.publish(prepared, build, 12), validate_inputs=True)
    assert store.recommendations.head('home')['id'] == previous.generation_id
    assert store.recommendations.output('home', 'framing') == {'title': 'one'}
    assert store.recommendations.output('home', 'part-0') is None

    # A new build can still publish every output after the changed input settles.
    with store.read_snapshot() as current:
        assert current.store.settings.get_setting('output-publication-guard') == 'after'
        current.release_reader()
        renewed = replace(prepared, external_key='current-output-build')
        with store.recommendations.build(renewed) as ready:
            assert store.recommendations.stage(renewed, ready, still_current=current.is_current)
            assert current.publish_ordered(lambda: store.recommendations.publish(renewed, ready, 13))
    assert store.recommendations.head('home')['id'] == ready.generation_id
    for i in range(len(documents)):
        assert store.recommendations.output('home', f'part-{i}') == {'part': i}
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()


def test_published_rows_cannot_mutate_and_seal_requires_exact_complete_membership(recommendations):
    store = recommendations
    build = publish(store, plan(store))
    for sql in ("UPDATE recommendation_generations SET status='building'", 'UPDATE recommendation_candidates SET score=0',
                'DELETE FROM recommendation_candidates', 'UPDATE recommendation_surface_pools SET pool_id=999',
                'DELETE FROM collection_file_writes WHERE chunk_id IS NOT NULL',
                "UPDATE collection_file_writes SET owner_id=json_set(owner_id,'$[3]','different') WHERE chunk_id IS NOT NULL",
                'DELETE FROM recommendation_generations'):
        with pytest.raises(sqlite3.IntegrityError), store.conn:
            store.conn.execute(sql)
    assert store.recommendations.head('home')['id'] == build.generation_id
    with store.recommendations.build(plan(store, 'two')) as second:
        with pytest.raises(sqlite3.IntegrityError, match='incomplete'), store.conn:
            store.conn.execute("UPDATE recommendation_generations SET status='published',published_at=12 WHERE id=?",
                               (second.generation_id,))


@pytest.mark.parametrize('kind', ['offer', 'response', 'comparison', 'prepared', 'pending', 'checkpoint'])
def test_actual_generation_references_keep_history_until_their_explicit_retirement(recommendations, kind):
    store = recommendations
    first = publish(store, plan(store))
    with store.conn:
        store.conn.execute('BEGIN IMMEDIATE')
        store.recommendations.retain(kind, 'actual-evidence', first.generation_id)
    publish(store, plan(store, 'two'))
    collect(store)
    assert store.recommendations.output('home', 'framing', generation=first.generation_id) == {'title': 'one'}
    assert store.conn.execute('SELECT count(*) FROM recommendation_generations').fetchone()[0] == 2
    with store.conn:
        store.conn.execute('BEGIN IMMEDIATE')
        store.recommendations.release(kind, 'actual-evidence')
    collect(store)
    assert store.conn.execute('SELECT count(*) FROM recommendation_generations').fetchone()[0] == 1
    assert store.conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0] == 2


def test_radio_membership_and_typed_filters_have_no_global_head_cutoff(recommendations):
    store = recommendations
    with store.conn:
        store.conn.executemany('INSERT INTO recordings(id,identity_key) VALUES (?,?)',
                               [(i, f'recording-{i}') for i in range(3, 1003)])
    prepared = plan(store)
    radio = pools.prepare('style-radio', 'c' * 64, 'radio',
        [pools.Candidate(i, None, 12 if i > 950 else 40, 'rare' if i > 950 else 'common') for i in range(1, 1003)])
    publish(store, replace(prepared, slots=(publication.Slot('radio', 'style', 'membership', radio),), outputs=()))
    assert store.recommendations.pool('radio', 'style', 'membership')['eligible_count'] == 1002
    rows = store.recommendations.page('radio', 'style', 'membership', limit=17, band=12, genres=['rare'])
    assert len(rows) == 17 and rows[0]['recording_id'] == 951
    second = store.recommendations.page('radio', 'style', 'membership', after=rows[-1]['rank'], limit=17,
                                         band=12, genres=['rare'])
    assert second[0]['recording_id'] == 968
    assert set(row['recording_id'] for row in rows).isdisjoint(row['recording_id'] for row in second)


def test_missing_historical_recordings_keep_exact_raw_rank_without_inventing_an_owner(recommendations):
    store = recommendations
    prepared = plan(store, candidates=[pools.Candidate(1, .9), pools.UnresolvedCandidate('removed-old-key', .8),
                                        pools.Candidate(2, .7)])
    publish(store, prepared)
    assert store.recommendations.pool('home', 'all', 'wheelhouse')['eligible_count'] == 3
    assert [(row['key'], row['rank']) for row in store.recommendations.page('home', 'all', 'wheelhouse')] == [('one', 0), ('two', 2)]
    unknown = store.conn.execute('SELECT raw_key,rank,score,recording_id FROM recommendation_candidates '
                                 'WHERE raw_key IS NOT NULL').fetchone()
    assert tuple(unknown) == ('removed-old-key', 1, .8, None)
    assert store.conn.execute("SELECT 1 FROM recordings WHERE identity_key='removed-old-key'").fetchone() is None
    recommendation_pool_membership.verify(store.conn, store.recommendations.pool('home', 'all', 'wheelhouse')['id'], prepared.slots[0].pool)
    with pytest.raises(sqlite3.IntegrityError), store.conn:
        store.conn.execute('UPDATE recommendation_candidates SET rank=0 WHERE raw_key IS NOT NULL')


def test_pool_verification_requires_the_canonical_zero_score(recommendations):
    store = recommendations
    prepared = plan(store, candidates=[pools.Candidate(1, -0.0)])
    publish(store, prepared)
    identity = store.recommendations.pool('home', 'all', 'wheelhouse')['id']
    pool = prepared.slots[0].pool
    recommendation_pool_membership.verify(store.conn, identity, pool)
    changed = replace(pool, candidates=(pools.Candidate(1, -0.0),))
    with pytest.raises(ValueError, match='incomplete membership'):
        recommendation_pool_membership.verify(store.conn, identity, changed)


def test_prepared_context_can_retain_recommendations_without_group_roots(recommendations):
    store = recommendations
    publish(store, plan(store))
    generation = store.recommendations.head('home')['id']
    store.group_evidence.replace_prepared('album_prepared', {'context': {'recommendation_generations': [generation]}}, 10)
    identity = 'proposal:album_prepared:context'
    assert recommendation_custody.retainers(store.conn, 'prepared', identity) == [generation]
    assert not store.conn.execute(
        "SELECT 1 FROM settings WHERE key GLOB 'musical_group_evidence:*'"
    ).fetchone()


def test_output_files_survive_old_reader_and_expire_after_release(recommendations):
    store = recommendations
    first = publish(store, plan(store))
    old_filename = store.conn.execute('SELECT filename FROM recommendation_chunks WHERE generation_id=?',
                                      (first.generation_id,)).fetchone()[0]
    with store.read_snapshot() as snapshot:
        reader = snapshot.store
        assert reader.recommendations.output('home', 'framing') == {'title': 'one'}
        publish(store, plan(store, 'two'))
        collect(store)
        assert outputs.collect_orphans(store.conn) == 0
        assert reader.recommendations.output('home', 'framing', generation=first.generation_id) == {'title': 'one'}
    assert outputs.collect_orphans(store.conn) == 0
    expire_file(old_filename)
    assert outputs.collect_orphans(store.conn) == 1
    assert store.recommendations.output('home', 'framing') == {'title': 'two'}
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize('candidate', [pools.Candidate(True), pools.Candidate(1, float('nan')),
    pools.Candidate(1, float('inf')), pools.Candidate(1, 1, True, 'genre'), pools.Candidate(1, 1, 51, 'genre')])
def test_invalid_candidate_rejected_before_any_database_write(candidate):
    with pytest.raises(ValueError):
        pools.prepare('pool', 'a' * 64, 'radio', [candidate])
