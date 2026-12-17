"""Recovery ownership follows complete repository writes and rolls back with them."""

import pytest

from yt_playlist.repos import collection_recovery_epoch as epoch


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
