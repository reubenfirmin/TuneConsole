"""Repository publication replaces the 51 implicit Library update triggers."""
from contextlib import closing

import pytest

from tests.core.test_recording_library import _existing_members, _flags
from tests.core.predecessor_catalog import seed_entry
from tests.genre_catalog_support import bound_catalog
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap, remove_library_update_triggers as upgrade
from yt_playlist.repos import recording_library, content_work


def _publish(store, browse, entries):
    store.collection.cache_album_tracklist(browse, browse, 'Artist', None, [],
        entries=[{'entry_id': entry} for entry in entries])


def _pending(store):
    return [tuple(row) for row in store.conn.execute(content_work.PAGE, (100000,))]


def test_upgrade_only_drops_triggers_and_preserves_library_and_queue(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'upgrade307.db')
    with closing(store.conn) as conn:
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1.)
        with monkeypatch.context() as old:
            old.setattr(regular, 'CHANGES', regular.CHANGES[:307])
            migrate(conn)
            store.init_schema()
        store.accounts.upsert_account('main', None, True)
        entry = seed_entry(conn, 'saved', 'Saved', 'Artist')
        other = seed_entry(conn, 'album', 'Album song', 'Artist', library=False)
        _publish(store, 'release', (entry, other))
        store.collection.add_saved_album({'browse': 'release'}, account_id=1)
        before = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        history = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]
        flags = [tuple(row) for row in conn.execute(
            'SELECT id,has_saved_source,has_eligible_listen,in_collection_album FROM recordings ORDER BY id')]
        pending = _pending(store)
        with monkeypatch.context() as target:
            target.setattr(regular, 'CHANGES', regular.CHANGES[:308])
            migrate(conn)
        assert before - conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == 51
        assert [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')][:-1] == history
        assert [tuple(row) for row in conn.execute(
            'SELECT id,has_saved_source,has_eligible_listen,in_collection_album FROM recordings ORDER BY id')] == flags
        assert _pending(store) == pending
        assert _flags(store, other) == (0, 0, 1)
        upgrade.validate(conn)
        migrate(conn)
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def test_playlist_replacement_removal_and_rollback_publish_album_retractions(store):
    account = store.accounts.upsert_account('main', None, True)
    first, second, third = [store.tracks.upsert_track(video, video, 'Artist', library=False)
                            for video in ('first', 'second', 'third')]
    _publish(store, 'one', (first, second))
    _publish(store, 'two', (third,))
    playlist = store.playlists.create_device_playlist('Playlist', [(first, None, None)], account_id=account)
    assert _flags(store, second) == (0, 0, 1)
    prior = store.playlists.device_playlist(playlist)
    pending = _pending(store)
    with pytest.raises(RuntimeError, match='abort'), store.conn.atomic():
        store.playlists.replace_device_playlist(playlist, [(None, third, None, None)])
        assert _flags(store, second) == (0, 0, 0)
        assert _flags(store, third) == (0, 0, 1)
        raise RuntimeError('abort')
    assert store.playlists.device_playlist(playlist) == prior
    assert _flags(store, second) == (0, 0, 1)
    assert _pending(store) == pending
    store.playlists.replace_device_playlist(playlist, [(None, third, None, None)])
    assert _flags(store, second) == (0, 0, 0)
    assert _flags(store, third) == (0, 0, 1)
    store.playlists.remove_playlist(playlist)
    assert _flags(store, third) == (0, 0, 0)


def test_saved_album_snapshots_clear_previous_albums_and_keep_other_owners(store):
    main = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', None, False)
    entries = [store.tracks.upsert_track(video, video, 'Artist', library=False) for video in ('one', 'two')]
    for browse, entry in zip(('one', 'two'), entries):
        _publish(store, browse, (entry,))
    store.collection.replace_saved_album_snapshots({main: [{'browse': 'one'}], other: [{'browse': 'one'}]})
    assert _flags(store, entries[0])[2] == 1
    store.collection.replace_saved_album_snapshots({main: [{'browse': 'two'}]})
    assert _flags(store, entries[0])[2] == 1
    assert _flags(store, entries[1])[2] == 1
    store.collection.replace_saved_album_snapshots({other: []})
    assert _flags(store, entries[0])[2] == 0
    assert _flags(store, entries[1])[2] == 1


def test_distinct_preparation_requests_are_bounded_to_the_affected_batch(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    entries = [store.tracks.upsert_track(video, video, 'Artist', library=False) for video in ('one', 'two', 'outside')]
    _publish(store, 'release', entries[:2])
    calls = []
    enqueue = content_work.enqueue
    def capture(conn, keys, **kwargs):
        keys = list(keys)
        calls.append(keys)
        return enqueue(conn, keys, **kwargs)
    monkeypatch.setattr(content_work, 'enqueue', capture)
    playlist = store.playlists.create_device_playlist('Playlist', [(entries[0], None, None)] * 20, account_id=account)
    expected = {store.tracks.catalog_subject(entry)['identity_key'] for entry in entries[:2]}
    assert calls == [sorted(expected)]
    assert len(_existing_members(store)) == 2
    store.playlists.remove_playlist(playlist)
    assert calls[-1] == sorted(expected)
    assert not _existing_members(store)
    calls.clear()
    unrelated = store.playlists.create_device_playlist('No album', [(entries[2], None, None)],
                                                       account_id=account, generated=True)
    store.playlists.remove_playlist(unrelated)
    assert calls == []


def test_listening_source_removal_retracts_flags_and_survives_rollback(store):
    account = store.accounts.upsert_account('main', None, True)
    entry = store.tracks.upsert_track('one', 'One', 'Artist', library=False)
    key = store.tracks.identity_key_for_video('one')
    store.history.import_listening_events(account, [(key, 'one', 86400)], source='takeout', source_timezone='UTC')
    assert _flags(store, entry) == (0, 1, 0)
    with pytest.raises(RuntimeError), store.conn.atomic():
        store.history.remove_listening_source('takeout', account)
        assert _flags(store, entry) == (0, 0, 0)
        raise RuntimeError()
    assert _flags(store, entry) == (0, 1, 0)
    store.history.remove_listening_source('takeout', account)
    assert _flags(store, entry) == (0, 0, 0)


def test_raw_writes_require_explicit_repository_publication(store):
    entry = store.tracks.upsert_track('one', 'One', 'Artist', library=False)
    with store.conn.atomic():
        store.conn.execute("UPDATE track_sources SET library_origin='test' WHERE id=?", (entry,))
        assert store.conn.execute('SELECT has_saved_source FROM recordings WHERE id=(SELECT recording_id '
                                 'FROM track_sources WHERE id=?)', (entry,)).fetchone()[0] == 0
        recording_library.refresh(store.conn, recording_library.affected(store.conn, entries=(entry, entry)))
        assert _flags(store, entry) == (1, 0, 0)


@pytest.mark.parametrize('resolver', ('recording_keys', 'catalog_admission', 'source_reassociation',
                                    'pending_capture', 'new_catalog_source'))
def test_resolving_generated_evidence_releases_its_previous_unresolved_subject(store, resolver):
    from yt_playlist.repos import listening_writes

    account = store.accounts.upsert_account('main', None, True)
    old = store.tracks.upsert_track('old', 'Old', 'Artist', library=False)
    target = store.tracks.upsert_track('target', 'Target', 'Artist', library=False)
    old_key = store.tracks.catalog_subject(old)['identity_key']
    target_recording = store.tracks.catalog_subject(target)['recording_id']
    with store.conn.atomic():
        listening_writes.calendar(store.conn, account, 'UTC')
        listening_writes.observe_day(store.conn, account, old_key, '2026-01-02', 'ytm_history', 'UTC', 1)
        event = store.conn.execute('''INSERT INTO play_events(account_id,raw_identity_key,unresolved_subject_key,
            video_id,played_at,is_generated,day) VALUES (?,?,?,?,?,1,?)''',
            (account, 'late alias', old_key, None if resolver in ('recording_keys', 'pending_capture') else
             'future' if resolver == 'new_catalog_source' else 'target',
             1767398400, '2026-01-02')).lastrowid
        listening_writes.add_source(store.conn, event, 'live')
        recording_library.refresh(store.conn, keys=(old_key,))
    assert _flags(store, old) == (0, 0, 0)
    if resolver in ('recording_keys', 'pending_capture'):
        store.recording_keys.add_alias('late alias', target_recording, 'test')
        if resolver == 'recording_keys':
            store.recording_keys.resolve_listening(target_recording)
        else:
            with store.conn.atomic():
                listening_writes.resolve_pending(store.conn, target_recording)
    elif resolver == 'catalog_admission':
        store.tracks.repository.reconcile_admission(target_recording, 'target', 2)
    elif resolver == 'new_catalog_source':
        from tests import catalog_write_support as catalog_writes
        with store.conn.atomic():
            target = catalog_writes.upsert(store.conn, 'future', 'Future', 'Artist')
    else:
        store.recording_associations.repository.assign_recording('target', target_recording, target_recording)
    assert _flags(store, old) == (0, 1, 0)
    assert _flags(store, target) == (0, 0, 0)
