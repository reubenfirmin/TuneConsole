"""Installed native receipt retirement preserves committed music and history."""
from copy import deepcopy
from dataclasses import replace
import json

import pytest

from tests.test_radio_checkpoint_upgrade import _saved_native
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap
from yt_playlist.composition.store import Store
from yt_playlist.web.radio_persistence import RadioPersistence


@pytest.mark.parametrize('interrupted', [False, True])
def test_installed_receipt_retirement_preserves_checkpoint_and_first_sounds(tmp_path, monkeypatch, interrupted):
    store = Store(tmp_path / 'installed.db')
    try:
        with store.conn.atomic():
            schema_bootstrap.install_release(store.conn, 1.)
        with monkeypatch.context() as predecessor:
            predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:285])
            migrate(store.conn)
        store._bind_repositories()
        original, local_id = _saved_native(store)
        first_sounds = {'episode_id': 'first-sounds', 'local_id': local_id, 'state': 'saved'}
        store.radio_checkpoints.save_first_sounds(first_sounds, new=True)
        operation = {'session_revision': 1, 'kind': 'append', 'lists': []}
        recovery = {'episode_id': original['episode_id'], 'launch_id': original['launch_id']}
        with store.conn.atomic():
            store.conn.execute('UPDATE radio_sessions SET operation_json=?,seeded_recovery=? WHERE selected=1',
                               (json.dumps(operation), json.dumps(recovery)))
        history = [tuple(row) for row in store.conn.execute('SELECT * FROM schema_changes ORDER BY version')]
        queue = [tuple(row) for row in store.conn.execute('SELECT * FROM radio_queue_items ORDER BY position')]
        saved = deepcopy(store.playlists.device_playlist(local_id))
        checkpoint = store.radio_checkpoints.load()
        launches = store.radio_checkpoints.launch_receipts()

        if interrupted:
            change = regular.CHANGES[285]

            def fail_after_drop(connection, context):
                change.apply(connection, context)
                raise OSError('interrupted Radio receipt retirement')

            with monkeypatch.context() as failed:
                failed.setattr(regular, 'CHANGES', (*regular.CHANGES[:285], replace(change, apply=fail_after_drop)))
                with pytest.raises(OSError, match='interrupted Radio'):
                    migrate(store.conn)
            assert [tuple(row) for row in store.conn.execute('SELECT * FROM schema_changes ORDER BY version')] == history
            assert json.loads(store.conn.execute('SELECT seeded_recovery FROM radio_sessions WHERE selected=1')
                              .fetchone()[0]) == recovery
            assert store.radio_checkpoints.load() == checkpoint

        store.init_schema()
        columns = {row[1] for row in store.conn.execute('PRAGMA table_info(radio_sessions)')}
        assert not {'operation_json', 'seeded_recovery'} & columns
        assert store.radio_checkpoints.load() == checkpoint
        assert store.radio_checkpoints.first_sounds() == first_sounds
        assert store.radio_checkpoints.launch_receipts() == launches
        assert store.playlists.device_playlist(local_id) == saved
        assert [tuple(row) for row in store.conn.execute('SELECT * FROM radio_queue_items ORDER BY position')] == queue
        assert [tuple(row) for row in store.conn.execute('SELECT * FROM schema_changes WHERE version<=285 ORDER BY version')] == history
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()

        # The installed checkpoint then cuts over exactly once to the ordinary
        # app queue. It preserves the old user playlist, repeated order and listen
        # evidence without waiting for an observation or replaying a receipt.
        upgraded = RadioPersistence(store.radio_checkpoints).upgrade_native(store, now=500.)
        assert upgraded['app_owned'] and upgraded['heard'] == original['heard']
        assert [track['recording_id'] for track in upgraded['tracks']] == [track['recording_id'] for track in original['tracks']]
        assert store.playlists.device_playlist(local_id) == saved
        assert store.radio_checkpoints.first_sounds() == first_sounds
        store.init_schema()
        assert store.radio_checkpoints.load()[0] == upgraded
    finally:
        store.conn.close()
