"""Recovery ownership follows complete repository writes and rolls back with them."""
from contextlib import closing
from dataclasses import replace

import pytest

from tests.genre_catalog_support import bound_catalog
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap, remove_recovery_operation_triggers
from yt_playlist.core.migrations import remove_recovery_reference_triggers
from yt_playlist.core.migrations import remove_prepared_input_triggers, remove_native_queue_triggers, remove_sample_embedding_triggers
from yt_playlist.core.migrations import remove_catalog_refresh_triggers, remove_source_projection_triggers, remove_album_work_triggers
from yt_playlist.repos import collection_recovery_epoch as epoch


@pytest.mark.parametrize('version,upgrade,before_count,after_count', [
    (317, remove_recovery_operation_triggers, 264, 249),
    (318, remove_recovery_reference_triggers, 249, 243),
    (319, remove_prepared_input_triggers, 243, 234),
    (320, remove_native_queue_triggers, 234, 227),
    (321, remove_sample_embedding_triggers, 227, 221),
    (322, remove_catalog_refresh_triggers, 221, 208),
    (323, remove_source_projection_triggers, 208, 202),
    (324, remove_album_work_triggers, 202, 199),
])
def test_operation_cutover_preserves_rows_history_and_interruption(tmp_path, monkeypatch, version, upgrade, before_count, after_count):
    bound_catalog(monkeypatch)
    monkeypatch.setattr(regular, 'CHANGES', regular.CHANGES[:version])
    store = Store(tmp_path / 'recovery.db')
    with closing(store.conn) as conn:
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1.)
        with monkeypatch.context() as old:
            old.setattr(regular, 'CHANGES', regular.CHANGES[:-1])
            store.init_schema()
        store.actions.record_action('merge', '{}', '[]', 'executed', '{}', 1.)
        # Seed the representation installed before recipe facets moved to files.
        from yt_playlist.repos import collection_documents
        with conn.atomic():
            reference = collection_documents.publish(conn, 'playlist-recipe', 1, {'kept': True})
            conn.execute("INSERT INTO playlist_scopes(id,provider_playlist_id,kind,recipe_id,recipe_revision,"
                         "recipe_created_at,recipe_recovery_filename,recipe_recovery_digest,recipe_recovery_bytes,recipe_facets) "
                         "VALUES ('recovery','recovery','shared',1,'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',1,?,?,?,'[]')", reference)
        tables = ('actions', 'action_steps', 'playlist_scopes', 'radio_sessions', 'road_trip_recipes', 'collection_file_writes')
        before = {t: list(map(tuple, conn.execute(f'SELECT * FROM {t} ORDER BY 1'))) for t in tables}
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        triggers = dict(conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'"))
        change = regular.CHANGES[-1]
        def interrupted(connection, context):
            change.apply(connection, context)
            raise RuntimeError('interrupted recovery migration')
        with monkeypatch.context() as failure:
            failure.setattr(regular, 'CHANGES', (*regular.CHANGES[:-1], replace(change, apply=interrupted)))
            with pytest.raises(RuntimeError, match='interrupted recovery'):
                migrate(conn)
        assert dict(conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'")) == triggers
        migrate(conn)
        remaining = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        assert set(triggers)-remaining == set(upgrade.NAMES)
        assert (len(triggers), len(remaining)) == (before_count, after_count)
        assert before == {t: list(map(tuple, conn.execute(f'SELECT * FROM {t} ORDER BY 1'))) for t in tables}
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:-1] == history
        store.init_schema()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def test_action_publication_replay_retirement_and_notification_rollback(store, monkeypatch):
    before = epoch.revision(store.conn)
    action = store.actions.record_action('merge', '{}', '[]', 'executed', '{}', 1.)
    assert epoch.revision(store.conn) == before+1
    head = store.conn.execute('SELECT * FROM actions WHERE id=?', (action,)).fetchone()
    reference = tuple(head[k] for k in ('recovery_filename', 'recovery_digest', 'recovery_bytes'))
    with store.conn.atomic():
        store.actions.repository.update_action(action, 'executed', 2., revision=head['revision'], reference=reference)
    assert epoch.revision(store.conn) == before+1
    def abort(conn):
        conn.execute('UPDATE collection_file_writes SET ownership_revision=ownership_revision+1 WHERE id=0')
        raise RuntimeError('recovery notification failure')
    with monkeypatch.context() as failure:
        failure.setattr(epoch, 'changed', abort)
        with pytest.raises(RuntimeError, match='recovery notification'):
            store.actions.delete_action(action)
    assert store.actions.get_action(action) is not None
    assert epoch.revision(store.conn) == before+1
    store.actions.delete_action(action)
    assert epoch.revision(store.conn) == before+2
    store.actions.delete_action(action)
    assert epoch.revision(store.conn) == before+2


def test_playlist_references_and_unrelated_writes(store):
    before = epoch.revision(store.conn)
    store.playlist_recipes.set_recipe('recovery', {'kept': True}, 1.)
    assert epoch.revision(store.conn) == before+1
    from yt_playlist.repos import playlist_recipe_state
    row = playlist_recipe_state.header(store.conn, 'recovery', 'recipe')
    with store.conn.atomic():
        playlist_recipe_state.publish(store.conn, 'recovery', 'recipe', row['id'], row['revision'], row['created_at'],
            tuple(row[key] for key in playlist_recipe_state.REFERENCE), tuple(row[key] for key in playlist_recipe_state.RECIPE_FIELDS))
    assert epoch.revision(store.conn) == before+1
    with store.conn.atomic():
        store.conn.execute("UPDATE playlist_scopes SET group_name='changed' WHERE id='recovery'")
    assert epoch.revision(store.conn) == before+1


def test_epoch_notification_requires_transaction(store):
    with pytest.raises(ValueError, match='requires a transaction'):
        epoch.changed(store.conn)
