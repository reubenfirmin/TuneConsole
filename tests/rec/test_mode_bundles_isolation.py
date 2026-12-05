"""Home preparation finishes its captured inputs without holding UI locks."""
import asyncio
from copy import copy
from tests.derived_rating_support import seed_dislike
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
import logging
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from yt_playlist.core.activity import Activity
from yt_playlist.core import schema_inspection
from yt_playlist.core.store import Store
from yt_playlist.rec import candidate_refresh, embedding_vectors as embed, mode_inputs, mode_surfaces, surfaces, vibe_pools
from tests import model_support
from tests.group_support import publish_keyed
from tests.recommendation_support import publish_bundles, seed_publication_subjects
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, initialize_consumer,
    mock_snapshot_coordinator, native_sql_calls, reuse_reporting_reader, without_query_timing,
)
from yt_playlist.rec.rec_worker import RecWorker

pytestmark = pytest.mark.usefixtures('without_query_timing')


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """These worker and publication checks construct no HTTP application."""


@pytest.fixture(scope="module")
def isolation_schema():
    with bounded_consumer_schema((('house', 'House'),)) as schema:
        yield schema


@pytest.fixture
def isolation_model_input(tmp_path, isolation_schema):
    # The independent comparison needs a model and modes, not a second saved
    # publication, exported files or a restored template.
    directory = tmp_path / 'model-input'
    directory.mkdir()
    with _file_consumer_store(directory, isolation_schema, snapshot_guards=False) as store:
        with pytest.MonkeyPatch.context() as patch, mock_snapshot_coordinator(store, patch):
            _seed_model(store)
        yield store


@pytest.fixture(params=["memory", "file"])
def database(request, tmp_path, isolation_schema, ranking_inputs, monkeypatch, native_sql_calls):
    path = ":memory:" if request.param == "memory" else tmp_path / "state.db"
    store = Store(path)
    with closing(store.conn), schema_inspection.reuse_tables(store.conn):
        # Retain transactions, snapshots and files in this disposable input.
        store.conn.execute('PRAGMA synchronous=OFF')
        initialize_consumer(store, isolation_schema)
        if request.param == 'file':
            # Preserve actual WAL commits/readers without a passive checkpoint
            # after every pool row. Checkpoint policy has independent owners.
            store.conn.execute('PRAGMA wal_autocheckpoint=0')
        else:
            # Reporting reads consume current rows; their reader admission is
            # below these tests. Keep preparation's separate, real read_snapshot.
            reader = copy(store)
            reader._read_only = True
            reader._bind_repositories()
            monkeypatch.setattr(store, 'read_view', lambda **kwargs: nullcontext(reader))
        reporting = reuse_reporting_reader(store, monkeypatch) if request.param == 'file' else nullcontext()
        with reporting:
            # Seed this private input directly. Capturing a template, exporting
            # its files and restoring it repeated setup below the publication
            # and concurrent-write behavior these cases exercise.
            _seed(store)
            _saved(store)
            yield store


@pytest.fixture
def ranking_inputs(monkeypatch):
    """Supply ranker output below real snapshot calculation and publication.

    Scoring, vibe generation and PPR have independent owners. These cases keep
    actual model vectors, bucketing, temporal membership, typed
    file staging and SQL heads while racing the captured work with UI writes.
    """
    from yt_playlist import rec

    def pools(reader, now, limit, *, listening):
        library = surfaces.ForYouItem('Song', 'Artist', None, 'video', None, 0,
            'Captured ranking', key='song|artist', genre='House')
        fresh = surfaces.ForYouItem('Fresh', 'New artist', None, 'fresh', None, 0,
            'Captured discovery', key='fresh|new artist', genre='House')
        return {lane: [fresh if lane == 'fresh' else library]
                for lane in ('wheelhouse', 'explore', 'comfort', 'fresh')}

    monkeypatch.setattr(mode_inputs, '_rank_pools', pools)
    monkeypatch.setattr(vibe_pools, 'prepare', lambda *args, **kwargs: None)
    monkeypatch.setattr(rec, 'ppr', SimpleNamespace(
        mode_rankings=lambda *args, **kwargs: {1: ['song|artist']}), raising=False)


@pytest.fixture
def _worker_store(tmp_path, isolation_schema, monkeypatch):
    # Startup is below this worker/UI race. Keep real SQL diagnostics, revision
    # guards, WAL snapshots and cancellation throughout the actual interaction.
    with _file_consumer_store(tmp_path, isolation_schema) as store:
        with reuse_reporting_reader(store, monkeypatch):
            yield store


def _seed_model(store):
    seed_publication_subjects(store, [{'key': 'song|artist', 'video_id': 'video',
        'title': 'Song', 'artist': 'Artist', 'genre': 'House'}])
    model_support.build_content_model(store)
    keys, vectors, _ = embed.load_content_vectors(store)
    store.modes.replace_modes([{"mode_id": 1, "label": "House", "families": [["house", 1]],
        "centroid": vectors[0], "size": 1, "rep_keys": keys,
        "space": embed.content_space_id(store)}], retired_ids=[], now=1)
    store._isolation_group, = set(publish_keyed(store, [('House', keys, .8)]).values())
    return keys


def _seed(store):
    keys = _seed_model(store)
    fresh = {'key': 'fresh|new artist', 'video_id': 'fresh', 'title': 'Fresh',
             'artist': 'New artist', 'genre': 'House'}
    seed_publication_subjects(store, [fresh], discoveries=[fresh['key']])
    # The initial saved publication is a lower input to these replacement and
    # rollback tests. The live calculation under test runs after this fixture.
    with schema_inspection.reuse_tables(store.conn):
        publish_bundles(store, {'all': {'wheelhouse': [{'key': keys[0], 'video_id': 'video',
            'title': 'Song', 'artist': 'Artist', 'genre': 'House'}]}}, 1, fresh=[fresh])
    store._isolation_saved_heads = store.recommendations.heads()
    return store._isolation_saved_heads


def _assert_content_inputs(store, original):
    assert embed.content_space_id(store) == embed.content_space_id(original)
    assert store.rec_model.get_rec_content_vectors() == original.rec_model.get_rec_content_vectors()
    assert list(map(tuple, store.conn.execute("SELECT * FROM legacy_mode_payloads ORDER BY mode_id"))) == list(
        map(tuple, original.conn.execute("SELECT * FROM legacy_mode_payloads ORDER BY mode_id")))


def _saved(store):
    # One actual captured view owns this complete consistency assertion.
    with store.read_view() as reader:
        assert reader.recommendations.heads() == store._isolation_saved_heads
        assert [row['video_id'] for row in reader.recommendations.candidate_page(
            'home', 'all', 'wheelhouse', limit=4)['tracks']] == ['video']
        assert [row['video_id'] for row in reader.recommendations.candidate_page(
            'fresh', 'all', 'fresh', limit=4)['tracks']] == ['fresh']


def test_ui_read_completes_while_bundle_scorer_is_still_running(
        _worker_store, isolation_model_input, monkeypatch):
    store = _worker_store
    with monkeypatch.context() as patch, mock_snapshot_coordinator(store, patch):
        _seed(store)
    _assert_content_inputs(store, isolation_model_input)
    started = threading.Event()
    work = Activity()
    worker = RecWorker(SimpleNamespace(store=store, work=work,
        logger=logging.getLogger(__name__), now_fn=lambda: 86400))

    def slow_scorer(reader, *_args, **_kwargs):
        assert reader.conn is not store.conn
        reader.conn.create_function("query_started", 0, lambda: (started.set(), 0)[1])
        reader.conn.execute("WITH RECURSIVE slow(n) AS (VALUES(query_started()) UNION ALL "
            "SELECT n+1 FROM slow WHERE n<1000000000) SELECT sum(n) FROM slow").fetchone()

    monkeypatch.setattr(surfaces, "for_you", slow_scorer)
    monkeypatch.setattr(worker, "_rebuild", worker._refresh_bundles)

    async def interact():
        _saved(store)
        with store.read_view() as reader:
            await asyncio.sleep(0)
            return reader.settings.get_setting('ui-write')

    with ThreadPoolExecutor(1) as ui:
        try:
            worker._schedule(full=True)
            assert started.wait(5)
            assert ui.submit(asyncio.run, interact()).result(2) is None
            assert worker.busy
            work.close_admission()
            worker.shutdown()
            worker.join(3)
            assert work.wait(0)
            _saved(store)
            assert not store.conn.in_transaction
        finally:
            work.close_admission()
            worker.shutdown()
            worker.join(5)
            store.conn.close()


def test_mutation_during_calculation_finishes_and_serving_applies_current_exclusions(database, monkeypatch):
    from yt_playlist.rec.eligibility import home_exclusions
    store = database
    calculate = mode_inputs._calculate_bundles

    def mutate(reader, now):
        result = calculate(reader, now)
        seed_dislike(store, "song|artist", until=None, now=now)
        return result

    monkeypatch.setattr(mode_inputs, "_calculate_bundles", mutate)
    result = mode_surfaces.prepare_bundles(store, 100)
    assert result is not None and result['all']['explore']
    assert store.recommendations.heads() != store._isolation_saved_heads
    assert 'song|artist' in home_exclusions(store, {'song|artist'}, 100)
    monkeypatch.setattr(mode_inputs, "_calculate_bundles", calculate)
    assert mode_surfaces.prepare_bundles(store, 100) is not None
    # The ranked pool can retain a disliked recording; current serving filters
    # still reject it, as the current group Home path tests independently.
    assert any(row['key'] == 'song|artist' for row in store.recommendations.page('home', 'all', 'explore'))
    assert 'song|artist' in home_exclusions(store, {'song|artist'}, 100)


def test_bundle_failure_rolls_back_both_surfaces(database):
    store = database
    heads = [tuple(row) for row in store.conn.execute(
        'SELECT surface,generation_id FROM recommendation_generation_surfaces '
        'WHERE selected=1 ORDER BY surface')]
    assert [surface for surface, _ in heads] == ['fresh', 'home']
    with store.conn:
        # Inject the failure on the writer without invalidating its main schema admission.
        store.conn.execute("CREATE TEMP TRIGGER reject_fresh BEFORE UPDATE OF selected ON main.recommendation_generation_surfaces "
            "WHEN NEW.selected=1 AND NEW.surface='fresh' BEGIN SELECT RAISE(ABORT,'rejected bundles'); END")
    with pytest.raises(sqlite3.IntegrityError, match="rejected bundles"):
        mode_surfaces.prepare_bundles(store, 100)
    _saved(store)
    # Neither surface may expose the failed build until publication commits.
    assert [tuple(row) for row in store.conn.execute(
        'SELECT surface,generation_id FROM recommendation_generation_surfaces '
        'WHERE selected=1 ORDER BY surface')] == heads
    assert not store.conn.in_transaction


def test_build_publishes_ranked_pools_without_policy_identity(database):
    payload = mode_surfaces.prepare_bundles(database, 100)
    assert payload['all']['explore']
    assert all('pool_policy' not in track for track in payload['all']['explore'])
    columns = {row['name'] for row in database.conn.execute('PRAGMA table_info(recommendation_generations)')}
    assert 'policy_version' not in columns


def test_bundle_publication_finishes_despite_home_views_during_calculation_and_staging(database, monkeypatch):
    calculate = mode_inputs._calculate_bundles

    def write_unrelated(reader, now):
        result = calculate(reader, now)
        database.settings.set_setting("last-library-sync", str(now))
        database.rec_ledger.bump_card_view('cards', now)
        database.modes.log_impressions(1, [('wheelhouse', 1)], now)
        return result

    stage = database.recommendations.stage
    def view_while_staging(*args, **kwargs):
        database.rec_ledger.bump_card_view('cards', 101)
        database.modes.log_impressions(2, [('explore', 1)], 101)
        return stage(*args, **kwargs)

    monkeypatch.setattr(database.recommendations, 'stage', view_while_staging)
    monkeypatch.setattr(mode_inputs, "_calculate_bundles", write_unrelated)
    assert mode_surfaces.prepare_bundles(database, 100) is not None
    assert database.recommendations.heads() != database._isolation_saved_heads
    assert database.recommendations.head('home')['id']
    assert database.modes.impression_counts() == {1: 2}
    assert candidate_refresh.due(database, 101)


def test_radio_and_trend_updates_do_not_discard_ranked_pools(database, monkeypatch):
    account = database.accounts.upsert_account('Radio', None, True)
    calculate = mode_inputs._calculate_bundles

    def update_playback(reader, now):
        result = calculate(reader, now)
        from yt_playlist.repos import radio_storage
        with database.conn:
            radio_storage.save(database.conn, {'version': 2, 'episode_id': 'unrelated-radio',
                'identity': account, 'phase': 'playing', 'position': 2, 'tracks': []},
                expected=None, now=now)
        database.rec_proposals.put_proposals("trend_rollups", {"updated": now}, now)
        return result

    monkeypatch.setattr(mode_inputs, "_calculate_bundles", update_playback)
    assert mode_surfaces.prepare_bundles(database, 100) is not None
    assert database.recommendations.pool('home', 'all', 'explore') is not None
    assert database.rec_proposals.get_proposals("trend_rollups") == {"updated": 100}


def test_changed_home_genres_leave_captured_pools_intact_and_next_round_due(database, monkeypatch):
    calculate = mode_inputs._calculate_bundles

    def change_preferences(reader, now):
        result = calculate(reader, now)
        database.rec_proposals.put_proposals('home_genre_request',
            {'epoch': 1, 'include_genres': ['jazz']}, now)
        return result

    monkeypatch.setattr(mode_inputs, "_calculate_bundles", change_preferences)
    assert mode_surfaces.prepare_bundles(database, 100) is not None
    assert database.recommendations.heads() != database._isolation_saved_heads
    assert candidate_refresh.due(database, 101)


def test_missing_pools_publish_during_reenrichment_and_import(database, monkeypatch):
    with database.conn:
        database.conn.execute("UPDATE recommendation_generation_surfaces SET selected=0 WHERE surface IN ('home','fresh')")
    entry_id = database.conn.execute(
        "SELECT id FROM track_sources WHERE video_id='video'").fetchone()[0]
    calculate = mode_inputs._calculate_bundles

    def enrich_and_import(reader, now):
        result = calculate(reader, now)
        database.enrichment.apply_provider_fields(entry_id, 'musicbrainz',
            {'genre': 'Techno', 'year': '2009'}, providers=['musicbrainz'])
        database.tracks.upsert_track('imported', 'Imported song', 'Another artist', None, None)
        return result

    monkeypatch.setattr(mode_inputs, '_calculate_bundles', enrich_and_import)
    result = mode_surfaces.prepare_bundles(database, 100)
    assert result is not None
    assert result['all']['explore']
    assert [row['key'] for row in database.recommendations.candidate_page(
        'home', 'all', 'explore', limit=4)['tracks']] == [row['key'] for row in result['all']['explore']]
    assert all('pool_policy' not in row for row in result['all']['explore'])


def test_replacing_model_during_ranking_keeps_the_captured_publication(database, monkeypatch):
    calculate = mode_inputs._calculate_bundles

    def replace_model(reader, now):
        result = calculate(reader, now)
        with database.conn:
            database.conn.execute("DELETE FROM recording_embedding_files WHERE space='content_library'")
        return result

    monkeypatch.setattr(mode_inputs, '_calculate_bundles', replace_model)
    assert mode_surfaces.prepare_bundles(database, 100) is not None
    assert database.recommendations.heads() != database._isolation_saved_heads
    assert database.recommendations.pool('home', 'all', 'explore')
