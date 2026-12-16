"""Merge-dismissal cutover, restart persistence, and summary dependencies."""
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.core.test_enrichment_preference_storage import preference_database, preference_predecessor
from yt_playlist.composition.store import Store
from yt_playlist.controllers.summary_inputs import DEPENDENCIES
from yt_playlist.core.migrations import migrate
from yt_playlist.core.schema_contract import MigrationError


def test_migration_preserves_groups_times_and_account_scopes(preference_database):
    conn, path = preference_database
    with conn:
        conn.execute("INSERT INTO accounts(id,label,is_master) VALUES (1,'Main',1)")
        conn.execute("INSERT INTO accounts(id,label,is_master) VALUES (2,'Other',0)")
        groups = {
            '@account:1:LM|shared': {'members': ['@account:1:LM', 'shared'], 'created_at': 12.5},
            '@account:2:LM|shared': {'members': ['@account:2:LM', 'shared'], 'created_at': None},
            'absent|shared': {'members': ['absent', 'shared'], 'created_at': 3.0},
        }
        conn.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', ('playlist_merge_dismissals', json.dumps(groups)))
    migrate(conn)
    assert dict(conn.execute('SELECT signature,created_at FROM playlist_merge_dismissals')) == {
        signature: group['created_at'] for signature, group in groups.items()}
    assert not conn.execute("SELECT 1 FROM settings WHERE key='playlist_merge_dismissals'").fetchall()
    store = Store(path)
    try:
        store.init_schema()
        assert store.overlaps.get_ignored_merges() == [
            {'signature': signature, 'members': groups[signature]['members']}
            for signature in ('@account:1:LM|shared', 'absent|shared', '@account:2:LM|shared')]
        store.overlaps.ignore_merge('unused', ['shared', '@account:1:LM'], 99.)
        assert store.conn.execute('SELECT created_at FROM playlist_merge_dismissals '
                                 'WHERE signature=?', ('@account:1:LM|shared',)).fetchone()[0] == 12.5
        store.overlaps.unignore_merge('absent|shared')
        assert not store.conn.execute('SELECT 1 FROM playlist_merge_dismissal_members '
                                      "WHERE signature='absent|shared'").fetchall()
        store.overlaps.ignore_merge('unused', ['shared', 'new', '@account:1:LM'], 100.)
    finally:
        store.conn.close()
    reopened = Store(path)
    try:
        reopened.init_schema()
        assert reopened.overlaps.get_ignored_merge_sigs() == {
            '@account:1:LM|shared', '@account:2:LM|shared', '@account:1:LM|new|shared'}
    finally:
        reopened.conn.close()
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize('raw', ['{broken', '[]', '{"group":{"members":null}}',
                                  '{"group":{"members":["shared"],"created_at":"bad"}}'])
def test_bad_dismissal_keeps_old_data_and_its_unfinished_migration(preference_database, raw):
    conn, _ = preference_database
    with conn:
        conn.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', ('playlist_merge_dismissals', raw))
    with pytest.raises(MigrationError, match='merge dismissal'):
        migrate(conn)
    assert conn.execute('SELECT name FROM schema_changes ORDER BY version DESC LIMIT 1').fetchone()[0] == \
        'enrichment_preference_storage'
    assert conn.execute("SELECT value FROM settings WHERE key='playlist_merge_dismissals'").fetchone()[0] == raw
    assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='playlist_merge_dismissals'").fetchall()


def test_merge_dismissal_members_and_timestamp_are_one_write(store):
    with store.conn:
        store.conn.execute('CREATE TEMP TRIGGER fail_dismissal_member BEFORE INSERT ON playlist_merge_dismissal_members '
                           "WHEN NEW.playlist_scope_id='second' "
                           "BEGIN SELECT RAISE(ABORT,'interrupted dismissal'); END")
    with pytest.raises(sqlite3.IntegrityError, match='interrupted dismissal'):
        store.overlaps.ignore_merge('unused', ['first', 'second'], 1.)
    assert not store.overlaps.get_ignored_merge_sigs()
    assert not store.conn.execute('SELECT 1 FROM playlist_merge_dismissal_members').fetchall()


def test_cleanup_dependencies_follow_relational_dismissals(store):
    dependencies = DEPENDENCIES['cleanup']
    assert ('settings', 'key:playlist_merge_dismissals') not in dependencies
    assert {('playlist_merge_dismissals', ''), ('playlist_merge_dismissal_members', '')} <= dependencies
    with store.read_snapshot() as snapshot:
        snapshot.store.overlaps.cleanup_preferences()
        store.overlaps.ignore_merge('unused', ['first', 'second'], 1.)
        assert not snapshot.publish(lambda: pytest.fail('Published stale cleanup'), validate_inputs=True)
