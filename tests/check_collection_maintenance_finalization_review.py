"""Exercise real discovery and recovery maintenance through the scheduler."""
from contextlib import contextmanager
import logging
from pathlib import Path
import sqlite3
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from tests.file_custody_support import expire_file
from yt_playlist.controllers.collection_retention import CollectionCollector
from yt_playlist.core import collection_recovery, fao
from yt_playlist.core.worker_coordinator import BACKGROUND
from yt_playlist.rec import rec_params
from yt_playlist.rec.rec_worker import RecWorker


@contextmanager
def scheduled(store, monkeypatch, name, done, turns, publications):
    ctx = SimpleNamespace(store=store, client_provider=dict, now_fn=lambda: 100 * 86400.,
                          logger=logging.getLogger(__name__))
    # Shorten only this private fixture's clock interval; retain the real
    # registrations, continuation decisions and read/finalize implementation.
    worker = RecWorker(ctx, gc_initial_s=0, gc_tick_s=.01)
    work, finished = worker.work, Event()
    periodic, finalize = worker._periodic, worker.work.coordinator.finalize

    def observed_finalize(target, *args, **kwargs):
        def publish(*values, **options):
            publications.append((getattr(target, '__qualname__', type(target).__name__),
                                 store.conn.execute('PRAGMA query_only').fetchone()[0],
                                 work.coordinator.current, get_ident()))
            return target(*values, **options)
        return finalize(publish, *args, **kwargs)

    def selected_periodic(label, target, interval, delay):
        if label != name:
            return

        def turn():
            turns.append((label, store.conn.execute('PRAGMA query_only').fetchone()[0],
                          work.coordinator.current, get_ident()))
            result = target()
            if done():
                work.coordinator.cancel('rec: ' + label)
                finished.set()
            return result

        periodic(label, turn, interval, delay)

    monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
    monkeypatch.setattr(worker, '_periodic', selected_periodic)
    try:
        worker.start_ticker()
        assert finished.wait(10), f'The scheduled {name} did not reach its observable result'
        work.coordinator.call(lambda: None, priority=BACKGROUND)
        yield work
    finally:
        worker.shutdown()
        worker.join(5)
        work.close_admission()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_scheduled_discovery_expiry_preserves_real_generated_membership_and_unshown_entries(
        file_backed_store, monkeypatch, record_property):
    store = file_backed_store
    day, now = 86400., 100 * 86400.
    rec_params.set_param(store, 'discovery_gc_days', 30)
    keys = {}
    for title in ('Old', 'Held', 'Recent', 'Unshown'):
        keys[title] = store.discovery.upsert_discovered_track(
            title.lower(), 'v-' + title, title, 'Track artist', None, None, None, None,
            'radio:review-seed', 1)
    store.discovery.mark_offered('track', [keys['Old'], keys['Held']], now - 40 * day)
    store.discovery.mark_offered('track', [keys['Recent']], now - 5 * day)
    source = store.conn.execute('SELECT id,recording_id FROM track_sources WHERE video_id=?',
                                ('v-Held',)).fetchone()
    held_playlist = store.playlists.create_device_playlist(
        'Held generated mix', [(source['id'], source['recording_id'], None)], generated=True, now=1)
    for title in ('Old', 'Recent', 'Unshown'):
        store.discovery.upsert_discovered_album('album-' + title, 'Album artist', title,
                                                '2000', None, 1)
        store.discovery.upsert_discovered_artist('Artist ' + title, .5, [], [], None, 1)
    for kind, identifiers in (
            ('album', ['album-Old']), ('artist', ['Artist Old'])):
        store.discovery.mark_offered(kind, identifiers, now - 40 * day)
    for kind, identifiers in (
            ('album', ['album-Recent']), ('artist', ['Artist Recent'])):
        store.discovery.mark_offered(kind, identifiers, now - 5 * day)
    turns, publications, selections = [], [], []
    repository_type = type(store.discovery.repository)
    select = repository_type.expired_pool_rows

    def observed_selection(repository, *args, **kwargs):
        # Guarded snapshots use a mode=ro URI plus a write-denying authorizer;
        # PRAGMA query_only alone does not describe their write capability.
        with pytest.raises(sqlite3.DatabaseError, match='not authorized|readonly') as rejected:
            repository.conn.execute("UPDATE settings SET value=value WHERE key='review-no-such-key'")
        value = select(repository, *args, **kwargs)
        selections.append((repository.conn.execute('PRAGMA query_only').fetchone()[0],
                           rejected.value.sqlite_errorcode, value))
        return value

    monkeypatch.setattr(repository_type, 'expired_pool_rows', observed_selection)
    with scheduled(store, monkeypatch, 'discovery collection', lambda: True, turns, publications):
        tracks = store.discovery.discovered_track_keys()
        albums = {row['browse_id'] for row in store.discovery.get_discovered_albums()}
        artists = {row['artist'] for row in store.discovery.discovery_artist_view(now, 30)}
        held = store.rec_eligibility.generated_track_keys()
        record_property('entry_point', 'RecWorker.start_ticker -> discovery collection -> real gc_discovery')
        record_property('remaining_track_keys', tracks)
        record_property('remaining_album_ids', albums)
        record_property('remaining_artist_names', artists)
        record_property('real_generated_hold', held)
        record_property('selections', selections)
        record_property('scheduled_turns', turns)
        record_property('publications', publications)
        assert tracks == {keys['Held'], keys['Recent'], keys['Unshown']}
        assert albums == {'album-Recent', 'album-Unshown'}
        assert artists == {'Artist Recent', 'Artist Unshown'}
        assert held == {keys['Held']} and store.playlists.get_playlist(held_playlist) is not None
        assert selections and all(row[1] & 255 in (sqlite3.SQLITE_AUTH, sqlite3.SQLITE_READONLY)
                                  for row in selections)
        assert turns and all(row[1:3] == (1, True) for row in turns)
        assert publications and all(row[1:3] == (0, True) for row in publications)


def test_scheduled_collection_recovery_resumes_partial_cleanup_and_keeps_owned_recipe(
        file_backed_store, tmp_path, monkeypatch, record_property):
    store = file_backed_store
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    monkeypatch.setattr(CollectionCollector, 'LIMIT', 1)
    source = store.tracks.upsert_track('owned-song', 'Song', 'Artist', None, 200, True)
    recording = store.tracks.catalog_subject(source)['recording_id']
    pid = store.playlists.create_device_playlist('Owned recipe', [(source, recording, None)], now=1)
    scope = store.playlists.get_playlist(pid).playlist_scope_id
    recipe = {'model': 'review-fixture', 'facets': {}, 'tracks': ['owned-song']}
    store.playlist_recipes.set_recipe(scope, recipe, 1)
    owned = Path(store.conn.execute('SELECT recipe_recovery_filename FROM playlist_scopes WHERE id=?',
                                    (scope,)).fetchone()[0])
    owned_bytes = fao.read(owned).bytes
    unowned = [Path(collection_recovery.publish(store.conn, 'playlist-recipe', f'orphan-{i}',
                                               {'orphan': i})[0]) for i in range(3)]
    for path in [owned, *unowned]:
        expire_file(path)
    turns, publications = [], []
    with scheduled(store, monkeypatch, 'collection recovery',
                   lambda: any(not path.exists() for path in unowned), turns, publications):
        partial = [path.exists() for path in unowned]
        record_property('partial_unowned_files_retained', partial)
        record_property('partial_cleanup_pending', store.retention.collection_recovery_pending())
        assert any(partial) and not all(partial)
        assert store.retention.collection_recovery_pending()
        assert fao.read(owned).bytes == owned_bytes

    with scheduled(store, monkeypatch, 'collection recovery',
                   lambda: not any(path.exists() for path in unowned)
                   and not store.retention.collection_recovery_pending(), turns, publications):
        record_property('entry_point', 'RecWorker.start_ticker -> collection recovery -> real bounded file collector; worker/coordinator restart')
        record_property('final_unowned_files_retained', [path.exists() for path in unowned])
        record_property('final_recipe', store.playlist_recipes.get_recipe(scope))
        record_property('owned_bytes_unchanged', fao.read(owned).bytes == owned_bytes)
        record_property('scheduled_turns', turns)
        record_property('publications', publications)
        assert not any(path.exists() for path in unowned)
        assert not store.retention.collection_recovery_pending()
        assert fao.read(owned).bytes == owned_bytes
        assert store.playlist_recipes.get_recipe(scope) == recipe
        assert turns and all(row[1:3] == (1, True) for row in turns)
        assert publications and all(row[1:3] == (0, True) for row in publications)
