from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.web.app import create_app
from yt_playlist.web.context import Ctx
from tests.conftest import FakeClient
from tests.home_fixture_support import home_routes_only, without_metadata_providers
from tests.recommendation_support import seed_publication_subjects
from tests.store_fixture_support import bounded_consumer_schema
from tests.store_fixture_support import file_consumer_store as store
from yt_playlist.repos import discovery_sources
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.rec import home_prepared
from yt_playlist.rec.worker_queue import Job


pytestmark = pytest.mark.usefixtures('home_routes_only', 'without_metadata_providers')


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema((('jazz', 'Jazz'),)) as schema:
        yield schema


def test_discovery_input_keeps_empty_catalog_and_real_guards(_pristine_current_schema):
    assert _pristine_current_schema.execute('PRAGMA query_only').fetchone()[0] == 1
    assert _pristine_current_schema._revision_script
    assert not _pristine_current_schema.execute('SELECT 1 FROM discovered_albums').fetchone()
    assert not _pristine_current_schema.execute('PRAGMA foreign_key_check').fetchone()


class _ArtistClient(FakeClient):
    """A client that answers the outward-discovery fetch with one new + one owned album."""
    def search(self, query, filter="songs"):
        assert filter != 'artists', 'Discovery must use the stored artist identity'
        return []

    def get_artist(self, browse_id):
        return {"name": "Fav", "description": None, "thumbnails": None, "subscribers": None,
                "albums": {"results": [
                    {"title": "Brand New LP", "year": "2024", "browseId": "ALB_NEW", "thumbnails": None},
                    {"title": "Owned Record", "year": "2010", "browseId": "ALB_OLD", "thumbnails": None},
                ]}}


def _ctx(store, client):
    iid = store.accounts.upsert_account("main", None, True)
    return iid, Ctx(store=store, client_provider=lambda: {iid: client}, now_fn=lambda: 1.0,
                    templates=None, jobs=None)


def test_discovery_waits_for_explicit_activity_pause(store, monkeypatch):
    from yt_playlist.rec import discover
    _, ctx = _ctx(store, FakeClient())
    worker = RecWorker(ctx)
    calls = []
    monkeypatch.setattr(discover, 'run_discovery', lambda *args: calls.append('discovery') or {})
    monkeypatch.setattr(worker, '_start_loop', lambda: None)
    store.activity_paused = True
    assert worker._discover(10) is None
    assert not calls and not worker.jobs
    store.activity_paused = False
    worker._discover(11)
    assert calls == ['discovery']
    worker.shutdown()


def test_worker_materializes_proposals(store, monkeypatch):
    iid, ctx = _ctx(store, _ArtistClient())
    t = store.tracks.upsert_track("v1", "Song", "Fav", None, None, artist_browse_id='ART1')
    store.playlists.set_playlist_tracks(store.playlists.upsert_playlist(iid, "P", "P", 1, "h", 0.0), [t])
    store.history.record_history_plays(iid, 1.0, ["song|fav"], source_timezone="UTC")

    worker = RecWorker(ctx)
    monkeypatch.setattr(worker, '_start_loop', lambda: None)
    worker._discover(1.0)
    worker.shutdown()
    # discovery now accumulates into the pool (scan-ledger backed), not the overwrite proposals
    titles = {a["title"] for a in store.discovery.get_discovered_albums()}
    assert "Brand New LP" in titles        # the new album was scanned into the pool


@pytest.mark.parametrize('predecessors', [False, True])
def test_home_discover_serves_cached(store, monkeypatch, predecessors):
    from tests.test_growth_journey import early_journey

    iid = store.accounts.upsert_account("main", None, True)
    if predecessors:
        early_journey(store)
    store.discovery.upsert_discovered_album("B", "X", "Cached LP", "2024", None, now=1.0)
    prepared = home_prepared.prepare_discovery(store, 1000.0)
    assert any(album['title'] == 'Cached LP' for album in prepared['discovery_albums'])

    def unexpected_fetch(*args, **kwargs):
        pytest.fail('A cached discovery request must not fetch or prepare its content')

    fake = FakeClient()
    monkeypatch.setattr(fake, 'search', unexpected_fetch)
    monkeypatch.setattr(fake, 'get_artist', unexpected_fetch)
    monkeypatch.setattr(home_prepared, 'prepare_discovery', unexpected_fetch)
    with TestClient(create_app(store, lambda: {iid: fake}, now_fn=lambda: 1000.0,
                               background_work=False), base_url="http://127.0.0.1") as client:
        response = client.get('/home/discover')
        if predecessors:
            assert response.status_code == 200 and 'Cached LP' in response.text
        else:
            assert response.status_code == 409
            assert 'This stop is still ahead on your journey' in response.text


def test_discovery_pass_publishes_new_songs_before_the_next_rebuild(store, monkeypatch):
    from yt_playlist.composition import discovery_composition
    from yt_playlist.rec import fresh_pool

    _, ctx = _ctx(store, FakeClient())
    artist_query = Mock(return_value=[])
    monkeypatch.setattr(discovery_composition, 'artists', lambda _: SimpleNamespace(query=artist_query))

    def populate(now, limit):
        # Discovery's completed output is below the worker admission boundary.
        # Keep all twelve real discoveries and their source; metadata capture
        # and provider ingestion are independent of publishing the next pool.
        tracks = [dict(key=f'new {i}|artist {i}', video_id=f'v{i}', title=f'New {i}',
                       artist=f'Artist {i}', genre='Jazz', year='2020') for i in range(12)]
        keys = [track['key'] for track in tracks]
        with atomic_write(store):
            seed_publication_subjects(store, tracks, discoveries=keys, now=now)
            subjects = store.discovery.discovered_tracks_by_keys(keys)
            for track in tracks:
                subject = subjects[track['key']]['recording_id']
                discovery_sources.retain(store.conn, subject, 'radio:seed', track['video_id'], now)

    catalog = SimpleNamespace(populate=Mock(side_effect=populate), radio=Mock())
    monkeypatch.setattr(discovery_composition, 'catalog', lambda _: catalog)
    worker = RecWorker(ctx)
    monkeypatch.setattr(worker, '_start_loop', lambda: None)
    try:
        worker._discover(10)
        artist_query.assert_called_once_with(15, 30)
        catalog.populate.assert_called_once_with(10, 4)
        catalog.radio.assert_called_once_with(10, 6, 12)
        # Discovery persists new inputs; the next scheduled grooming pass
        # incorporates them into candidate bundles without queueing Job.BUNDLES directly.
        assert len(store.discovery.discovered_track_keys()) == 12
        assert fresh_pool.pick(store, 11) == []
        assert not worker.jobs.has(Job.BUNDLES) and not worker.jobs.has(Job.HOME)
        assert worker._refresh_bundles() is not None
        assert len(fresh_pool.pick(store, 11)) == 12
        assert worker.jobs.has(Job.HOME)
    finally:
        worker.shutdown()


@pytest.mark.parametrize("fails", [False, True])
def test_discovery_finishes_and_queues_candidate_refresh_only_on_success(store, monkeypatch, fails):
    from yt_playlist.rec import discover
    _, ctx = _ctx(store, FakeClient())
    worker = RecWorker(ctx)
    monkeypatch.setattr(worker, '_start_loop', lambda: None)

    def scan(*args):
        assert worker.discovery_busy and not worker.busy
        if fails:
            raise RuntimeError("Offline")
        return {}

    monkeypatch.setattr(discover, "run_discovery", scan)
    if fails:
        with pytest.raises(RuntimeError, match="Offline"):
            worker._discover(10)
    else:
        worker._discover(10)
    assert not worker._discovering
    assert not worker.jobs.has(Job.BUNDLES)
    assert not worker.jobs.has(Job.HOME)
    assert not worker.discovery_busy
    worker.shutdown()


def test_discovery_retries_an_actual_sql_deadline_without_an_exception_trace(
        file_backed_store, monkeypatch, caplog):
    import logging
    import sqlite3
    from yt_playlist.core.activity import work_budget
    from yt_playlist.rec import discover

    store = file_backed_store
    _, ctx = _ctx(store, FakeClient())
    worker = RecWorker(ctx)
    monkeypatch.setattr(worker, '_start_loop', lambda: None)
    waits, connections = [], []
    attempts = 0

    def wait(delay):
        waits.append(delay)
        return len(waits) == 3

    def scan(*args):
        nonlocal attempts
        attempts += 1
        assert worker.discovery_busy
        if attempts == 1:
            with store.read_view() as reader:
                connections.append(reader.conn)
                with work_budget(.005):
                    reader.conn.execute('WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL '
                        'SELECT x+1 FROM n WHERE x<100000000) SELECT SUM(x) FROM n').fetchone()
        assert not worker.jobs.has(Job.BUNDLES), 'A failed discovery must not queue candidate preparation'
        assert not worker.jobs.has(Job.HOME), 'Discovery must not publish a Home menu directly'
        return {}

    from yt_playlist.core.worker_coordinator import Again
    monkeypatch.setattr(discover, 'run_discovery', scan)
    with caplog.at_level(logging.INFO):
        retry = worker._discovery_turn()
        assert isinstance(retry, Again) and retry.after == 60
        assert worker._discovery_turn() is None
    assert attempts == 2
    assert not worker._discovering
    assert not worker.jobs.has(Job.HOME)
    assert 'Discovery deferred by read deadline' in caplog.text
    assert not any(record.exc_info for record in caplog.records)
    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        connections[0].execute('SELECT 1')
    # A failed private read must release every reader slot for the next pass.
    for _ in range(4):
        assert store._analytics_readers.acquire(blocking=False)
    for _ in range(4):
        store._analytics_readers.release()
    worker.shutdown()


@pytest.mark.parametrize('failure', ['closing', 'unexpected'])
def test_discovery_ticker_distinguishes_shutdown_from_unexpected_failures(store, monkeypatch, caplog, failure):
    from yt_playlist.core.activity import WorkClosing

    _, ctx = _ctx(store, FakeClient())
    worker = RecWorker(ctx)

    def fail(now):
        if failure == 'closing':
            worker._stop.set()
            raise WorkClosing('Stopping')
        raise RuntimeError('Unexpected discovery failure')

    monkeypatch.setattr(worker, '_discover', fail)
    scheduled = {}
    monkeypatch.setattr(worker.work, 'schedule', lambda name, target, **kw: scheduled.setdefault(name, target))
    worker.start_ticker()
    turn = scheduled['rec: discovery']
    import logging
    with caplog.at_level(logging.INFO):
        if failure == 'closing':
            assert turn() is None
            assert not any(record.exc_info for record in caplog.records)
        else:
            with pytest.raises(RuntimeError, match='Unexpected discovery failure'):
                turn()
    worker.shutdown()


