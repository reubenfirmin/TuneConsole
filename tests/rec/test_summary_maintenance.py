"""Normal worker maintenance owns recap and cleanup freshness, including retries."""
from contextlib import closing
from datetime import datetime, timezone
import logging
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from tests.conftest import seed_catalog_track
from tests.home_fixture_support import without_metadata_providers
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, native_sql_calls, reuse_reporting_reader,
    without_query_timing,
)
from yt_playlist.controllers import trend_preparation
from yt_playlist.core import schema_inspection
from yt_playlist.core.store import Store
from yt_playlist.library import analysis
from yt_playlist.rec import actions, maintenance
from yt_playlist.rec.rec_worker import RecWorker


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """The focused FastAPI route has no application background lifecycle."""


@pytest.fixture(scope='module')
def _pristine_current_schema():
    # Summary maintenance consumes an installed schema. Admission validation
    # belongs below this worker; keep its actual snapshot guards and SQL input.
    with bounded_consumer_schema((('techno', 'Techno'),)) as schema:
        assert schema.execute('PRAGMA query_only').fetchone()[0] == 1
        assert schema.execute('SELECT count(*) FROM schema_changes').fetchone()[0] > 0
        assert schema._revision_script
        assert not schema.execute('PRAGMA foreign_key_check').fetchone()
        yield schema


@pytest.fixture(autouse=True)
def summary_vocabulary(monkeypatch):
    from tests.genre_catalog_support import bound_catalog

    bound_catalog(monkeypatch, entries=(('techno', 'Techno'),))


def timestamp(month):
    return datetime.fromisoformat(month + '-10').replace(tzinfo=timezone.utc).timestamp()


def worker_for(store, monkeypatch, now):
    worker = RecWorker(SimpleNamespace(store=store, now_fn=lambda: now[0],
        logger=logging.getLogger(__name__)))
    monkeypatch.setattr(worker, '_start_loop', lambda: None)
    return worker


def tick(worker):
    worker.projections.poll()
    run_pending(worker)


def run_pending(worker):
    """Finish the explicitly queued domain steps on their single runner."""
    worker.work.coordinator.call(lambda: list(worker._run_pending()))


def seed(store):
    iid = store.accounts.upsert_account('Listener', None, True)
    seed_catalog_track(store, 'song', 'Song', 'Artist', video_id='video', genre='Techno')
    for month in ('2026-08', '2026-09', '2026-10'):
        store.history.record_history_plays(iid, timestamp(month), ['song'], source_timezone='UTC')
    return iid


@pytest.fixture
def summary_store(native_sql_calls, tmp_path, _pristine_current_schema):
    with _file_consumer_store(tmp_path, _pristine_current_schema) as store:
        yield store


def test_cold_jobs_coalesce_with_learning_and_publish_recap_route_and_cleanup(
        summary_store, monkeypatch, without_metadata_providers):
    from fastapi import FastAPI
    from fastapi.templating import Jinja2Templates
    from yt_playlist.web.routes import trends

    store = summary_store
    iid = seed(store)
    store.playlists.upsert_playlist(iid, 'empty', 'Empty playlist', 0, '', 0)
    now = [timestamp('2026-10')]
    worker = worker_for(store, monkeypatch, now)
    rebuilds = []
    monkeypatch.setattr(worker, '_prepare_content', lambda: False)
    monkeypatch.setattr(worker, '_do_rebuild', lambda: rebuilds.append(True))
    worker._schedule(full=True)
    worker.projections.poll()
    worker.projections.poll()
    assert worker.jobs.has('trends') and worker.jobs.has('cleanup') and worker.jobs.has('library_taste')
    run_pending(worker)
    assert rebuilds == [True]
    assert store.rec_proposals.get_proposals('trend_rollups')['story']['month'] == '2026-09'
    assert store.rec_proposals.library_taste_summary()['genre_plays'] == {'Techno': 4}
    card = next(c for c in actions.take_action(store, now[0], {}) if c.kind == 'cleanup')
    assert card.badge == '1'
    # Exercise the published output through its actual route and template.
    # Application startup and its other workers have separate integration owners.
    templates = Jinja2Templates(directory=str(Path(trends.__file__).resolve().parents[1] / 'templates'))
    templates.env.globals.update(asset_v='test', exit_on_idle=False)
    app = FastAPI()
    app.include_router(trends.build(SimpleNamespace(store=store, templates=templates, rec_worker=worker)))
    with TestClient(app) as client:
        response = client.get('/trends/story/2026-09')
        assert response.status_code == 200
        assert 'September' in response.text
    # Reading the recap updates a display stamp, not a new source generation.
    worker.projections.retry_at.clear()
    worker.projections.poll()
    assert not worker.busy


def test_source_changes_refresh_only_relevant_jobs_and_month_rollover(store, monkeypatch):
    iid = seed(store)
    now = [timestamp('2026-10')]
    worker = worker_for(store, monkeypatch, now)
    tick(worker)
    worker.projections.retry_at.clear()
    before = worker.projections.completed.copy()
    recording = store.tracks.track_detail('video')['recording_id']
    store.enrichment_queue.mark_recordings_enriched([recording], 2)
    worker.projections.poll()
    assert not worker.busy  # enrichment scheduling consumes no summary input
    store.player_events.record_player_event(iid, 'progress', 'video', 30, 200, None, '{}', now[0])
    worker.projections.poll()
    assert not worker.busy  # playback progress must not launch library-wide scans
    store.history.record_history_plays(iid, now[0] + 86400, ['song'], source_timezone='UTC')
    worker.projections.poll()
    assert worker.jobs.has('trends') and not worker.jobs.has('cleanup')
    assert worker.jobs.has('library_taste')
    run_pending(worker)
    assert worker.projections.completed['trends'] != before['trends']
    assert worker.projections.completed['cleanup'] == before['cleanup']
    assert store.rec_proposals.library_taste_summary()['genre_plays'] == {'Techno': 5}
    worker.projections.retry_at.clear()
    store.playlists.upsert_playlist(iid, 'new-empty', 'Synced empty playlist', 0, '', now[0])
    tick(worker)
    assert store.rec_proposals.get_proposals('cleanup')['count'] == 1
    worker.projections.retry_at.clear()
    now[0] = timestamp('2026-11')
    worker.projections.poll()
    assert worker.jobs.has('trends') and not worker.jobs.has('cleanup')
    run_pending(worker)
    assert store.rec_proposals.get_proposals('trend_rollups')['story']['month'] == '2026-10'


def test_recap_skips_unchanged_playlist_sync_and_refreshes_for_changed_membership(summary_store, monkeypatch):
    store = summary_store
    account = seed(store)
    first = store.tracks.track_ids_for_videos(['video'])['video']
    second = seed_catalog_track(store, 'other', 'Other song', 'Other artist', video_id='other', genre='Techno')
    now = timestamp('2026-10')
    playlist = store.playlists.upsert_playlist(account, 'playlist', 'Playlist', 1, 'original', now - 1)
    store.playlists.set_playlist_tracks(playlist, [first])
    worker = worker_for(store, monkeypatch, [now])
    worker.projections.poll(kinds=('trends',))
    run_pending(worker)
    before = store.rec_proposals.get_proposals('trend_rollups')
    assert before['story']['month'] == '2026-09'

    def refresh_tracks(tracks, at):
        revision = store.playlists.playlist_revision(account, 'playlist')
        assert store.playlists.publish_playlist_snapshot(
            account, 'playlist', 'Playlist', tracks, at, expected_revision=revision) == playlist
        assert store.playlists.playlist_revision(account, 'playlist') == revision

    worker.projections.retry_at.clear()
    store.playlists.upsert_playlist(account, 'playlist', 'Playlist', 1, 'original', now + 1)
    worker.projections.poll(kinds=('trends',))
    assert not worker.jobs.has('trends')
    refresh_tracks([first], now + 2)
    worker.projections.poll(kinds=('trends',))
    assert not worker.jobs.has('trends')
    assert store.rec_proposals.get_proposals('trend_rollups') == before
    assert store.playlists.get_playlist_track_ids(playlist) == [first]

    refresh_tracks([second], now + 3)
    assert store.playlists.get_playlist_track_ids(playlist) == [first]
    assert not worker.jobs.has('trends')
    revision = store.playlists.playlist_revision(account, 'playlist')
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'remove',
                                         occurrence=saved['entries'][0]['id'])
    saved = store.playlists.device_playlist(playlist)
    recording = store.tracks.catalog_subject(second)['recording_id']
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append',
                                         added=[(second, recording, None, 'local', None)])
    assert store.playlists.playlist_revision(account, 'playlist') > revision
    worker.projections.poll(kinds=('trends',))
    assert worker.jobs.has('trends')
    run_pending(worker)
    assert store.playlists.get_playlist_track_ids(playlist) == [second]
    assert worker.projections.failures['trends'] == 0
    assert store.rec_proposals.get_proposals('trend_rollups')['story']['month'] == '2026-09'


@pytest.mark.parametrize('kind', ['trends', 'cleanup'])
def test_conflicting_publication_retries_with_backoff_and_keeps_last_good(store, monkeypatch, kind):
    iid = seed(store)
    now = [timestamp('2026-10')]
    worker = worker_for(store, monkeypatch, now)
    tick(worker)
    surface = maintenance.SURFACES[kind]
    saved = store.rec_proposals.get_proposals(surface)
    worker.projections.completed.pop(kind)
    worker.projections.retry_at.clear()
    owner, name = (trend_preparation, 'calculate') if kind == 'trends' else (analysis, 'prepare_cleanup')
    original = getattr(owner, name)
    conflicts = []

    def conflict(reader, *args):
        connection = reader.trends.repository.conn if kind == 'trends' else reader.conn
        assert connection is not store.conn
        result = original(reader, *args)
        store.playlists.upsert_playlist(iid, 'race', 'Changed during calculation', 0, '', now[0])
        conflicts.append(reader)
        return result

    monkeypatch.setattr(owner, name, conflict)
    tick(worker)
    assert len(conflicts) == 1
    assert store.rec_proposals.get_proposals(surface) == saved
    assert worker.projections.failures[kind] == 1
    assert worker.projections.retry_at[kind] > maintenance.time.monotonic()
    worker.projections.poll()
    assert kind not in worker.projections.active
    monkeypatch.setattr(owner, name, original)
    worker.projections.retry_at.clear()
    tick(worker)
    assert worker.projections.failures[kind] == 0
    assert store.rec_proposals.get_proposals('cleanup')['count'] == 1


@pytest.mark.usefixtures('without_query_timing')
def test_restart_and_external_import_are_not_lost_and_shutdown_stops_admission(summary_store, monkeypatch):
    store = summary_store
    path = store._db_path
    with reuse_reporting_reader(store, monkeypatch):
        iid = seed(store)
        now = [timestamp('2026-10')]
        worker = worker_for(store, monkeypatch, now)
        tick(worker)
        with sqlite3.connect(path) as writer:
            writer.execute("INSERT INTO settings(key,value) VALUES ('takeout_imported_at','123') "
                           "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
        worker.projections.retry_at.clear()
        worker.projections.poll()
        assert worker.jobs.has('trends') and worker.jobs.has('cleanup')
        run_pending(worker)
    store.conn.close()
    store = Store(path)
    with closing(store.conn), schema_inspection.reuse_tables(store.conn):
        # Bootstrap is below this worker's boundary. Reopening and admission
        # remain genuine, as do the external commit and publication guards.
        store.conn.execute('PRAGMA synchronous=OFF')
        store.init_schema()
        with reuse_reporting_reader(store, monkeypatch):
            store.playlists.upsert_playlist(iid, 'offline-empty', 'Offline change', 0, '', now[0])
            worker = worker_for(store, monkeypatch, now)
            tick(worker)
            assert store.rec_proposals.get_proposals('cleanup')['count'] == 1
            worker.shutdown()
            worker.projections.completed.clear()
            worker.projections.poll()
            assert not worker.busy


def test_full_rebuild_failure_does_not_swallow_summary_jobs(store, monkeypatch):
    seed(store)
    worker = worker_for(store, monkeypatch, [timestamp('2026-10')])

    def fail():
        raise RuntimeError('learning temporarily unavailable')

    monkeypatch.setattr(worker, '_do_rebuild', fail)
    worker._schedule(full=True)
    tick(worker)
    assert store.rec_proposals.get_proposals('trend_rollups')['story']
    assert store.rec_proposals.get_proposals('cleanup') == {'count': 0, 'thumbnails': []}
    assert not worker.projections.active


@pytest.mark.parametrize('analytics_enabled', [False, True])
def test_poll_shares_one_scoped_capture_despite_unrelated_key_churn(store, monkeypatch, analytics_enabled):
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1' if analytics_enabled else '0')
    seed(store)
    worker = worker_for(store, monkeypatch, [timestamp('2026-10')])
    captures = []
    original = store._snapshot_revisions.capture

    def capture(*args, **kwargs):
        dependencies = args[0] if args else kwargs.get('dependencies')
        assert dependencies is not None, 'Projection polling copied every per-record revision'
        result = original(*args, **kwargs)
        captures.append(result)
        return result

    monkeypatch.setattr(store._snapshot_revisions, 'capture', capture)
    worker.projections.poll()
    assert len(captures) == 1
    baseline = captures.pop()
    assert baseline
    assert all(not key or (table, key) in set().union(*maintenance.DEPENDENCIES.values())
               for table, key in baseline)
    with store.conn:
        store.conn.executemany('INSERT INTO settings VALUES (?,?)',
                               [(f'unrelated-{i}', 'value') for i in range(4)])
        store.conn.execute("DELETE FROM settings WHERE key LIKE 'unrelated-%'")
    assert len(original()) > len(baseline)
    worker.projections.poll()  # Coalesced jobs are still active on this idle tick.
    assert captures == [baseline]
    expected = {'trends', 'cleanup', 'library_taste'} | ({'analytics'} if analytics_enabled else set())
    assert worker.projections.active == expected


def test_local_import_receipt_invalidates_only_trends_inputs(store):
    now = timestamp('2026-10')
    before = {kind: maintenance.inputs(store, kind, now) for kind in maintenance.SURFACES}
    store.settings.set_setting('unrelated', 'new')
    store.sync.begin_attempt(now - 1)
    store.settings.set_setting('last_plays_sync_at', '123')
    assert {kind: maintenance.inputs(store, kind, now) for kind in maintenance.SURFACES} == before
    store.settings.set_setting('takeout_imported_at', '123')
    assert maintenance.inputs(store, 'trends', now) != before['trends']
    assert maintenance.inputs(store, 'cleanup', now) == before['cleanup']
