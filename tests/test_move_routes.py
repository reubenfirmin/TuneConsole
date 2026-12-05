"""Cross-identity playlist copy and move route responses."""
import json
from pathlib import Path

import pytest

from tests.conftest import FakeClient, _track
from tests.web_support import _client


def _two_identity_move(store):
    i1 = store.accounts.upsert_account("Main", None, True)
    i2 = store.accounts.upsert_account("Alt", None, False)
    pid = store.playlists.upsert_playlist(i1, "PL1", "Mix", 1, "h", 1.0)
    t = store.tracks.upsert_track("v1", "S", "X", None, None, 1)
    store.playlists.set_playlist_tracks(pid, [t])
    return i1, i2, pid


def test_move_run_copy_returns_row_with_message(store):
    from yt_playlist.util.action_kinds import MOVE_IDENTITY

    i1, i2, pid = _two_identity_move(store)
    source = FakeClient(tracks={"PL1": [_track("v1", "S", "X")]})
    target = FakeClient(catalog={"v1": _track("v1", "S", "X")})
    with _client(store, lambda: {i1: source, i2: target}) as c:
        r = c.post("/move/run", data={"playlist": pid, "target_identity": i2, "copy_only": "1"})
    assert r.status_code == 200
    assert "Copied" in r.text and "Mix" in r.text       # row re-rendered, still present
    assert store.playlists.get_playlist(pid) is not None
    assert len(target.created) == 1
    assert target.created[0][:2] == ("PL_NEW_0", "Mix")
    assert target.created[0][2].startswith("Copied by TuneConsole\nTuneConsole mirror ")
    assert target.added == [("PL_NEW_0", ["v1"])]
    assert source.deleted == []
    copy, = [p for p in store.playlists.get_playlists() if p.account_id == i2]
    assert copy.track_count == 1
    assert store.playlists.get_playlist_tracks_with_meta(copy.id)[0][1] == "v1"
    action, = store.actions.get_actions()
    assert (action.kind, action.status) == (MOVE_IDENTITY, "executed")


def test_move_run_move_removes_row(store,monkeypatch,tmp_path):
    monkeypatch.setenv('YT_PLAYLIST_HOME',str(tmp_path))
    i1, i2, pid = _two_identity_move(store)
    source = FakeClient(tracks={"PL1": [_track("v1", "S", "X")]})
    target = FakeClient(catalog={"v1": _track("v1", "S", "X")})
    c = _client(store, lambda: {i1: source, i2: target})
    r = c.post("/move/run", data={"playlist": pid, "target_identity": i2})   # move (no copy_only)
    assert r.status_code == 200
    assert r.text.strip() == ""                          # deleted -> empty -> htmx removes the row
    assert store.playlists.get_playlist(pid) is None


def test_move_run_same_identity_shows_inline_error(store):
    i1, _i2, pid = _two_identity_move(store)
    c = _client(store, lambda: {i1: FakeClient()})
    r = c.post("/move/run", data={"playlist": pid, "target_identity": i1})
    assert r.status_code == 200
    assert "same" in r.text.lower() and "move-row" in r.text   # error re-rendered in the row


def test_move_without_exact_tracks_reports_inline_and_creates_no_empty_playlist(store, tmp_path):
    from yt_playlist.library.local_music import file_revision

    source_account, target_account, source = _two_identity_move(store)
    path = tmp_path / 'only-local.mp3'
    path.write_bytes(b'local audio fixture')
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
        'files': {'only-local': {'root': str(tmp_path), 'file': path.name,
                                 'revision': file_revision(path.stat()), 'title': 'Only local',
                                 'artist': 'X', 'duration': 180, 'tagged': True}}}, 1)
    local = store.conn.execute('SELECT id,recording_id FROM track_sources WHERE local_id=?',
                               ('only-local',)).fetchone()
    saved = store.playlists.device_playlist(source)
    occurrence = saved['entries'][0]
    store.playlists.edit_device_playlist(source, saved['content_hash'], 'remove',
                                         occurrence=occurrence['id'])
    saved = store.playlists.device_playlist(source)
    store.playlists.edit_device_playlist(source, saved['content_hash'], 'append', added=[
        (local['id'], local['recording_id'], None, 'local', None)])
    destination = FakeClient()
    with _client(store, lambda: {source_account: FakeClient(), target_account: destination}) as client:
        response = client.post('/move/run', data={'playlist': source, 'target_identity': target_account})
    assert response.status_code == 200
    assert 'no exact YouTube tracks' in response.text
    assert destination.created == []
    assert store.playlists.get_playlist(source) is not None


def test_move_run_gone_playlist_drops_row(store):
    # the playlist was deleted elsewhere between page load and click -> ops().move raises,
    # and the row must drop cleanly (empty fragment) rather than render a None-deref'd row.
    i1, i2, _pid = _two_identity_move(store)
    c = _client(store, lambda: {i1: FakeClient(), i2: FakeClient()})
    r = c.post("/move/run", data={"playlist": "99999", "target_identity": i2})   # no such playlist
    assert r.status_code == 200 and r.text.strip() == ""


@pytest.mark.parametrize("endpoint", ["/move/run", "/move/bulk"])
def test_move_delete_failure_retains_copy_and_recovery_without_diagnostic(
    store, monkeypatch, tmp_path, endpoint
):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    source_id, target_id, playlist_id = _two_identity_move(store)
    source = FakeClient(tracks={"PL1": [_track("v1", "S", "X")]})
    target = FakeClient(catalog={"v1": _track("v1", "S", "X")})
    diagnostic = "sqlite3.OperationalError: review879-private-move-diagnostic"
    attempts = []

    def uncertain_delete(remote_id):
        attempts.append(remote_id)
        raise RuntimeError(diagnostic)

    monkeypatch.setattr(source, "delete_playlist", uncertain_delete)
    values = {"playlist": playlist_id, "target_identity": target_id}
    if endpoint == "/move/bulk":
        values = {"ids": str(playlist_id), "source_identity": source_id,
                  "target_identity": target_id, "copy_only": ""}
    with _client(store, lambda: {source_id: source, target_id: target}) as client:
        response = client.post(endpoint, data=values)
        reloaded = client.get("/move")

    # The actual transfer, verification, backup and deletion journal run. Only the
    # provider's delete response fails, after the destination has been retained.
    assert response.status_code == 200
    assert reloaded.status_code == 200
    assert store.playlists.get_playlist(playlist_id) is not None
    copies = [p for p in store.playlists.get_playlists() if p.account_id == target_id]
    assert len(copies) == 1 and copies[0].track_count == 1
    assert len(target.created) == 1
    assert attempts == ["PL1"]  # Rendering and reloading must not replay the write.
    actions = store.actions.get_actions()
    assert len(actions) == 1 and actions[0].status == "delete_pending"
    deletion = json.loads(actions[0].undo_json)["deletions"][0]
    assert deletion["ytm"] == "PL1" and deletion["phase"] == "uncertain"
    assert Path(deletion["backup"]).is_file()
    assert "cop" in response.text.lower()
    assert diagnostic not in response.text
    assert "OperationalError" not in response.text
    assert diagnostic not in reloaded.text


