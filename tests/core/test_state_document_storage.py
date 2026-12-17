"""Transactional file publications retain user state."""

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.controllers.managed_file_retention import ManagedFileRetention
from yt_playlist.core import fao
from yt_playlist.core.file_paths import document_record_path as record_path
from yt_playlist.repos.collection_retention import CollectionRetentionRepo
from yt_playlist.repos.companion_ordering import CompanionOrderingRepo
from yt_playlist.repos.managed_file_candidates import Orphans
from yt_playlist.repos.managed_file_retention import ManagedFileRetentionRepo
from yt_playlist.repos.state_document_files import HOME, LISTENER


def test_file_revisions_preserve_pinned_readers_rollback_and_retention(file_backed_store):
    store = file_backed_store
    with store.conn.atomic():
        first = HOME.write(store.conn, 'offer-window', {'epoch': 1})
    with store.read_snapshot() as snapshot:
        assert HOME.read(snapshot.store.conn, 'offer-window') == {'epoch': 1}
        with store.conn.atomic():
            second = HOME.write(store.conn, 'offer-window', {'epoch': 2})
        assert first != second
        assert HOME.read(snapshot.store.conn, 'offer-window') == {'epoch': 1}
        assert not snapshot.publish(lambda: pytest.fail('Accepted replaced document'), validate_inputs=True)
    with pytest.raises(RuntimeError, match='Interrupt'):
        with store.conn.atomic():
            HOME.write(store.conn, 'offer-window', {'epoch': 3})
            LISTENER.write(store.conn, 'replay', {'cursor': 100})
            raise RuntimeError('Interrupt')
    assert HOME.read(store.conn, 'offer-window') == {'epoch': 2}
    assert LISTENER.read(store.conn, 'replay') is None
    assert CollectionRetentionRepo(store).delete_receipts([second]) == 0
    assert record_path(HOME.directory(store.conn), second).is_file()


def test_document_collection_keeps_current_and_pinned_files(file_backed_store):
    store = file_backed_store
    root = HOME.directory(store.conn)
    work = Orphans([(root, HOME.domain)])
    collector = ManagedFileRetention(store, ManagedFileRetentionRepo(store), [(root, HOME.domain)], [])
    try:
        with store.conn.atomic():
            first = HOME.write(store.conn, 'offer-window', {'epoch': 1})
        with store.read_snapshot() as snapshot:
            assert HOME.read(snapshot.store.conn, 'offer-window') == {'epoch': 1}
            with store.conn.atomic():
                second = HOME.write(store.conn, 'offer-window', {'epoch': 2})
            paths = [record_path(root, identity) for identity in (first, second)]
            batch = [(root, HOME.domain, path, fao.read(path).info, None) for path in paths]
            assert collector._collect_batch(work, batch) == 0
            assert all(path.is_file() for path in paths)
        assert collector._collect_batch(work, batch) == 1
        assert not paths[0].exists() and paths[1].is_file()
        assert HOME.read(store.conn, 'offer-window') == {'epoch': 2}
    finally:
        collector.close()
        work.close()


def test_memory_document_owner_is_removed_when_store_closes():
    store = Store(':memory:')
    try:
        store.init_schema()
        with store.conn.atomic():
            HOME.write(store.conn, 'offer-window', {'epoch': 1})
        root = HOME.directory(store.conn)
        assert root.is_dir()
    finally:
        store.conn.close()
    assert not root.exists()


def test_companion_workspace_retains_exact_tracks_order_and_cleans_files():
    tracks = [{'recording_id': 1, 'title': 'First', 'nested': {'raw': '  exact  '}},
              {'recording_id': 2, 'title': 'Second', 'extra': [None, 3]}]
    with CompanionOrderingRepo.open() as repo:
        root = repo._root
        assert [row[1] for row in repo._conn.execute('PRAGMA table_info(tracks)')] == ['recording']
        repo.add_tracks(tracks)
        repo.add_scores([(8, 1, .3), (8, 2, .9), (9, 1, 1.)])
        assert list(repo.ranked(8)) == tracks[::-1]
        assert list(repo.ranked(9)) == tracks[:1]
    assert not root.exists()
