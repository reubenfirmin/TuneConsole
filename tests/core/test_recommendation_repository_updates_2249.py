"""Complete repository batches replace row-level recommendation notifications."""
from contextlib import closing
from dataclasses import replace

import pytest

from tests.genre_catalog_support import bound_catalog
from tests.core.predecessor_catalog import seed_entry
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap
from yt_playlist.core.migrations import remove_recommendation_input_triggers as upgrade
from yt_playlist.repos import album_tracklists, content_work, worker_settings
from yt_playlist.repos.content_preparation_state import REFRESH_REVISION


def revision(store):
    return worker_settings.number(store.conn, REFRESH_REVISION)


def subjects(store):
    account = store.accounts.upsert_account('main', None, True)
    entries = [store.tracks.upsert_track(f'video{i}', f'Song {i}', 'Artist') for i in range(3)]
    rows = [store.tracks.catalog_subject(entry) for entry in entries]
    return account, entries, rows


def test_upgrade_preserves_rows_flags_requests_and_history_and_rolls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(regular, 'CHANGES', regular.CHANGES[:309])
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'upgrade308.db')
    with closing(store.conn) as conn:
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1.)
        with monkeypatch.context() as old:
            old.setattr(regular, 'CHANGES', regular.CHANGES[:308])
            migrate(conn)
            store.init_schema()
        account = store.accounts.upsert_account('main', None, True)
        entries = [seed_entry(conn, f'video{i}', f'Song {i}', 'Artist') for i in range(3)]
        recording, key = conn.execute('SELECT r.id,r.identity_key FROM recordings r JOIN track_sources s '
                                     'ON s.recording_id=r.id WHERE s.id=?', (entries[0],)).fetchone()
        with conn.atomic():
            conn.execute('INSERT INTO play_events(account_id,raw_identity_key,recording_id,video_id,played_at,day,sources) '
                         "VALUES (?,?,?,'video0',1700000000,'2023-11-14','[\"takeout\"]')",
                         (account, key, recording))
        playlist = store.playlists.create_device_playlist('Saved', [(entries[0], None, None)], account_id=account)
        before = {table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table}')]
                  for table in ('recordings', 'play_events', 'playlist_items', 'settings', 'schema_changes')}
        pending = [tuple(row) for row in conn.execute(content_work.PAGE, (10000,))]
        triggers = dict(conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'"))
        change = regular.CHANGES[-1]

        def interrupted(connection, context):
            change.apply(connection, context)
            raise RuntimeError('interrupted trigger removal')

        with monkeypatch.context() as failure:
            failure.setattr(regular, 'CHANGES', (*regular.CHANGES[:-1], replace(change, apply=interrupted)))
            with pytest.raises(RuntimeError, match='interrupted trigger removal'):
                migrate(conn)
        assert dict(conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'")) == triggers
        migrate(conn)
        assert set(triggers) - {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")} == set(upgrade.NAMES)
        for table, values in before.items():
            after = [tuple(row) for row in conn.execute(f'SELECT * FROM {table}')]
            assert (after[:-1] if table == 'schema_changes' else after) == values
        assert [tuple(row) for row in conn.execute(content_work.PAGE, (10000,))] == pending
        assert store.playlists.get_playlist_track_ids(playlist) == [entries[0]]
        migrate(conn)
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def test_history_import_signals_once_per_committed_batch_and_source_removal_once(store):
    account, _entries, rows = subjects(store)
    before = revision(store)
    store.history.import_listening_events(account,
        [(rows[i % 3]['identity_key'], None, 1700000000 + i * 86400) for i in range(200)],
        source='takeout', source_timezone='UTC')
    assert revision(store) == before + 2  # Two existing 128-row ingestion batches.
    before = revision(store)
    store.history.remove_listening_source('takeout', account)
    assert revision(store) == before + 1
    assert not store.conn.execute('SELECT 1 FROM play_events WHERE account_id=?', (account,)).fetchone()


def test_coarse_listening_and_rollback_publish_one_request(store):
    account, _entries, rows = subjects(store)
    row = rows[0]
    observations = [(row['identity_key'], row['identity_key'], row['recording_id'],
                     f'2026-11-{i % 28 + 1:02d}', f'2026-11-{i % 28 + 1:02d}', 'independent') for i in range(100)]
    before = revision(store)
    store.history.repository.record_days(account, 1., observations, 'UTC')
    assert revision(store) == before + 1
    with pytest.raises(RuntimeError, match='abort'), store.conn.atomic():
        store.history.repository.reset_play_history(account)
        assert revision(store) == before + 2
        raise RuntimeError('abort')
    assert revision(store) == before + 1
    assert store.conn.execute('SELECT count(*) FROM listening_observations').fetchone()[0] == 28


@pytest.mark.parametrize('generated', [False, True])
def test_playlist_replacement_signals_once_and_generated_items_never_signal(store, generated):
    account, entries, _rows = subjects(store)
    playlist = store.playlists.create_device_playlist('Playlist', [(entries[0], None, None)],
                                                     account_id=account, generated=generated)
    before = revision(store)
    store.playlists.set_playlist_tracks(playlist, entries * 40)
    assert revision(store) == before + (0 if generated else 1)
    assert store.playlists.get_playlist_track_ids(playlist) == entries * 40
    before = revision(store)
    with pytest.raises(RuntimeError, match='abort'), store.conn.atomic():
        store.playlists.set_playlist_tracks(playlist, [])
        assert revision(store) == before + (0 if generated else 1)
        raise RuntimeError('abort')
    assert revision(store) == before
    assert store.playlists.get_playlist_track_ids(playlist) == entries * 40


def test_partial_album_observations_and_cleanup_publish_without_library_membership(store):
    _account, entries, _rows = subjects(store)
    album = store.collection.repository.ensure_album_identity('partial-release')
    before = revision(store)
    with store.conn.atomic():
        identity = album_tracklists.cache(store.conn, album, 'partial-release', [],
            entries=[{'entry_id': entry} for entry in entries], complete=False)
    assert revision(store) == before + 1
    assert store.conn.execute('SELECT current_tracklist_id FROM albums WHERE id=?', (album,)).fetchone()[0] is None
    before = revision(store)
    with store.conn.atomic():
        store.collection.repository.delete_tracklists([identity])
    assert revision(store) == before + 1
    assert not store.conn.execute('SELECT 1 FROM album_track_occurrences WHERE tracklist_id=?', (identity,)).fetchone()


def test_saved_album_snapshot_notifies_once_for_the_whole_replacement(store):
    account, _entries, _rows = subjects(store)
    albums = [{'browse': f'album{i}'} for i in range(20)]
    for album in albums:
        store.collection.repository.ensure_album_identity(album['browse'])
    before = revision(store)
    store.collection.replace_saved_album_snapshots({account: albums})
    assert revision(store) == before + 1
    assert len(store.collection.get_saved_albums(account_id=account)) == 20
    before = revision(store)
    store.collection.replace_saved_album_snapshots({account: []})
    assert revision(store) == before + 1
    assert store.collection.get_saved_albums(account_id=account) == []


def test_late_listening_resolution_publishes_the_whole_reassociation(store):
    account, _entries, rows = subjects(store)
    store.history.import_listening_events(account, [('late alias', None, 1700000000)],
                                          source_timezone='UTC')
    target = rows[0]['recording_id']
    store.recording_keys.add_alias('late alias', target, 'test')
    before = revision(store)
    store.recording_keys.resolve_listening(target)
    assert revision(store) == before + 1
    event = store.conn.execute('SELECT recording_id,unresolved_subject_key FROM play_events').fetchone()
    assert tuple(event) == (target, None)
    assert store.conn.execute('SELECT has_eligible_listen FROM recordings WHERE id=?', (target,)).fetchone()[0] == 1


def test_remote_playlist_projection_publishes_once(store):
    account, entries, _rows = subjects(store)
    playlist = store.playlists.create_device_playlist('Remote', [(entries[0], None, None)], account_id=account)
    state = store.youtube.mirror_state(playlist)
    before = revision(store)
    assert store.youtube.repository.import_remote_projection(playlist, state['local_revision'],
        state['mirror_baseline'], [{'video_id': 'video1'}], title='Remote edit',
        replace_projected_ids={store.playlists.device_playlist(playlist)['entries'][0]['id']})
    assert revision(store) == before + 1
    assert store.playlists.get_playlist_track_ids(playlist) == [entries[1]]


def test_completed_fit_acknowledges_only_the_captured_batch(store):
    account, _entries, rows = subjects(store)
    store.history.import_listening_events(account, [(rows[0]['identity_key'], None, 1700000000)],
                                          source_timezone='UTC')
    captured = store.rec_refresh.revision()
    store.history.import_listening_events(account, [(rows[1]['identity_key'], None, 1700100000)])
    latest = store.rec_refresh.revision()
    store.rec_refresh.complete_fit(captured)
    assert store.rec_refresh.revision() == latest
    assert store.rec_refresh.pending_count() == 1
    store.rec_refresh.complete_fit(latest)
    assert store.rec_refresh.revision() is None
