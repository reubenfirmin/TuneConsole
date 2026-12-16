"""Tests for #2239: 7-day undo history and recovery artifact retention."""
import fcntl
import json
import os
from yt_playlist.core import sqlite as sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import FakeClient, _track
from tests.file_custody_support import expire_file
from tests.web_support import make_client
from yt_playlist.core import paths
from yt_playlist.core.action_policy import UNDO_RETENTION_SECONDS
from yt_playlist.core.playlist_backup_files import PlaylistBackupFiles
from yt_playlist.library import playlist_backups, playlist_commands, playlist_undo
from yt_playlist.library.action_claim import claim_action
from yt_playlist.repos import recording_relationships
from yt_playlist.util.action_kinds import COPY_PLAYLIST


DAY = 86400
BASE_NOW = 1_750_000_000.0


def test_action_history_repository_allows_settled_and_blocks_live_actions(store):
    active_id = store.actions.record_action(COPY_PLAYLIST, '{}', '{}', 'pending', '{}', BASE_NOW)
    with pytest.raises(ValueError, match='Action history is retained'):
        store.actions.delete_action(active_id)

    settled_id = store.actions.record_action(COPY_PLAYLIST, '{}', '{}', 'executed', '{}', BASE_NOW)
    store.actions.delete_action(settled_id)
    assert store.actions.get_action(settled_id) is None
    assert store.actions.get_action(active_id) is not None


def test_recording_relationship_revisions_trim_after_seven_days_and_guard_undo(store):
    store.tracks.upsert_track('vid-old', 'Old Song', 'Artist', None, None, 1)
    store.tracks.upsert_track('vid-new', 'New Song', 'Artist', None, None, 1)
    store.tracks.upsert_track('vid-other', 'Other Song', 'Artist', None, None, 1)

    t0 = BASE_NOW
    # Build a multi-revision chain on vid-old that ages past 7 days.
    store.tracks.edit_recording_relationships(
        'vid-old', 'link', now=t0, kind='cover_of', other_video='vid-other')
    rel_old = store.tracks.recording_relationships('vid-old')['relationships'][0]['id']
    store.tracks.edit_recording_relationships(
        'vid-old', 'unlink', now=t0 + 60, relationship=rel_old)
    old_batches = store.tracks.recording_relationships('vid-old', now=t0 + 120)['undo_batches']
    assert len(old_batches) == 1

    # Build a recent user edit chain on vid-new within 7 days of t_after.
    t_after = t0 + UNDO_RETENTION_SECONDS + 3600
    t_recent = t_after - DAY
    store.tracks.edit_recording_relationships(
        'vid-new', 'link', now=t_recent, kind='cover_of', other_video='vid-other')
    rel_new = store.tracks.recording_relationships('vid-new')['relationships'][0]['id']
    store.tracks.edit_recording_relationships(
        'vid-new', 'unlink', now=t_recent + 60, relationship=rel_new)

    # Before pruning, expired batch is already hidden from detail(now=...) and rejected by undo().
    assert store.tracks.recording_relationships('vid-old', now=t_after)['undo_batches'] == []
    with pytest.raises(ValueError, match='no longer be undone'):
        store.tracks.edit_recording_relationships(
            'vid-old', 'undo', now=t_after, batch=old_batches[0])

    # Run retention: expired superseded rows on vid-old are pruned; recent chain on vid-new stays intact.
    progress = store.retention.maintain_undo_history(t_after)
    assert progress['relationships'] >= 1
    assert store.conn.execute('PRAGMA foreign_key_check(recording_relationships)').fetchall() == []

    old_rec = recording_relationships.recording_for_video(store.conn, 'vid-old')
    old_rows = store.conn.execute(
        'SELECT id, status, previous_id FROM recording_relationships WHERE recording_id=?',
        (old_rec,)).fetchall()
    # Only current leaf rows remain for vid-old, all relinked to previous_id=NULL.
    assert old_rows and all(row['previous_id'] is None for row in old_rows)

    # Recent batch on vid-new is still listed and undoable back to accepted!
    new_detail = store.tracks.recording_relationships('vid-new', now=t_after)
    assert len(new_detail['undo_batches']) == 1
    store.tracks.edit_recording_relationships(
        'vid-new', 'undo', now=t_after, batch=new_detail['undo_batches'][0])
    restored = [r for r in store.tracks.recording_relationships('vid-new')['relationships']
                if r['kind'] == 'cover_of']
    assert restored and restored[0]['status'] == 'accepted'


def test_playlist_edit_undo_clears_after_seven_days_and_keeps_recent(store):
    t0 = BASE_NOW
    t_after = t0 + UNDO_RETENTION_SECONDS + 3600
    src = store.tracks.upsert_track('v1', 'Track', 'Artist', None, None, 1)
    rec = store.tracks.recording_for_source('v1')

    old_pl = store.playlists.create_device_playlist('Old List', [(src, rec, 'r1')], now=t0)
    rev_old = store.playlists.device_playlist(old_pl)['content_hash']
    store.playlists.edit_device_playlist(old_pl, rev_old, 'settings', title='Old Renamed', now=t0)

    new_pl = store.playlists.create_device_playlist('New List', [(src, rec, 'r2')], now=t_after - DAY)
    rev_new = store.playlists.device_playlist(new_pl)['content_hash']
    store.playlists.edit_device_playlist(new_pl, rev_new, 'settings', title='New Renamed', now=t_after - DAY)

    # Calling undo directly on an expired snapshot clears it without reverting the rename.
    rev_old2 = store.playlists.device_playlist(old_pl)['content_hash']
    assert store.playlists.edit_device_playlist(old_pl, rev_old2, 'undo', now=t_after) is True
    assert store.playlists.get_playlist(old_pl).title == 'Old Renamed'
    assert not store.playlists.device_playlist(old_pl)['can_undo']

    # Re-create an expired edit_undo snapshot to verify retention clears it automatically.
    store.playlists.edit_device_playlist(old_pl, rev_old2, 'settings', title='Old Renamed 2', now=t0)
    assert store.playlists.device_playlist(old_pl)['can_undo']

    progress = store.retention.maintain_undo_history(t_after)
    assert progress['edit_undo'] == 1
    assert not store.playlists.device_playlist(old_pl)['can_undo']
    assert store.playlists.device_playlist(new_pl)['can_undo']


def test_actions_backups_collections_and_undo_locks_trim_after_seven_days(store, monkeypatch, tmp_path):
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path / 'app-home'))
    t0 = BASE_NOW
    t_after = t0 + UNDO_RETENTION_SECONDS + 3600

    iid = store.accounts.upsert_account('main', None, True)
    t1 = store.tracks.upsert_track('v1', 'Song 1', 'Artist', None, None, 1)
    client = FakeClient(
        tracks={
            'PL_OLD': [_track('v1', 'Song 1', 'Artist')],
            'PL_UNDONE': [_track('v1', 'Song 1', 'Artist')],
            'PL_NEW': [_track('v1', 'Song 1', 'Artist')],
            'PL_LIVE': [_track('v1', 'Song 1', 'Artist')],
        },
        catalog={'v1': _track('v1', 'Song 1', 'Artist')},
    )

    # 1. Expired executed delete_playlist action (with backup + lock file).
    pid_old = store.playlists.upsert_playlist(iid, 'PL_OLD', 'Old Deleted', 1, 'h1', t0)
    store.playlists.set_playlist_tracks(pid_old, [t1])
    playlist_commands.delete_playlist(store, pid_old, client, t0)
    old_action = store.actions.get_actions()[0]
    old_retained_path = Path(json.loads(old_action.undo_json)['backup'])
    old_capture_path = Path(store.actions.repository.backups(old_action.id)[0]['filename'])
    assert old_capture_path.is_file() and old_retained_path.is_file()
    with claim_action(store, old_action.id):
        pass
    old_lock = paths.data_dir() / 'undo-locks' / f'{store.actions.undo_lock_key(old_action.id)}.lock'
    assert old_lock.is_file()

    # 2. Expired undone + undo action pair (tests undo_of_action_id leaf-first pruning).
    pid_undone = store.playlists.upsert_playlist(iid, 'PL_UNDONE', 'Undone List', 1, 'h2', t0)
    store.playlists.set_playlist_tracks(pid_undone, [t1])
    playlist_commands.delete_playlist(store, pid_undone, client, t0)
    undone_action = store.actions.get_actions()[0]
    playlist_undo.undo_action(store, undone_action.id, {iid: client}, t0 + 10)
    undo_record = next(a for a in store.actions.get_actions() if a.kind == 'undo')

    # 3. Recent executed delete_playlist action (< 7 days) — must stay intact!
    t_recent = t_after - DAY
    pid_new = store.playlists.upsert_playlist(iid, 'PL_NEW', 'Recent Deleted', 1, 'h3', t_recent)
    store.playlists.set_playlist_tracks(pid_new, [t1])
    playlist_commands.delete_playlist(store, pid_new, client, t_recent)
    recent_action = store.actions.get_actions()[0]
    recent_retained_path = Path(json.loads(recent_action.undo_json)['backup'])
    recent_capture_path = Path(store.actions.repository.backups(recent_action.id)[0]['filename'])
    with claim_action(store, recent_action.id):
        pass
    recent_lock = paths.data_dir() / 'undo-locks' / f'{store.actions.undo_lock_key(recent_action.id)}.lock'

    # 4. Old active/unresolved action (delete_pending > 7 days) — must NOT be pruned!
    pid_live = store.playlists.upsert_playlist(iid, 'PL_LIVE', 'Live Pending', 1, 'h4', t0)
    store.playlists.set_playlist_tracks(pid_live, [t1])
    live_backup_path = playlist_backups.backup_playlist(store, pid_live, t0, client)
    live_action_id = store.actions.record_action(
        'delete_playlist',
        json.dumps({'title': 'Live Pending', 'source_ytm': 'PL_LIVE'}),
        '{}',
        'delete_pending',
        json.dumps({'deletions': [{'identity': iid, 'ytm': 'PL_LIVE', 'backup': live_backup_path, 'phase': 'uncertain'}]}),
        t0,
    )
    with claim_action(store, live_action_id):
        pass
    live_lock = paths.data_dir() / 'undo-locks' / f'{store.actions.undo_lock_key(live_action_id)}.lock'

    # 5. Unrelated file in backups/ and a stale unowned lock vs an actively held lock.
    unrelated_backup = paths.backups_dir() / 'phantom_history_purge_1_1.jsonl'
    unrelated_backup.write_text('{}\n')
    stale_lock = paths.data_dir() / 'undo-locks' / ('a' * 64 + '.lock')
    stale_lock.write_bytes(b'')
    os.utime(stale_lock, (t0, t0))
    held_lock = paths.data_dir() / 'undo-locks' / ('b' * 64 + '.lock')
    held_lock.write_bytes(b'')
    os.utime(held_lock, (t0, t0))

    # Before retention runs, UI and claim_undo already enforce the 7-day window on executed actions.
    with make_client(store, lambda: {iid: client}, now=t_after) as http:
        html = http.get('/actions').text
        assert 'Review playlist changes, newest first. Completed actions and Undo history are kept for 7 days.' in html
        assert f'action="/undo/{old_action.id}"' not in html
        assert f'action="/undo/{recent_action.id}"' in html
        with pytest.raises(ValueError, match='undo window has expired'):
            store.actions.claim_undo(old_action.id, t_after)

    # Hold OS flock on held_lock while retention runs so it must be skipped safely.
    with held_lock.open('r+b') as held_stream:
        fcntl.flock(held_stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        progress = store.retention.maintain_undo_history(t_after)

    assert progress['actions'] == 3  # old_action, undone_action, undo_record
    assert progress['playlist_backups'] >= 2
    assert progress['undo_locks'] >= 2

    # Expired actions, their capture backups, receipts, and lock files are gone.
    assert store.actions.get_action(old_action.id) is None
    assert store.actions.get_action(undone_action.id) is None
    assert store.actions.get_action(undo_record.id) is None
    assert not old_capture_path.exists()
    assert not old_lock.exists()
    assert not stale_lock.exists()

    # Recent action, live delete_pending action, their backups/locks, held lock, and unrelated backup survive.
    assert store.actions.get_action(recent_action.id) is not None
    assert recent_capture_path.is_file() and recent_retained_path.is_file()
    assert recent_lock.is_file()
    assert store.actions.get_action(live_action_id) is not None
    assert Path(live_backup_path).is_file()
    assert live_lock.is_file()
    assert held_lock.is_file()
    assert unrelated_backup.is_file()

    # CollectionRetention reclaims the unreferenced action/backup files from state.db.collections.
    collections_root = Path(store.retention.collections.root)
    for path in collections_root.rglob('*.json'):
        expire_file(path)
    reclaimed = 0
    for _ in range(100):
        reclaimed += store.retention.maintain_collection_recovery()
        if not store.retention.collection_recovery_pending():
            break
    assert reclaimed >= 3
    assert not old_retained_path.exists()
    assert recent_retained_path.is_file()


def test_recent_undo_action_keeps_older_original_action_until_undo_expires(store):
    t0 = BASE_NOW
    iid = store.accounts.upsert_account('main', None, True)
    t1 = store.tracks.upsert_track('v1', 'Song', 'Artist', None, None, 1)
    client = FakeClient(
        tracks={'PL1': [_track('v1', 'Song', 'Artist')]},
        catalog={'v1': _track('v1', 'Song', 'Artist')},
    )
    pid = store.playlists.upsert_playlist(iid, 'PL1', 'Original', 1, 'h', t0)
    store.playlists.set_playlist_tracks(pid, [t1])
    playlist_commands.delete_playlist(store, pid, client, t0)
    original_id = store.actions.get_actions()[0].id
    # Undone on day 6; at day 9 original is >7d old, but undo record is only 3d old.
    playlist_undo.undo_action(store, original_id, {iid: client}, t0 + 6 * DAY)
    undo_id = next(a.id for a in store.actions.get_actions() if a.kind == 'undo')

    store.retention.maintain_undo_history(t0 + 9 * DAY)
    assert store.actions.get_action(undo_id) is not None
    assert store.actions.get_action(original_id) is not None

    # Once day 14 arrives, both undo record and original action expire together.
    store.retention.maintain_undo_history(t0 + 14 * DAY)
    assert store.actions.get_action(undo_id) is None
    assert store.actions.get_action(original_id) is None


def test_retention_service_dispatches_undo_history_step(store):
    import logging
    from yt_playlist.rec.retention_maintenance import Retention

    src = store.tracks.upsert_track('v1', 'Song', 'Artist', None, None, 1)
    rec = store.tracks.recording_for_source('v1')
    pl = store.playlists.create_device_playlist('List', [(src, rec, 'r1')], now=BASE_NOW)
    rev = store.playlists.device_playlist(pl)['content_hash']
    store.playlists.edit_device_playlist(pl, rev, 'settings', title='Renamed', now=BASE_NOW)

    t_after = BASE_NOW + UNDO_RETENTION_SECONDS + 3600
    dispatched = []

    def execute(name, target, *args, **kwargs):
        dispatched.append(name)
        if name != 'undo history retirement':
            return SimpleNamespace(pending=False) if name == 'Vibe prediction accuracy' else {'pending': False}
        return target(*args, **kwargs)

    retention = Retention(store, lambda: t_after, logging.getLogger(__name__),
                          execute=execute, monotonic=lambda: 100.0)
    retention.run()
    assert 'undo history retirement' in dispatched
    assert retention.progress['undo history retirement'].result['edit_undo'] == 1
    assert not store.playlists.device_playlist(pl)['can_undo']
