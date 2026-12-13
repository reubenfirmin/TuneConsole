"""Discovery cleanup fences typed rankings without holding long reader locks.

Published ranks and explanations are immutable. Serving joins current membership,
so deletion hides expired discoveries on every surface without rewriting rankings.
The retained legacy codec is checked separately, without reviving its old writer.
"""
from contextlib import contextmanager
from copy import deepcopy
import logging
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from yt_playlist.core import fao
from yt_playlist.core.activity import Activity, WorkBudgetExceeded
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.repos import discovery_provenance
from tests.prepared_fixture_support import prepared_template
from tests.recommendation_support import publish_bundles
from tests.store_fixture_support import (
    bounded_consumer_schema, native_sql_calls, reuse_reporting_reader,
    use_native_sql_calls, without_query_timing)

DAY = 86400


@pytest.fixture(autouse=True)
def query_diagnostics(native_sql_calls, without_query_timing):
    """Keep actual SQL/snapshot concurrency without slow-query reporting."""


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema((('house', 'House'),)) as schema:
        yield schema


@pytest.fixture(scope='module')
def population_template(_pristine_current_schema):
    def build(store):
        # Input construction precedes the actual cleanup race. Keep every SQL
        # subject, pool and file while supplying its lower diagnostic transport.
        with pytest.MonkeyPatch.context() as patch:
            use_native_sql_calls(patch)
            return populate(store)

    with prepared_template(_pristine_current_schema, build) as template:
        yield template


@pytest.fixture
def database(tmp_path, population_template, monkeypatch):
    # Every consumer owns private SQL/files; the unchanged admitted publication
    # is built once, without first cloning an empty Store for each consumer.
    with population_template.open(tmp_path / 'library.db') as store:
        store.conn.execute('PRAGMA wal_autocheckpoint=0')
        store._fixture_cleanup_population = population_template.result
        # Serving inventories use a separate real reader. Cleanup's captured
        # snapshots keep their own connections, revisions and admission fences.
        with reuse_reporting_reader(store, monkeypatch):
            yield store


def populate(store, count=4):
    population = getattr(store, '_fixture_cleanup_population', None)
    if population is not None:
        assert len(population[1]['all']['fresh']) == count
        return deepcopy(population)
    key = 'gone'
    items = [{'key': key if n == 0 else f'keep-{n}', 'title': f'Track {n}',
              'artist': 'Artist',
              'reason': 'album context and independent listening evidence ' * 10} for n in range(count)]
    # Cleanup consumes existing SQL subjects; artist-credit inference and
    # ingestion observers belong to their own tests. Import the required native
    # identities/memberships in batches before starting the cleanup race.
    owned = items[1:] + [{'key': 'owned', 'title': 'Owned', 'artist': 'Other artist'},
                         {'key': 'new-cache', 'title': 'New cache', 'artist': 'Other artist'}]
    first_id = store.conn.execute('SELECT COALESCE(MAX(id),0)+1 FROM recordings').fetchone()[0]
    subjects = [(rid, item) for rid, item in enumerate([items[0], *owned], first_id)]
    def video(item):
        return 'gone-video' if item['key'] == key else 'video-' + item['key']

    with atomic_write(store):
        store.conn.executemany('INSERT INTO recordings(id,identity_key,title,artist) VALUES (?,?,?,?)',
            [(rid, item['key'], item['title'], item['artist']) for rid, item in subjects])
        store.conn.executemany('INSERT INTO track_sources(id,recording_id,video_id,title,artist,orig_title,orig_artist,source_type) '
            "VALUES (?,?,?,?,?,?,?,'youtube')", [(rid, rid, video(item), item['title'], item['artist'],
                                      item['title'], item['artist']) for rid, item in subjects])
        store.conn.executemany("UPDATE track_sources SET library_origin='fixture',library_added_at=NULL WHERE id=? AND library_origin IS NULL",
                               [(rid,) for rid, item in subjects if item['key'] != key])
        store.conn.executemany("INSERT INTO recording_aliases VALUES (?,?,'fixture')",
                               [(item['key'], rid) for rid, item in subjects])
        store.conn.execute('UPDATE recordings SET discovery_entry_id=?,discovery_found_at=0 WHERE id=?',
                           (first_id, first_id))
        origin = discovery_provenance.origin(store.conn, 'old-album')
        discovery_provenance.retain(store.conn, first_id, origin, 'gone-video', 0)
        discovery_provenance.impression(store.conn, 'track', first_id, 'initial-presentation', 0)
    bundles = {'all': {'fresh': items, 'wheelhouse': [{'key': 'owned', 'title': 'Owned', 'artist': 'Other artist'}]},
               '1': {'fresh': items}, '_meta': {'full_pools': True, 'comfort_pool': 12},
               '_radio': {'members': {'1': [key, 'keep-1']}}}
    publish_bundles(store, bundles, 1, fresh=items)
    return key, bundles


def cleanup(store):
    return store.discovery.gc_discovery_pool(100 * DAY, 30, set())


def published_state(store):
    with store.read_view() as reader:
        return _published_state(reader)


def _published_state(store):
    return [tuple(row) for row in store.conn.execute("""
        SELECT p.*,c.* FROM recommendation_pools p
        LEFT JOIN recommendation_candidates c ON c.pool_id=p.id
        ORDER BY p.id,c.recording_id""")]


def served(store, surface, mode, lane):
    tracks, after = [], -1
    while True:
        page = store.recommendations.candidate_page(surface, mode, lane, after=after, limit=2)
        tracks.extend(page['tracks'])
        if page['exhausted']:
            return tracks
        assert page['after'] > after
        after = page['after']


SLOTS = (('home', 'all', 'fresh'), ('home', '1', 'fresh'),
         ('home', 'all', 'wheelhouse'), ('fresh', 'all', 'fresh'), ('radio', '1', 'membership'))


def visible(store):
    # All pages share one pinned SQL/file view. Opening a fresh reader for each
    # 512-row page repeats owner construction and permits inconsistent pages.
    with store.read_view() as reader:
        return {slot: served(reader, *slot) for slot in SLOTS}


def observed_state(store):
    """Capture committed files, ranks and served pages from one pinned view."""
    with store.read_view() as reader:
        return _published_state(reader), {slot: served(reader, *slot) for slot in SLOTS}


def test_cleanup_does_not_read_or_rewrite_published_ranks_or_files(database, monkeypatch):
    """Cleanup must leave immutable ranks and explanation files untouched."""
    key, _bundles = populate(database)
    before, before_visible = observed_state(database)
    statements = []
    original_snapshot = database.read_snapshot

    @contextmanager
    def traced_snapshot(**kwargs):
        with original_snapshot(**kwargs) as snapshot:
            snapshot.store.conn.set_trace_callback(statements.append)
            yield snapshot

    with monkeypatch.context() as patch:
        patch.setattr(database, 'read_snapshot', traced_snapshot)
        database.conn.set_trace_callback(statements.append)
        try:
            assert cleanup(database) == {'albums': 0, 'artists': 0, 'tracks': 1}
        finally:
            database.conn.set_trace_callback(None)

    immutable = r'recommendation_candidates\b'
    assert not [sql for sql in statements if re.search(
        r'\b(?:FROM|JOIN|UPDATE|INTO)\s+(?:main\.)?"?' + immutable, sql, re.IGNORECASE)]
    after, after_visible = observed_state(database)
    assert after == before
    assert after_visible == {slot: [row for row in rows if row['key'] != key]
                             for slot, rows in before_visible.items()}
    assert database.discovery.discovered_tracks_by_keys([key]) == {}


@pytest.mark.parametrize('change', ['library', 'rediscovered'])
def test_stale_snapshot_cannot_delete_membership(
        database, monkeypatch, change):
    key, _bundles = populate(database)
    before = published_state(database)
    original_snapshot = database.read_snapshot
    mutations = []

    @contextmanager
    def competing_snapshot(**kwargs):
        with original_snapshot(**kwargs) as snapshot:
            if not mutations:
                release = snapshot.release_reader

                def release_and_change():
                    release()
                    if mutations:
                        return
                    mutations.append(change)
                    if change == 'library':
                        database.tracks.upsert_track('owned-video', 'Owned', 'Other artist', None, 200)
                    else:
                        database.discovery.upsert_discovered_track(
                            key, 'gone-video', 'Gone', 'Artist', None, None, 'House', '2000',
                            'radio:new-source', 99 * DAY)

                snapshot.release_reader = release_and_change
            yield snapshot

    monkeypatch.setattr(database, 'read_snapshot', competing_snapshot)
    with pytest.raises(WorkBudgetExceeded, match='inputs changed'):
        cleanup(database)
    assert mutations == [change]
    assert set(database.discovery.discovered_tracks_by_keys([key])) == {key}
    assert 'old-album' in {row['source_token'] for row in database.discovery.discovery_sources_for_track(key)}
    assert published_state(database) == before
    assert not database.conn.in_transaction

    monkeypatch.setattr(database, 'read_snapshot', original_snapshot)
    result = cleanup(database)
    # Rediscovery changes the snapshot, but not the initial-presentation deadline.
    assert result == {'albums': 0, 'artists': 0, 'tracks': 1}
    assert database.discovery.get_discovered_tracks() == []



@pytest.mark.parametrize('failure', ['remember', 'delete'])
def test_cleanup_failure_preserves_sources_membership_and_rankings(database, monkeypatch, failure):
    key, _bundles = populate(database)
    before = published_state(database)
    sources = database.discovery.discovery_sources_for_track(key)
    target = ('remember_source_tokens' if failure == 'remember' else 'delete_pool_entries')
    original = getattr(database.discovery.repository, target)

    def fail_after_write(*args):
        if failure == 'delete':
            raise ValueError('injected failure before delete')
        original(*args)
        raise ValueError('injected failure after ' + failure)

    monkeypatch.setattr(database.discovery.repository, target, fail_after_write)
    with pytest.raises(ValueError, match='injected'):
        cleanup(database)
    assert published_state(database) == before
    assert database.discovery.discovery_sources_for_track(key) == sources
    assert set(database.discovery.discovered_tracks_by_keys([key])) == {key}
    assert not database.conn.in_transaction


def test_cleanup_retry_finishes_after_earlier_repository_commits(database, monkeypatch):
    key, _bundles = populate(database)

    def fail(*args):
        assert not database.conn.in_transaction
        raise ValueError('injected membership deletion failure')

    with monkeypatch.context() as changes:
        changes.setattr(database.discovery.repository, 'delete_pool_entries', fail)
        with pytest.raises(ValueError, match='membership deletion failure'):
            cleanup(database)
    assert set(database.discovery.discovered_tracks_by_keys([key])) == {key}
    assert not database.conn.in_transaction
    assert cleanup(database) == {'albums': 0, 'artists': 0, 'tracks': 1}
    assert database.discovery.discovered_tracks_by_keys([key]) == {}


@pytest.mark.parametrize('playlist_retry', [False, True])
def test_stale_discovery_retry_does_not_repeat_the_daily_generated_playlist_sweep(
        database, monkeypatch, caplog, playlist_retry):
    import threading
    from yt_playlist.core.worker_coordinator import Again
    from yt_playlist.library import playlist_gc_retry
    from yt_playlist.library import generated_acquisition as playlist_generated
    from yt_playlist.rec import discover, rec_worker

    clock, collections, discoveries, client_discoveries = [0], [], [], []
    account = database.accounts.upsert_account('cleanup', None, True)
    if playlist_retry:
        database.playlists.set_cleanup_attempt(account, 'DUE', {
            'identity': account, 'ytm': 'DUE', 'attempts': 1,
            'last_attempt_at': 0, 'next_retry_at': 60})
        assert playlist_gc_retry.next_retry_at(database) == 60

    def collect(store, clients, now, *, retry_only=False, now_fn=None, protected_playlists=()):
        assert clients.keys() == {account}
        collections.append((now, retry_only))
        if retry_only:
            assert playlist_gc_retry.next_retry_at(store) <= now
            playlist_gc_retry.clear(store, account, 'DUE')
        return []

    def clients():
        client_discoveries.append(clock[0])
        return {account: object()}

    def sweep(ctx, now):
        discoveries.append(now)
        if len(discoveries) == 1:
            raise WorkBudgetExceeded('Discovery pool cleanup inputs changed; retry cleanup')
        return {'tracks': 0}

    caplog.set_level(logging.INFO)
    monkeypatch.setattr(playlist_generated, 'gc_generated_playlists', collect)
    monkeypatch.setattr(discover, 'gc_discovery', sweep)
    worker = rec_worker.RecWorker.__new__(rec_worker.RecWorker)
    worker.ctx = SimpleNamespace(store=database, client_provider=clients,
                                 now_fn=lambda: clock[0], logger=logging.getLogger(__name__))
    worker.work, worker._stop = Activity(), threading.Event()
    worker._lock, worker._ticker_started, worker.enabled, worker._scheduled = threading.Lock(), False, True, set()
    worker.discovery_tick_s, worker.groom_interval_s = 1800, 60
    worker.gc_initial_s, worker.gc_tick_s = 0, DAY
    worker.projections = SimpleNamespace(poll=lambda: None)
    turns = {}
    monkeypatch.setattr(worker.work, 'schedule', lambda name, target, **kw: turns.setdefault(name, target))
    worker.start_ticker()

    # Initial tick at t=0: generated sweep runs; discovery defers with Again(60).
    turns['rec: generated collection']()
    retry = turns['rec: discovery collection']()
    assert isinstance(retry, Again) and retry.after == 60

    # At t=60: retry turns run independently without repeating the daily generated sweep.
    clock[0] = 60
    assert turns['rec: discovery collection']() is None
    turns['rec: generated retries']()

    # Next daily tick at t=DAY: daily sweeps run again; retries stay quiet when nothing is due.
    clock[0] = DAY
    turns['rec: generated collection']()
    turns['rec: generated retries']()
    clock[0] = DAY + 60
    assert turns['rec: discovery collection']() is None

    assert discoveries == [0, 60, DAY + 60]
    expected = [(0, False), (60, True), (DAY, False)] if playlist_retry else [(0, False), (DAY, False)]
    assert collections == expected
    assert client_discoveries == [now for now, _retry_only in expected]
    assert playlist_gc_retry.next_retry_at(database) is None
    deferred = [record for record in caplog.records if 'discovery pool deferred' in record.message]
    assert len(deferred) == 1 and deferred[0].exc_info is None


def test_cleanup_snapshot_runs_under_active_request_read_on_worker_coordinator(database):
    from yt_playlist.core.db_context import RequestRead

    populate(database)
    work = Activity()
    work.coordinator.writer = database
    work.coordinator.start()
    try:
        def run():
            with RequestRead(database).entered():
                # Touch the pooled reader before cleanup_snapshot() so release_request_read()
                # has an active pooled reader to release during finalize(admit).
                database.conn.execute('SELECT 1').fetchone()
                return cleanup(database)

        result = work.start_worker(run, name='discovery_cleanup').result(timeout=10)
    finally:
        work.close_admission()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)
    assert result['tracks'] == 1
