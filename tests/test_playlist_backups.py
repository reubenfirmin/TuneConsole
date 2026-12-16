"""Deletion recovery must describe remote contents, never the last local sync."""
import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.conftest import FakeClient, _track
from yt_playlist.core import fao
from yt_playlist.core.worker_coordinator import WorkerCoordinator
from yt_playlist.library import executor, playlist_backups, playlist_commands, playlist_undo
from yt_playlist.library import generated_acquisition as playlist_generated
from yt_playlist.repos.base import GENERATED_GROUP


@pytest.fixture
def source(store, tmp_path, monkeypatch):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    monkeypatch.setattr(playlist_commands, "with_retry", lambda read: read())
    monkeypatch.setattr(playlist_backups, "with_retry", lambda read: read())
    iid = store.accounts.upsert_account("Main", None, True)
    pid = store.playlists.upsert_playlist(iid, "SOURCE", "Cached title", 1, "", 1)
    tid = store.tracks.upsert_track("one", "Cached song", "Artist", None, 200)
    store.playlists.set_playlist_tracks(pid, [tid])
    tracks = [_track("new", "Added remotely", "Artist", set_video_id="new-first"),
              _track("one", "Current title", "Artist", set_video_id="one"),
              _track("new", "Added remotely", "Artist", set_video_id="new-second")]
    client = FakeClient(tracks={"SOURCE": tracks, "KEEP": list(tracks)})
    return iid, pid, client, tracks


@pytest.mark.parametrize("operation", ["manual", "move", "duplicate", "gc"])
def test_every_deletion_path_backs_up_current_order_and_occurrences(store, source, tmp_path, operation):
    iid, pid, client, tracks = source
    if operation == "manual":
        playlist_commands.delete_playlist(store, pid, client, 1000000)
    elif operation == "gc":
        store.playlists.set_playlist_group("SOURCE", GENERATED_GROUP)
        store.playlists.mark_generated_playlist('SOURCE')
        assert playlist_generated.gc_generated_playlists(store, {iid: client}, 1000000, grace_days=1)
    elif operation == "move":
        # A move knows the two songs locally, but its cached order lacks the remote repeat.
        new = store.tracks.upsert_track("new", "Added remotely", "Artist", None, 200)
        one = store.tracks.upsert_track("one", "Cached song", "Artist", None, 200)
        store.playlists.set_playlist_tracks(pid, [one, new])
        target = store.accounts.upsert_account("Other", None, False)
        destination = FakeClient(catalog=client._catalog)
        result = playlist_commands.copy_or_move_playlist(store, pid, target, client, destination,
                                                1000000, delete_source=True)
        assert result["deleted"]
    else:
        keep = store.playlists.upsert_playlist(iid, "KEEP", "Kept", 3, "", 1)
        aid = executor.store_plan(store, executor.MergePlan(pid, keep, [], []),
                                  "delete", "SOURCE", 1)
        executor.execute_planned(store, aid, {iid: client}, 1000000)
    owner, = store.conn.execute('SELECT owner_id AS id,playlist_id,playlist_account_id,playlist_provider_id,file_status '
                               "FROM collection_file_writes WHERE kind='playlist-backup' AND playlist_provider_id='SOURCE'").fetchall()
    backup = tmp_path / 'backups' / (owner['id'] + '.json')
    assert tuple(owner) == (backup.stem, pid, iid, 'SOURCE', 'ready')
    from yt_playlist.core import fao
    saved = json.loads(fao.read(backup).bytes.decode())
    assert [t["video_id"] for t in saved["tracks"]] == ["new", "one", "new"]
    assert [t["set_video_id"] for t in saved["tracks"]] == ["new-first", "one", "new-second"]
    assert [t["position"] for t in saved["tracks"]] == [0, 1, 2]
    assert [t["remote"] for t in saved["tracks"]] == tracks
    assert saved["identity_id"] == iid
    assert "SOURCE" in client.deleted
    assert store.playlists.get_playlist(pid) is None


def test_local_first_merge_backs_up_saved_order_without_remote_read(store, source, tmp_path, monkeypatch):
    from yt_playlist.core import fao
    from yt_playlist.controllers.youtube.playlist_deletion import queued_playlist_deletions, run_playlist_delete

    iid, pid, client, _ = source
    new = store.tracks.upsert_track("new", "Added", "Artist", None, 200)
    one = store.tracks.upsert_track("one", "Cached song", "Artist", None, 200)
    store.playlists.set_playlist_tracks(pid, [new, one, new])
    keep = store.playlists.upsert_playlist(iid, "KEEP", "Kept", 1, "", 1)
    store.playlists.set_playlist_tracks(keep, [one])
    original_get = client.get_playlist
    monkeypatch.setattr(client, "get_playlist", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no remote read")))
    executor.apply_result(store, {iid: client}, [keep, pid], ["new", "one"], keep, 1000000)
    assert store.playlists.get_playlist(pid) is None
    owner, = store.conn.execute('SELECT owner_id AS id,playlist_id,playlist_account_id,playlist_provider_id,file_status '
                               "FROM collection_file_writes WHERE kind='playlist-backup' AND playlist_provider_id='SOURCE'").fetchall()
    backup = tmp_path / 'backups' / (owner['id'] + '.json')
    assert tuple(owner) == (backup.stem, pid, iid, 'SOURCE', 'ready')
    saved = json.loads(fao.read(backup).bytes.decode())
    assert [t["video_id"] for t in saved["tracks"]] == ["new", "one", "new"]
    assert [t["position"] for t in saved["tracks"]] == [0, 1, 2]
    assert saved["identity_id"] == iid
    monkeypatch.setattr(client, "get_playlist", original_get)
    pending = queued_playlist_deletions(store)
    assert len(pending) == 1
    run_playlist_delete(store, pending[0], {iid: client}, 1000001)
    assert "SOURCE" in client.deleted


def test_undo_uses_the_remote_snapshot_including_unseen_additions(store, source):
    iid, pid, client, _ = source
    playlist_commands.delete_playlist(store, pid, client, 2)
    action, = store.actions.get_actions()
    playlist_undo.undo_action(store, action.id, {iid: client}, 3)
    assert client.added[-1] == ("PL_NEW_0", ["new", "one", "new"])
    assert [t["videoId"] for t in client._tracks["PL_NEW_0"]] == ["new", "one", "new"]


@pytest.mark.parametrize("detail", [
    {}, {"tracks": None}, {"tracks": [], "trackCount": 3},
    {"tracks": [], "continuation": "next"}, {"tracks": [], "continuations": ["next"]},
    {"tracks": [], "status": "STATUS_FAILED"}, {"tracks": [], "error": "denied"},
    {"tracks": [{"title": "Unavailable"}]}, {"tracks": [{"videoId": 123}]},
])
def test_incomplete_remote_read_preserves_playlist_and_publishes_nothing(
        store, source, tmp_path, monkeypatch, detail):
    _, pid, client, _ = source
    monkeypatch.setattr(client, "get_playlist", lambda *a, **kw: detail)
    with pytest.raises(ValueError):
        playlist_commands.delete_playlist(store, pid, client, 2)
    assert not client.deleted
    assert store.playlists.get_playlist(pid) is not None
    assert store.actions.get_actions() == []
    assert not list(tmp_path.glob("backups/*"))


@pytest.mark.parametrize("failure", ["fetch", "write", "publish", "status", "fsync", "file_fsync",
                                     pytest.param("directory_fsync", marks=pytest.mark.skipif(
                                         os.name == "nt", reason="POSIX directory durability"))])
def test_failed_backup_does_not_delete_or_overwrite_prior_recovery(
        store, source, tmp_path, monkeypatch, failure):
    _, pid, client, _ = source
    prior = Path(playlist_backups.backup_playlist(store, pid, 2, client))
    saved = prior.read_bytes()
    boundary_reached = []

    def fail(*args, **kwargs):
        raise OSError("Backup unavailable")

    if failure == "fetch":
        monkeypatch.setattr(client, "get_playlist", fail)
    elif failure == "write":
        from yt_playlist.core import playlist_backup_files
        monkeypatch.setattr(playlist_backup_files.json, "dumps", fail)
    elif failure == "publish":
        monkeypatch.setattr(fao.os, "replace", fail)
    elif failure == "status":
        monkeypatch.setattr(store.playlist_backups.repository, 'complete', fail)
    elif failure == "fsync":
        monkeypatch.setattr(fao.os, "fsync", fail)
    else:
        fsync = fao.os.fsync

        def fail_at_boundary(fd):
            info = os.fstat(fd)
            if failure == "file_fsync" and stat.S_ISREG(info.st_mode):
                boundary_reached.append(failure)
                fail()
            if (failure == "directory_fsync" and stat.S_ISDIR(info.st_mode)
                    and os.path.samestat(info, prior.parent.stat())
                    and len(list(prior.parent.glob("*.json"))) == 2):
                boundary_reached.append(failure)
                fail()
            return fsync(fd)

        monkeypatch.setattr(fao.os, "fsync", fail_at_boundary)
    with pytest.raises(OSError, match="Backup unavailable"):
        playlist_commands.delete_playlist(store, pid, client, 2)
    if failure in {"file_fsync", "directory_fsync"}:
        assert boundary_reached == [failure]
    assert prior.read_bytes() == saved
    retained = set(prior.parent.iterdir())
    if failure in {"directory_fsync", "status"}:
        # The atomic rename completed, but its directory entry is not yet durable.
        assert len(retained - {prior, prior.parent / ".fao.lock"}) == 1
        assert len(list(prior.parent.glob("*.json"))) == 2
    else:
        assert retained == {prior, prior.parent / ".fao.lock"}
    assert not list(prior.parent.glob(".fao-pending-*"))
    assert not client.deleted
    assert store.playlists.get_playlist(pid) is not None
    assert store.actions.get_actions() == []
    statuses = [row[0] for row in store.conn.execute("SELECT file_status FROM collection_file_writes WHERE kind='playlist-backup'")]
    assert statuses.count('ready') == 1
    assert statuses.count('pending') == (0 if failure in {'fetch', 'write'} else 1)
    if failure in {"file_fsync", "directory_fsync"}:
        monkeypatch.setattr(fao.os, "fsync", fsync)
        playlist_commands.delete_playlist(store, pid, client, 3)
        assert client.deleted == ["SOURCE"]
        assert store.actions.get_actions()[0].status == "executed"
        assert prior.read_bytes() == saved


def test_merge_gate_and_backup_use_the_same_source_snapshot(store, source, monkeypatch):
    iid, pid, client, tracks = source
    keep = store.playlists.upsert_playlist(iid, "KEEP", "Kept", 3, "", 1)
    reads = []
    get = client.get_playlist

    def read(playlist, limit=None):
        if playlist in client.deleted:
            return get(playlist, limit)  # deletion confirmation is a separate absence read
        if playlist == "SOURCE":
            reads.append(playlist)
            if len(reads) > 1:
                return {"tracks": [*tracks, _track("later", "Changed again", "Artist")]}
        return get(playlist, limit)

    monkeypatch.setattr(client, "get_playlist", read)
    aid = executor.store_plan(store, executor.MergePlan(pid, keep, [], []), "delete", "SOURCE", 1)
    executor.execute_planned(store, aid, {iid: client}, 2)
    assert reads == ["SOURCE"]
    from yt_playlist.core import fao
    payload = json.loads(fao.read(Path(json.loads(store.actions.get_action(aid).undo_json)['backup'])).bytes.decode())
    assert [t["video_id"] for t in payload["tracks"]] == ["new", "one", "new"]


@pytest.mark.parametrize('failure', [None, 'file', 'completion'])
def test_worker_backup_prepares_with_reader_and_returns_only_after_writer_receipt(
        file_backed_store, tmp_path, monkeypatch, failure):
    store = file_backed_store
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    account = store.accounts.upsert_account('Main', None, True)
    playlist = store.playlists.upsert_playlist(account, 'SOURCE', 'Cached title', 1, '', 1)
    tracks = [_track('new', 'Current title', 'Artist', set_video_id='first'),
              _track('new', 'Current title', 'Artist', set_video_id='second')]
    client = FakeClient(tracks={'SOURCE': tracks})
    files, repository = store.playlist_backups.files, store.playlist_backups.repository
    phases = []

    def phase(name, query_only):
        assert store.conn.execute('PRAGMA query_only').fetchone()[0] == query_only
        phases.append(name)

    get_playlist, describe = client.get_playlist, files.describe
    reserve, complete, write_reserved = repository.reserve, repository.complete, files.write_reserved

    def fetch(*args, **kwargs):
        phase('provider', 1)
        return get_playlist(*args, **kwargs)

    def prepare(payload):
        phase('prepare', 1)
        return describe(payload)

    def reserved(payload, integrity):
        phase('reserve', 0)
        return reserve(payload, integrity)

    @contextmanager
    def write(identity, payload, *, expected):
        phase('file', 1)
        if failure == 'file':
            raise OSError('capture interrupted')
        with write_reserved(identity, payload, expected=expected) as reference:
            yield reference
        phase('released', 1)

    def completed(identity, reference):
        phase('completion', 0)
        if failure == 'completion':
            raise OSError('capture interrupted')
        return complete(identity, reference)

    monkeypatch.setattr(client, 'get_playlist', fetch)
    monkeypatch.setattr(files, 'describe', prepare)
    monkeypatch.setattr(files, 'write_reserved', write)
    monkeypatch.setattr(repository, 'reserve', reserved)
    monkeypatch.setattr(repository, 'complete', completed)
    coordinator = WorkerCoordinator(store)
    capture = coordinator.submit(lambda: playlist_backups.backup_playlist(store, playlist, 2, client))
    try:
        if failure:
            with pytest.raises(OSError, match='capture interrupted'):
                capture.result(10)
        else:
            filename = capture.result(10)
            payload = json.loads(fao.read(Path(filename)).bytes)
            assert [entry['video_id'] for entry in payload['tracks']] == ['new', 'new']
            assert [entry['set_video_id'] for entry in payload['tracks']] == ['first', 'second']
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)

    assert phases == ['provider', 'prepare', 'reserve', 'file'] + (
        [] if failure == 'file' else ['completion'] + ([] if failure else ['released']))
    row, = store.conn.execute("SELECT file_status FROM collection_file_writes WHERE kind='playlist-backup'")
    assert row['file_status'] == ('pending' if failure else 'ready')
    assert store.playlists.get_playlist(playlist) is not None
    assert client.deleted == []
