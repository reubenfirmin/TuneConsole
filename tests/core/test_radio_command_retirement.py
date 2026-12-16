"""Installed native receipt retirement preserves committed music and history."""
from copy import deepcopy
from dataclasses import replace
import json

import pytest

from tests.radio_native_support import _saved_native
from tests.core.predecessor_catalog import seed_entry
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap
from yt_playlist.composition.store import Store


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
        def installed_radio_source(video, title, artist, *, duration_s):
            return seed_entry(store.conn, video, title, artist, duration_s=duration_s)

        with monkeypatch.context() as installed:
            installed.setattr(store.tracks, 'upsert_track', installed_radio_source)
            original, local_id = _saved_native(store)
        first_sounds = {'episode_id': 'first-sounds', 'local_id': local_id, 'state': 'saved'}
        # Seed the installed representation; current writers use document files.
        with store.conn.atomic():
            store.conn.execute("INSERT INTO radio_sessions(id,status,first_sounds) "
                               "VALUES ('first-sounds','reserved',?)", (json.dumps(first_sounds),))
        operation = {'session_revision': 1, 'kind': 'append', 'lists': []}
        recovery = {'episode_id': original['episode_id'], 'launch_id': original['launch_id']}
        with store.conn.atomic():
            store.conn.execute('UPDATE radio_sessions SET operation_json=?,seeded_recovery=? WHERE selected=1',
                               (json.dumps(operation), json.dumps(recovery)))
        history = [tuple(row) for row in store.conn.execute('SELECT * FROM schema_changes ORDER BY version')]
        saved = deepcopy(store.playlists.device_playlist(local_id))
        launches = dict(store.conn.execute(
            'SELECT launch.value,s.id FROM radio_sessions s,json_each(s.launch_ids) launch'
        ))
        native = original['episode_id']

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

        store.init_schema()
        columns = {row[1] for row in store.conn.execute('PRAGMA table_info(radio_sessions)')}
        assert not {'operation_json', 'seeded_recovery'} & columns
        assert [tuple(row) for row in store.conn.execute('SELECT * FROM schema_changes WHERE version<=285 ORDER BY version')] == history
        # The account-owned session is retired; its saved playlist and the
        # separate First Sounds checkpoint remain.
        assert launches == {'saved-launch': native}
        assert not store.conn.execute('SELECT 1 FROM radio_sessions WHERE id=?', (native,)).fetchone()
        assert not store.conn.execute('SELECT 1 FROM radio_queue_items WHERE session_id=?', (native,)).fetchone()
        assert store.radio_checkpoints.launch_receipts() == {}
        assert store.radio_checkpoints.first_sounds() == first_sounds
        assert store.playlists.device_playlist(local_id) == saved
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
    finally:
        store.conn.close()
