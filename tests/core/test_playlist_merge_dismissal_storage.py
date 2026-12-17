"""Merge dismissal writes and summary dependencies."""
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.controllers.summary_inputs import DEPENDENCIES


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
