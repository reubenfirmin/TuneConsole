"""Playback retention visits abandoned FAO stages while keeping the current inbox."""
import time
from contextlib import closing

import pytest

from tests.playback_feedback_support import event
from tests.store_fixture_support import bounded_consumer_schema, initialize_consumer
from yt_playlist.core import fao, playback_inbox_file
from yt_playlist.composition import playback_feedback
from yt_playlist.composition.store import Store


@pytest.fixture(scope='session')
def _pristine_current_schema(_pristine_empty_schema):
    return _pristine_empty_schema


def collect(store, now):
    for _ in range(128):
        store.retention.maintain_managed_files(now)
        if not store.retention.managed_pending():
            return
    pytest.fail('Managed-file collection did not complete within 128 turns')


def test_collection_keeps_queue_and_expires_abandoned_files(tmp_path, _pristine_current_schema):
    database = tmp_path / 'state.db'
    store = Store(database)
    with closing(store.conn):
        initialize_consumer(store, _pristine_current_schema)
        account = store.accounts.upsert_account('Main', None, True)
        assert account == 1
        store.tracks.upsert_track('song', 'Song', 'Artist', None, 180)
        queue = playback_feedback.inbox(store)
        queue.capture('player', account, event(10), 100)
        queue.capture('player', account, event(20), 101)
        original = playback_inbox_file.read(queue.path)
        abandoned = queue.path.parent / '.fao-pending-abandoned'
        abandoned.write_bytes(b'incomplete private stream')
        try:
            collect(store, time.time())
            assert abandoned.exists()
            store.retention.managed.close()
            collect(store, time.time() + 31 * 86400)
            assert not abandoned.exists()
            assert playback_inbox_file.read(queue.path) == original
            assert playback_feedback.drain(store) == 2
            assert playback_feedback.drain(store) == 0
            assert store.conn.execute('SELECT count(*) FROM player_events').fetchone()[0] == 2
        finally:
            store.retention.managed.close()
