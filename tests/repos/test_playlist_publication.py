"""Durable playlist ownership and atomic conditional remote publication (#379)."""
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.composition.store import Store


def seed(store, remote='PL', identity=None):
    identity = identity or store.accounts.upsert_account('main', None, True)
    ids = [store.tracks.upsert_track(v, v.upper(), 'Artist', 'Album', 200, library=False)
           for v in ('a', 'b', 'c')]
    revision = store.playlists.playlist_revision(identity, remote)
    pid = store.playlists.publish_playlist_snapshot(identity, remote, 'Mix', ids[:2], 100,
                                                    expected_revision=revision)
    return identity, pid, ids


def test_revision_guard_is_shared_by_independent_connections(tmp_path, consumer_store):
    path = tmp_path / 'ownership.db'
    first, second = consumer_store(path), Store(path)
    try:
        iid, pid, ids = seed(first)
        second.init_schema()
        revision = first.playlists.playlist_revision(iid, 'PL')
        second.playlists.set_playlist_tracks(pid, ids)
        second.playlists.set_playlist_track_count(pid, 3, 210)
        changed = second.playlists.get_playlist(pid)
        assert first.playlists.publish_playlist_snapshot(
            iid, 'PL', 'Old title', ids[:2], 200, expected_revision=revision) is None
        assert first.playlists.get_playlist(pid) == changed
        assert first.playlists.get_playlist_track_ids(pid) == ids
    finally:
        first.conn.close()
        second.conn.close()


def test_metadata_and_order_publish_in_one_transaction(tmp_path, monkeypatch, consumer_store):
    path = tmp_path / 'publication.db'
    store = consumer_store(path)
    try:
        iid, pid, ids = seed(store, remote='LM')
        revision = store.playlists.playlist_revision(iid, 'LM')
        original = store.playlists.repository._set_playlist_tracks
        with sqlite3.connect(path) as reader:
            def observed(playlist_id, track_ids, *, notify=True):
                # Even after metadata has been written, another connection sees the
                # complete previous publication, never a new title with old members.
                assert store.conn.in_transaction
                assert reader.execute('SELECT title,track_count,last_seen FROM playlists WHERE id=?',
                                      (pid,)).fetchone() == ('Mix', 2, 100)
                assert reader.execute('SELECT s.video_id FROM playlist_items p JOIN track_sources s '
                                      'ON s.id=p.track_source_id WHERE p.playlist_id=? ORDER BY p.position',
                                      (pid,)).fetchall() == [('a',), ('b',)]
                return original(playlist_id, track_ids, notify=notify)
            monkeypatch.setattr(store.playlists.repository, '_set_playlist_tracks', observed)
            assert store.playlists.publish_playlist_snapshot(
                iid, 'LM', 'New title', [ids[2], ids[0]], 200, expected_revision=revision) == pid
            assert reader.execute('SELECT title,track_count,last_seen FROM playlists WHERE id=?',
                                  (pid,)).fetchone() == ('New title', 2, 200)
            assert reader.execute('SELECT s.video_id FROM playlist_items p JOIN track_sources s '
                                  'ON s.id=p.track_source_id WHERE p.playlist_id=? ORDER BY p.position',
                                  (pid,)).fetchall() == [('c',), ('a',)]
    finally:
        store.conn.close()


def test_failed_publication_rolls_back_metadata_membership_and_revision(store):
    iid, pid, ids = seed(store, remote='LM')
    before = store.playlists.get_playlist(pid)
    revision = store.playlists.playlist_revision(iid, 'LM')
    with store.conn:
        store.conn.execute("CREATE TEMP TRIGGER reject_snapshot BEFORE INSERT ON playlist_items "
                           "WHEN NEW.track_source_id=(SELECT id FROM track_sources WHERE video_id='c') "
                           "BEGIN SELECT RAISE(ABORT,'injected failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match='injected failure'):
        store.playlists.publish_playlist_snapshot(iid, 'LM', 'New title', ids, 200,
                                                  expected_revision=revision)
    assert store.playlists.get_playlist(pid) == before
    assert store.playlists.get_playlist_track_ids(pid) == ids[:2]
    assert store.playlists.playlist_revision(iid, 'LM') == revision
    assert not store.conn.execute('SELECT 1 FROM track_sources WHERE library_origin IS NOT NULL AND id=?', (ids[2],)).fetchone()


def test_tokens_survive_removal_and_reappearance_including_initial_absence(store):
    iid = store.accounts.upsert_account('main', None, True)
    absent = store.playlists.playlist_revision(iid, 'PL')
    _, pid, ids = seed(store, identity=iid)
    store.playlists.remove_playlist(pid)
    assert store.playlists.publish_playlist_snapshot(iid, 'PL', 'Stale', ids, 200,
                                                    expected_revision=absent) is None
    removed = store.playlists.playlist_revision(iid, 'PL')
    assert absent == 0 and removed != absent
    replacement = store.playlists.publish_playlist_snapshot(iid, 'PL', 'Reappeared', ids, 300,
                                                            expected_revision=removed)
    assert replacement != pid
    assert store.playlists.get_playlist(replacement).title == 'Reappeared'


@pytest.mark.parametrize('remote', ['PL', 'LM'])
def test_another_account_or_playlist_does_not_invalidate_this_owner(store, remote):
    iid, pid, ids = seed(store, remote)
    other = store.accounts.upsert_account('other', 'other', False)
    seed(store, remote, other)
    revision = store.playlists.playlist_revision(iid, remote)
    other_pid = store.playlists.upsert_playlist(other, remote, 'Other account', 0, '', 200)
    store.playlists.set_playlist_tracks(other_pid, [])
    store.playlists.upsert_playlist(iid, 'UNRELATED', 'Other playlist', 0, '', 200)
    assert store.playlists.publish_playlist_snapshot(iid, remote, 'Mine', ids, 300,
                                                    expected_revision=revision) == pid


def test_explicit_membership_writers_advance_the_same_owner(store):
    iid, pid, ids = seed(store)
    unresolved = store.tracks.upsert_track(None, 'Unresolved', 'Artist', 'Album', 200)
    for source in (ids[2], unresolved):
        operations = (
            ('INSERT INTO playlist_items(playlist_id,track_source_id,position) VALUES (?,?,?)', (pid, source, 2)),
            ('UPDATE playlist_items SET position=5 WHERE playlist_id=? AND track_source_id=?', (pid, source)),
            ('DELETE FROM playlist_items WHERE playlist_id=? AND track_source_id=?', (pid, source)),
        )
        for sql, args in operations:
            revision = store.playlists.playlist_revision(iid, 'PL')
            with store.conn:
                store.conn.execute(sql, args)
            assert store.playlists.playlist_revision(iid, 'PL') != revision


def test_placement_update_advances_every_account_in_the_same_playlist_scope(store):
    first, _, _ = seed(store)
    second = store.accounts.upsert_account('other', 'other', False)
    _, second_playlist, _ = seed(store, identity=second)
    action = store.actions.record_action('add_tracks', '{}', '{}', 'pending', '{}', 1)
    with store.conn:
        store.conn.executemany('INSERT INTO action_targets(action_id,position,role,account_id,playlist_scope_id,'
                               "provider_playlist_id_snapshot) VALUES (?,?,'placement',?,'PL','PL')",
                               [(action, 0, first), (action, 1, second), (action, 2, second)])
    before = {account: store.playlists.playlist_revisions(account)['PL'] for account in (first, second)}
    with store.conn:
        store.conn.execute("UPDATE actions SET status='cancelled' WHERE id=?", (action,))
    after_cancel = {account: store.playlists.playlist_revision(account, 'PL') for account in (first, second)}
    assert after_cancel[first] != before[first]
    assert after_cancel[second] != before[second]

    store.playlists.remove_playlist(second_playlist)
    assert store.playlists.playlist_revisions(second)['PL'] not in (before[second], after_cancel[second])
