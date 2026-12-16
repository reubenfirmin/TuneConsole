"""Recovery from an interruption before a playlist deletion is sent."""

import pytest
from tests.store_fixture_support import initialize_consumer, without_query_timing
from tests.test_undo_recovery import RecoveryClient
from yt_playlist.composition.store import Store
from yt_playlist.library import executor, playlist_commands


@pytest.fixture(autouse=True)
def controlled_provider_retry_clock(monkeypatch):
    from yt_playlist.util.retry import with_retry

    # Preserve all actual failed reads and bounded retries. Provider backoff
    # time is below the uncertain-write/readback boundary exercised here.
    monkeypatch.setattr(playlist_commands, 'with_retry',
                        lambda fn, **options: with_retry(fn, sleep=lambda delay: None, **options))


class InterruptedDeletion(RecoveryClient):
    def __init__(self):
        super().__init__({'SOURCE':['a','b'],'KEEP':['a','b']})
        self.attempts = []
        self.reads = []

    def delete_playlist(self, playlistId):
        self.attempts.append(playlistId)
        raise SystemExit('interrupted after transport invocation')

    def get_playlist(self, playlistId, limit=None):
        self.reads.append((playlistId,limit))
        return super().get_playlist(playlistId,limit)


def _step(store, action):
    row, = store.conn.execute('SELECT * FROM action_steps WHERE action_id=?',(action,)).fetchall()
    return row


def _merge(store, account, memberships, client, now):
    executor.apply_result(store,{account:client},memberships,['a','b','c'],'all',now)


def private_store(path):
    store = Store(path)
    # Keep real on-disk reopens and uncertain-write recovery, independently
    # of SQLite's synchronization against a host power failure.
    store.conn.execute('PRAGMA synchronous=OFF')
    return store


def test_current_unsent_intent_survives_repair_and_admits_keeper_write(
        tmp_path, monkeypatch, _pristine_current_schema, native_sql_calls, without_query_timing):
    from tests.sync_support import refresh_playlist

    monkeypatch.setenv('YT_PLAYLIST_HOME',str(tmp_path/'home'))
    path = tmp_path/'unsent.db'
    store = private_store(path)
    try:
        initialize_consumer(store, _pristine_current_schema)
        account = store.accounts.upsert_account('Owner',None,True)
        client = InterruptedDeletion()
        for remote in ('SOURCE', 'KEEP'):
            refresh_playlist(store, account, client, remote, remote, 1)
        store.tracks.upsert_track('c', 'c', 'Artist', '', 180)
        memberships = [store.playlists.get_playlist_for_account(account, remote).id
                       for remote in ('SOURCE', 'KEEP')]
        def before_admission(*args,**kwargs):
            raise SystemExit('before admission')
        with monkeypatch.context() as patch:
            patch.setattr(store.actions,'begin_deletion',before_admission)
            with pytest.raises(SystemExit,match='before admission'):
                playlist_commands.delete_playlist(store,memberships[0],client,2)
        action, = store.actions.get_actions()
        step = dict(_step(store,action.id))
        assert (step['phase'],step['outcome'])==('pending','not_sent')
        assert not client.attempts
        store.conn.close()
        store = private_store(path)
        store.init_schema()
        assert dict(_step(store,action.id))==step
        _merge(store,account,memberships,client,3)
        for pid in memberships:
            store.youtube.reconcile_mirror(pid, {account: client})
        assert not client.attempts
        assert [[row['videoId'] for row in client._tracks[remote]] for remote in ('SOURCE','KEEP')]==[
            ['a','b','c'],['a','b','c']]
    finally:
        store.conn.close()
