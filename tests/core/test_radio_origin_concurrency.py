"""Startup Radio reads must never fetch through another thread's SQLite connection."""
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from tests.core.test_predecessor_writes import installed
from tests.radio_session_support import radio_controller, seed_pool, wait_for_preparation
from yt_playlist.repos import radio_provenance
from yt_playlist.rec import transient
from yt_playlist.repos.radio_checkpoints import RadioCheckpointRepo


@pytest.mark.parametrize('installed', [107], indirect=True)
def test_radio_origins_use_owned_connection_while_enrichment_holds_writer(installed, monkeypatch):
    store, _ = installed
    with store._lock, store.conn:
        radio_provenance.remember(store.conn, 'known-radio')
    store.transient_radio_playlists.add('unsaved-radio')
    original = RadioCheckpointRepo.playlist_ids.__wrapped__
    connections = []

    def owned_read(repository):
        # Fail before entering SQLite: recreating the native SQLite/GIL deadlock
        # inside pytest could freeze the entire test process, including timeouts.
        assert repository.conn is not store.conn, 'Radio fetched on the busy serving connection'
        connections.append(repository.conn)
        return original(repository)

    # Instrument inside the read decorator, where SQL actually uses the admitted reader.
    from yt_playlist.repos.base import snapshot_read
    monkeypatch.setattr(RadioCheckpointRepo, 'playlist_ids', snapshot_read(owned_read))
    locked, release = threading.Event(), threading.Event()

    def enrichment():
        with store._lock:
            locked.set()
            assert release.wait(10)

    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(enrichment)
        assert locked.wait(2)
        try:
            assert transient.radio_list_ids(store) == ['known-radio', 'unsaved-radio']
        finally:
            release.set()
        writer.result(2)
    assert len(connections) == 1


@pytest.mark.parametrize('installed', [107], indirect=True)
def test_app_launch_numbers_title_using_its_reader_while_writer_is_busy(installed, monkeypatch):
    from yt_playlist.repos.base import synchronized
    from yt_playlist.repos.playlists import PlaylistRepo

    store, _ = installed
    account = store.accounts.upsert_account('Main', None, True)
    prefix = 'Radio Session · 2026-11-02'
    store.playlists.upsert_playlist(account, 'OLDER_RADIO', prefix + ' #1', 0, '', 1)
    serving = store.conn
    locked, read, release = threading.Event(), threading.Event(), threading.Event()
    original = PlaylistRepo.get_playlists.__wrapped__

    def owned_titles(repository, **kwargs):
        if locked.is_set() and not release.is_set():
            assert repository.conn is not serving, 'Launch title read borrowed the busy serving connection'
            read.set()
        return original(repository, **kwargs)

    monkeypatch.setattr(PlaylistRepo, 'get_playlists', synchronized(owned_titles))
    with radio_controller(monkeypatch, store, seed_pool(store)) as (radio, _, frames, *_):
        def enrichment():
            with store._lock:
                locked.set()
                assert release.wait(10)

        with ThreadPoolExecutor(max_workers=2) as requests:
            writer = requests.submit(enrichment)
            assert locked.wait(2)
            launch = requests.submit(radio.start, 'v1', local_date='2026-11-02')
            try:
                assert read.wait(3), 'App launch did not perform its title read independently'
                assert not launch.done(), 'Saving the queue must retain normal writer ownership'
            finally:
                release.set()
            writer.result(timeout=2)
            assert launch.result(timeout=5)['ok']
        wait_for_preparation(radio)
        assert radio.session.title == prefix + ' #2'
        saved = store.playlists.device_playlist(radio.session.local_id)
        assert saved['title'] == radio.session.title and saved['entries']
        assert not any(frame['type'] == 'navigate' for frame in frames)


@pytest.mark.parametrize('installed', [107], indirect=True)
def test_nested_origin_read_keeps_own_transaction_and_updates(installed):
    store, _ = installed
    with store._lock:
        store.conn.execute('BEGIN IMMEDIATE')
        try:
            radio_provenance.remember(store.conn, 'uncommitted-radio')
            assert store.playlists.radio_playlist_ids() == ['uncommitted-radio']
        finally:
            store.conn.rollback()
    assert store.playlists.radio_playlist_ids() == []
    with store.read_view() as reader:
        assert reader.playlists.radio_playlist_ids() == []
