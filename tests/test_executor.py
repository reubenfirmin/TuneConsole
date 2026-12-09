import json
from pathlib import Path
from types import SimpleNamespace
import pytest
from yt_playlist.library.executor import (
    deserialize_plan, store_plan, execute_planned,
    MergePlan, Resolution)
from yt_playlist.library.playlist_backups import backup_playlist
from yt_playlist.library.playlist_undo import undo_action
from tests.conftest import FakeClient, _track

def _sample_plan():
    return MergePlan(1, 2,
        [Resolution("a|x", "v1", "v1", "reuse"), Resolution("b|x", None, "found", "search")],
        [Resolution("c|x", None, None, "unresolved")])

def test_serialize_deserialize_roundtrip(store):
    plan = _sample_plan()
    aid = store_plan(store, plan, "delete", "SRCYT", now=5.0)
    action = store.actions.get_action(aid)
    assert action.kind == "plan" and action.status == "planned"
    pe = deserialize_plan(action)
    assert pe.mode == "delete" and pe.source_provider_playlist_id == "SRCYT"
    assert pe.plan.source_playlist_id == 1 and pe.plan.target_playlist_id == 2
    assert [r.identity_key for r in pe.plan.additions] == ["a|x", "b|x"]
    assert [r.method for r in pe.plan.additions] == ["reuse", "search"]
    assert [r.identity_key for r in pe.plan.unresolved] == ["c|x"]
    assert pe.plan.additions[1].target_video_id == "found"


@pytest.mark.parametrize("move", [False, True])
def test_copy_and_move_record_creation_date_and_undo_removes_new_row(store, tmp_path, monkeypatch, move):
    from yt_playlist.library.executor import copy_or_move_playlist
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    source = store.accounts.upsert_account("source", None, True)
    target = store.accounts.upsert_account("target", None, False)
    track = _track('v1', 'Song', 'Artist')
    source_id = store.tracks.upsert_track('v1', 'Song', 'Artist', '', 200)
    pid = store.playlists.upsert_playlist(source, "PLoriginal", "Original", 1, "", 1, created_at=1)
    store.playlists.set_playlist_tracks(pid, [source_id])
    source_client = FakeClient(tracks={'PLoriginal': [track]})
    target_client = FakeClient(catalog={'v1': track})
    copy_or_move_playlist(store, pid, target, source_client, target_client, 100, delete_source=move)
    created = next(p for p in store.playlists.get_playlists() if p.account_id == target)
    assert created.created_at == 100
    action = store.actions.get_actions()[0]
    undo_action(store, action.id, {source: source_client, target: target_client}, 200)
    assert not any(p.account_id == target for p in store.playlists.get_playlists())
    remaining = store.playlists.get_playlists()
    assert len(remaining) == 1
    assert remaining[0].created_at == (200 if move else 1)


def test_cross_account_transfer_without_exact_tracks_creates_no_empty_mirror(store):
    from yt_playlist.library.executor import copy_or_move_playlist
    from yt_playlist.core.action_errors import ActionInputError

    source_account = store.accounts.upsert_account('source', None, True)
    target_account = store.accounts.upsert_account('target', None, False)
    source = store.playlists.upsert_playlist(source_account, 'SOURCE', 'Empty', 0, '', 1)
    target_client = FakeClient()
    with pytest.raises(ActionInputError, match='no exact YouTube tracks'):
        copy_or_move_playlist(store, source, target_account, FakeClient(), target_client, 10)
    assert target_client.created == []
    assert store.playlists.get_playlist(source) is not None


def test_cross_account_copy_retry_does_not_create_second_mirror_after_local_failure(store, monkeypatch):
    from yt_playlist.library.executor import copy_or_move_playlist

    source_account = store.accounts.upsert_account('source', None, True)
    target_account = store.accounts.upsert_account('target', None, False)
    track = _track('v1', 'Song', 'Artist')
    track_id = store.tracks.upsert_track('v1', 'Song', 'Artist', '', 200)
    source = store.playlists.upsert_playlist(source_account, 'SOURCE', 'Original', 1, '', 1)
    store.playlists.set_playlist_tracks(source, [track_id])
    source_client = FakeClient(tracks={'SOURCE': [track]})
    target_client = FakeClient(catalog={'v1': track})
    publish = store.playlists.publish_transfer_copy

    def fail_once(*args, **kwargs):
        monkeypatch.setattr(store.playlists, 'publish_transfer_copy', publish)
        raise RuntimeError('local write interrupted')

    monkeypatch.setattr(store.playlists, 'publish_transfer_copy', fail_once)
    with pytest.raises(RuntimeError, match='local write interrupted'):
        copy_or_move_playlist(store, source, target_account, source_client, target_client, 10)
    assert len(target_client.created) == 1
    pending = [row for row in store.playlists.get_playlists() if row.account_id == target_account]
    assert len(pending) == 1
    assert store.playlists.device_playlist(pending[0].id)['entries'][0]['primary_video_id'] == 'v1'
    assert json.loads(store.playlists.repository.mirror_state(pending[0].id)['mirror_attempt'])[
        'kind'] == 'transfer_create'

    copy_or_move_playlist(store, source, target_account, source_client, target_client, 11)
    assert len(target_client.created) == 1
    assert store.playlists.get_playlist_for_account(target_account, 'PL_NEW_0').id == pending[0].id


@pytest.mark.parametrize('status', [400, 401, 403])
def test_cross_account_copy_recovers_after_account_rejects_create(store, status):
    from yt_playlist.library.executor import copy_or_move_playlist

    source_account = store.accounts.upsert_account('source', None, True)
    target_account = store.accounts.upsert_account('target', None, False)
    track = _track('v1', 'Song', 'Artist')
    track_id = store.tracks.upsert_track('v1', 'Song', 'Artist', '', 200)
    source = store.playlists.upsert_playlist(source_account, 'SOURCE', 'Original', 1, '', 1)
    store.playlists.set_playlist_tracks(source, [track_id])

    class RecoveringClient(FakeClient):
        attempts = 0

        def create_playlist(self, title, description):
            self.attempts += 1
            if self.attempts == 1:
                error = OSError('account unavailable')
                error.response = SimpleNamespace(status_code=status)
                raise error
            return super().create_playlist(title, description)

    target_client = RecoveringClient(catalog={'v1': track})
    with pytest.raises(OSError, match='account unavailable'):
        copy_or_move_playlist(store, source, target_account, FakeClient(), target_client, 10)
    assert target_client.created == []
    pending = [row for row in store.playlists.get_playlists() if row.account_id == target_account]
    assert len(pending) == 1
    assert len(store.playlists.device_playlist(pending[0].id)['entries']) == 1
    attempt = json.loads(store.playlists.repository.mirror_state(pending[0].id)['mirror_attempt'])
    assert attempt['create_rejected'] is True

    copy_or_move_playlist(store, source, target_account, FakeClient(), target_client, 11)
    assert len(target_client.created) == 1
    assert store.playlists.get_playlist_for_account(target_account, 'PL_NEW_0').id == pending[0].id
    assert len([row for row in store.playlists.get_playlists() if row.account_id == target_account]) == 1


@pytest.mark.parametrize('created_before_timeout', [False, True])
def test_cross_account_copy_rejected_retry_keeps_uncertain_create(store, created_before_timeout):
    from yt_playlist.library.executor import copy_or_move_playlist

    source_account = store.accounts.upsert_account('source', None, True)
    target_account = store.accounts.upsert_account('target', None, False)
    track = _track('v1', 'Song', 'Artist')
    track_id = store.tracks.upsert_track('v1', 'Song', 'Artist', '', 200)
    source = store.playlists.upsert_playlist(source_account, 'SOURCE', 'Original', 1, '', 1)
    store.playlists.set_playlist_tracks(source, [track_id])

    class InterruptedClient(FakeClient):
        attempts = 0

        def create_playlist(self, title, description):
            self.attempts += 1
            if self.attempts == 1:
                error = OSError('account unavailable')
                error.response = SimpleNamespace(status_code=401)
                raise error
            # Inspect the durable state at the moment the retry reaches YouTube.
            pending = next(row for row in store.playlists.get_playlists()
                           if row.account_id == target_account)
            attempt = json.loads(store.playlists.repository.mirror_state(pending.id)['mirror_attempt'])
            assert not attempt.get('create_rejected')
            if created_before_timeout:
                super().create_playlist(title, description)
            raise TimeoutError('response lost')

    target_client = InterruptedClient(catalog={'v1': track})
    with pytest.raises(OSError, match='account unavailable'):
        copy_or_move_playlist(store, source, target_account, FakeClient(), target_client, 10)
    pending = next(row for row in store.playlists.get_playlists() if row.account_id == target_account)
    old_marker = json.loads(store.playlists.repository.mirror_state(pending.id)['mirror_attempt'])['marker']
    with pytest.raises(TimeoutError, match='response lost'):
        copy_or_move_playlist(store, source, target_account, FakeClient(), target_client, 11)
    attempt = json.loads(store.playlists.repository.mirror_state(pending.id)['mirror_attempt'])
    assert attempt['marker'] != old_marker
    assert not store.playlists.reject_transfer_create(pending.id, old_marker)

    if created_before_timeout:
        copy_or_move_playlist(store, source, target_account, FakeClient(), target_client, 12)
        assert store.playlists.get_playlist_for_account(target_account, 'PL_NEW_0').id == pending.id
        assert [row['videoId'] for row in target_client.get_playlist('PL_NEW_0')['tracks']] == ['v1']
    else:
        with pytest.raises(ValueError, match='not yet visible'):
            copy_or_move_playlist(store, source, target_account, FakeClient(), target_client, 12)
    assert target_client.attempts == 2
    assert len(target_client.created) == int(created_before_timeout)
    assert len([row for row in store.playlists.get_playlists() if row.account_id == target_account]) == 1


def test_cross_account_copy_retry_keeps_remote_after_uncertain_addition(store):
    from yt_playlist.library.executor import copy_or_move_playlist
    from yt_playlist.library.playlist_writes import PlaylistAddUncertain

    source_account = store.accounts.upsert_account('source', None, True)
    target_account = store.accounts.upsert_account('target', None, False)
    track = _track('v1', 'Song', 'Artist')
    track_id = store.tracks.upsert_track('v1', 'Song', 'Artist', '', 200)
    source = store.playlists.upsert_playlist(source_account, 'SOURCE', 'Original', 1, '', 1)
    store.playlists.set_playlist_tracks(source, [track_id])

    class InterruptedAdd(FakeClient):
        def add_playlist_items(self, playlistId, videoIds, **kwargs):
            if not self.added:
                self.added.append((playlistId, list(videoIds)))
                raise RuntimeError('response lost')
            return super().add_playlist_items(playlistId, videoIds, **kwargs)

    target_client = InterruptedAdd(catalog={'v1': track})
    with pytest.raises(PlaylistAddUncertain):
        copy_or_move_playlist(store, source, target_account, FakeClient(), target_client, 10)
    assert len(target_client.created) == 1
    pending = [row for row in store.playlists.get_playlists() if row.account_id == target_account]
    assert len(pending) == 1
    assert json.loads(store.playlists.repository.mirror_state(pending[0].id)['mirror_attempt'])[
        'kind'] == 'transfer_create'

    copy_or_move_playlist(store, source, target_account, FakeClient(), target_client, 11)
    assert len(target_client.created) == 1
    assert len([row for row in store.playlists.get_playlists() if row.account_id == target_account]) == 1
    assert [row['videoId'] for row in target_client.get_playlist('PL_NEW_0')['tracks']] == ['v1']


def test_cross_account_copy_retry_does_not_confirm_a_newer_local_edit(store, monkeypatch):
    from yt_playlist.library.executor import copy_or_move_playlist

    source_account = store.accounts.upsert_account('source', None, True)
    target_account = store.accounts.upsert_account('target', None, False)
    track = _track('v1', 'Song', 'Artist')
    track_id = store.tracks.upsert_track('v1', 'Song', 'Artist', '', 200)
    source = store.playlists.upsert_playlist(source_account, 'SOURCE', 'Original', 1, '', 1)
    store.playlists.set_playlist_tracks(source, [track_id])
    target_client = FakeClient(catalog={'v1': track})
    publish = store.playlists.publish_transfer_copy

    def fail_once(*args, **kwargs):
        monkeypatch.setattr(store.playlists, 'publish_transfer_copy', publish)
        raise RuntimeError('local write interrupted')

    monkeypatch.setattr(store.playlists, 'publish_transfer_copy', fail_once)
    with pytest.raises(RuntimeError, match='local write interrupted'):
        copy_or_move_playlist(store, source, target_account, FakeClient(), target_client, 10)
    pending = next(row for row in store.playlists.get_playlists() if row.account_id == target_account)
    saved = store.playlists.device_playlist(pending.id)
    store.playlists.edit_device_playlist(pending.id, saved['content_hash'], 'settings', title='Edited')

    copy_or_move_playlist(store, source, target_account, FakeClient(), target_client, 11)
    state = store.playlists.repository.mirror_state(pending.id)
    assert state['title'] == 'Edited'
    assert json.loads(state['mirror_baseline'])['local_revision'] != state['local_revision']
    assert store.playlists.playback_plan(pending.id) == {'kind': 'local'}


def test_cross_account_copy_keeps_rejected_repeats_and_local_pins(store):
    from yt_playlist.library.executor import copy_or_move_playlist

    source_account = store.accounts.upsert_account('source', None, True)
    target_account = store.accounts.upsert_account('target', None, False)
    sources = [store.tracks.upsert_track(video, video, 'Artist', '', 200)
               for video in ('v1', 'v2', 'v3')]
    source = store.playlists.upsert_playlist(source_account, 'SOURCE', 'Original', 3, '', 1)
    store.playlists.set_playlist_tracks(source, [sources[0], sources[1], sources[0]])
    before = store.playlists.device_playlist(source)
    recording = store.tracks.catalog_subject(sources[2])['recording_id']
    store.playlists.edit_device_playlist(source, before['content_hash'], 'append',
        added=[(sources[2], recording, None, 'local', sources[2])])

    class RejectSecond(FakeClient):
        def add_playlist_items(self, playlistId, videoIds, **kwargs):
            accepted = [video for video in videoIds if video != 'v2']
            if accepted:
                super().add_playlist_items(playlistId, accepted, **kwargs)
            return {'status': 'STATUS_FAILED'}

    source_client = FakeClient(tracks={'SOURCE': [
        _track('v1', 'v1', 'Artist'), _track('v2', 'v2', 'Artist'),
        _track('v1', 'v1', 'Artist')]})
    target_client = RejectSecond(catalog={'v1': _track('v1', 'v1', 'Artist')})
    result = copy_or_move_playlist(store, source, target_account, source_client, target_client,
                                   10, delete_source=True)

    assert result['deleted'] is False
    # The pinned occurrence still has an exact YouTube source to project;
    # its saved local playback choice does not remove that source identity.
    assert result['skipped'] == 2 and result['unresolved'] == 0
    assert source_client.deleted == []
    target = store.playlists.get_playlist_for_account(target_account, 'PL_NEW_0')
    assert target is not None and target.track_count == 4
    source_entries = store.playlists.device_playlist(source)['entries']
    copied_entries = store.playlists.device_playlist(target.id)['entries']
    fields = ('track_source_id', 'recording_id', 'recording_reference',
              'playback_source_policy', 'source_pin_id')
    assert [tuple(item[key] for key in fields) for item in copied_entries] == [
        tuple(item[key] for key in fields) for item in source_entries]
    assert [track['videoId'] for track in target_client.get_playlist('PL_NEW_0')['tracks']] == [
        'v1', 'v1']
    assert store.playlists.playback_plan(target.id)['kind'] == 'local'


def test_backup_filename_sanitizes_remote_playlist_id(store, monkeypatch, tmp_path):
    # provider_playlist_id comes from the YouTube API; a "../" must not escape backups dir.
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("main", None, True)
    pid = store.playlists.upsert_playlist(iid, "../../../../etc/pwned", "Evil", 0, "h", 1.0)
    path = backup_playlist(store, pid, 123.0, FakeClient())
    from yt_playlist.core import paths
    backups = paths.backups_dir().resolve()
    assert Path(path).resolve().parent == backups        # stayed inside backups dir
    assert "/" not in Path(path).name.replace(".json", "").split("_")[0]


def test_execute_planned_delete_removes_identical_copy(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    from yt_playlist.library.executor import store_plan, execute_planned, MergePlan
    from tests.conftest import FakeClient, _track
    iid = store.accounts.upsert_account("main", None, True)
    t = store.tracks.upsert_track("v1", "Song", "Artist", None, 200)
    keep = store.playlists.upsert_playlist(iid, "KEEP", "Keep", 1, "h", 1.0); store.playlists.set_playlist_tracks(keep, [t])
    dele = store.playlists.upsert_playlist(iid, "DEL", "Dupe", 1, "h", 1.0); store.playlists.set_playlist_tracks(dele, [t])
    # remote KEEP already contains the track, so deletion is allowed
    client = FakeClient(tracks={pid: [_track("v1", "Song", "Artist")] for pid in ("KEEP", "DEL")})
    plan = MergePlan(dele, keep, [], [])
    aid = store_plan(store, plan, "delete", "DEL", now=1.0)
    execute_planned(store, aid, {iid: client}, now=2.0)
    assert client.deleted == ["DEL"]                       # the redundant copy was deleted
    assert store.actions.get_action(aid).status == "executed"

def test_execute_planned_delete_refuses_if_not_subset(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    from yt_playlist.library.executor import store_plan, execute_planned, MergePlan
    from tests.conftest import FakeClient, _track
    import pytest
    iid = store.accounts.upsert_account("main", None, True)
    t1 = store.tracks.upsert_track("v1", "Song", "Artist", None, 200)
    t2 = store.tracks.upsert_track("v2", "Other", "Artist", None, 200)
    keep = store.playlists.upsert_playlist(iid, "KEEP", "Keep", 1, "h", 1.0); store.playlists.set_playlist_tracks(keep, [t1])
    dele = store.playlists.upsert_playlist(iid, "DEL", "Dupe", 2, "h", 1.0); store.playlists.set_playlist_tracks(dele, [t1, t2])
    # remote: DEL has both tracks, KEEP only one -> deleting DEL would lose "Other"
    client = FakeClient(tracks={"KEEP": [_track("v1", "Song", "Artist")],
                                "DEL": [_track("v1", "Song", "Artist"), _track("v2", "Other", "Artist")]})
    plan = MergePlan(dele, keep, [], [])
    aid = store_plan(store, plan, "delete", "DEL", now=1.0)
    with pytest.raises(ValueError, match="[Rr]efusing to delete"):
        execute_planned(store, aid, {iid: client}, now=2.0)
    assert client.deleted == []                            # nothing deleted


def test_delete_prunes_row_and_undo_recreates_via_backup(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    from yt_playlist.library.executor import store_plan, execute_planned, MergePlan
    from yt_playlist.library.playlist_undo import undo_action
    from tests.conftest import FakeClient, _track
    iid = store.accounts.upsert_account("main", None, True)
    t = store.tracks.upsert_track("v1", "Song", "Artist", None, 200)
    keep = store.playlists.upsert_playlist(iid, "KEEP", "Keep", 1, "h", 1.0); store.playlists.set_playlist_tracks(keep, [t])
    dele = store.playlists.upsert_playlist(iid, "DEL", "Dupe", 1, "h", 1.0); store.playlists.set_playlist_tracks(dele, [t])
    client = FakeClient(tracks={pid: [_track("v1", "Song", "Artist")] for pid in ("KEEP", "DEL")})
    aid = store_plan(store, MergePlan(dele, keep, [], []), "delete", "DEL", now=1.0)
    execute_planned(store, aid, {iid: client}, now=2.0)
    assert store.playlists.get_playlist(dele) is None                 # pruned from the dashboard
    undo_action(store, aid, {iid: client}, now=3.0)         # works despite the pruned row
    assert client.created                                   # recreated from backup (identity from backup)
    assert store.actions.get_action(aid).status == "undone"


def test_apply_result_reconciles_and_deletes(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    from yt_playlist.library.executor import apply_result
    from yt_playlist.library.playlist_deletion import queued_playlist_deletions, run_playlist_delete
    from tests.conftest import FakeClient, _track
    iid = store.accounts.upsert_account("main", None, True)
    t1 = store.tracks.upsert_track("v1", "One", "X", None, 200)
    t2 = store.tracks.upsert_track("v2", "Two", "X", None, 200)
    t3 = store.tracks.upsert_track("v3", "Three", "X", None, 200)
    # A has v1,v2 ; B has v1,v3. Result = v1 + v3 (drop v2, add v3 from B). Keep A, delete B.
    a = store.playlists.upsert_playlist(iid, "PLA", "A", 2, "h", 1.0)
    b = store.playlists.upsert_playlist(iid, "PLB", "B", 2, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [t1, t2])
    store.playlists.set_playlist_tracks(b, [t1, t3])
    client = FakeClient(tracks={"PLA": [_track("v1", "One", "X"), _track("v2", "Two", "X")],
                                "PLB": [_track("v1", "One", "X"), _track("v3", "Three", "X")]})
    s = apply_result(store, {iid: client}, [a, b], ["v1", "v3"], a, now=1.0)
    assert s["deleted"] == ["B"] and s["added"] == 1 and s["removed"] == 1
    assert store.playlists.get_playlist(b) is None
    assert [e["primary_video_id"] for e in store.playlists.device_playlist(a)["entries"]] == ["v1", "v3"]
    # Zero synchronous provider writes during Apply; background deletion removes PLB cleanly.
    assert client.deleted == [] and client.added == []
    pending = queued_playlist_deletions(store)
    assert len(pending) == 1
    run_playlist_delete(store, pending[0], {iid: client}, 2.0)
    assert client.deleted == ["PLB"]

def test_apply_result_update_both(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    from yt_playlist.library.executor import apply_result
    from tests.conftest import FakeClient, _track
    iid = store.accounts.upsert_account("main", None, True)
    t1 = store.tracks.upsert_track("v1", "One", "X", None, 200)
    t2 = store.tracks.upsert_track("v2", "Two", "X", None, 200)
    a = store.playlists.upsert_playlist(iid, "PLA", "A", 1, "h", 1.0)
    b = store.playlists.upsert_playlist(iid, "PLB", "B", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [t1])
    store.playlists.set_playlist_tracks(b, [t2])
    client = FakeClient(tracks={"PLA": [_track("v1", "One", "X", set_video_id="item-a")],
                                "PLB": [_track("v2", "Two", "X", set_video_id="item-b")]})
    s = apply_result(store, {iid: client}, [a, b], ["v1", "v2"], "all", now=1.0)
    assert s["deleted"] == [] and client.deleted == []
    assert store.playlists.get_playlist(a) is not None and store.playlists.get_playlist(b) is not None
    assert [e["primary_video_id"] for e in store.playlists.device_playlist(a)["entries"]] == ["v1", "v2"]
    assert [e["primary_video_id"] for e in store.playlists.device_playlist(b)["entries"]] == ["v1", "v2"]


def test_resolve_in_target_rejects_low_confidence_match():
    # A merely-similar title with a very different duration must stay UNRESOLVED (so a move won't
    # delete the source for a wrong substitute); a duration-matching candidate resolves.
    from yt_playlist.library.executor import _resolve_in_target

    class SearchClient(FakeClient):
        def __init__(self, results):
            super().__init__()
            self._results = results

        def search(self, query, filter="songs"):
            return self._results

    # wrong cut: title close-ish but duration off by minutes, score < 0.95 -> unresolved
    wrong = SearchClient([{"title": "Time Zero (Extended Club Mix)", "artists": [{"name": "Artist"}],
                           "videoId": "WRONG", "duration_seconds": 600}])
    r = _resolve_in_target(wrong, "k", "Time Zero", "Artist", None, 200, 0.85)
    assert r.method == "unresolved" and r.target_video_id is None

    # right cut: duration within 3s -> resolved even if title isn't identical
    right = SearchClient([{"title": "Time Zero", "artists": [{"name": "Artist"}],
                           "videoId": "RIGHT", "duration_seconds": 201}])
    r = _resolve_in_target(right, "k", "Time Zero", "Artist", None, 200, 0.85)
    assert r.method == "search" and r.target_video_id == "RIGHT"


def test_apply_result_partial_failure_records_undoable_action(store, monkeypatch, tmp_path):
    # If background dropper delete fails, the APPLY_MERGE action keeps the prior keeper contents
    # and recoverable delete_pending state.
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    from yt_playlist.library.executor import apply_result
    from yt_playlist.library.playlist_deletion import run_playlist_delete
    iid = store.accounts.upsert_account("main", None, True)
    t1 = store.tracks.upsert_track("v1", "One", "X", None, 200)
    t2 = store.tracks.upsert_track("v2", "Two", "X", None, 200)
    t3 = store.tracks.upsert_track("v3", "Three", "X", None, 200)
    a = store.playlists.upsert_playlist(iid, "PLA", "A", 2, "h", 1.0)
    b = store.playlists.upsert_playlist(iid, "PLB", "B", 2, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [t1, t2])
    store.playlists.set_playlist_tracks(b, [t1, t3])

    class FailDelete(FakeClient):
        def delete_playlist(self, playlistId):
            raise RuntimeError("youtube 500")

    client = FailDelete(tracks={"PLA": [_track("v1", "One", "X"), _track("v2", "Two", "X")],
                                "PLB": [_track("v1", "One", "X"), _track("v3", "Three", "X")]})
    apply_result(store, {iid: client}, [a, b], ["v1", "v3"], a, now=1.0)
    action = next(x for x in store.actions.get_actions() if x.kind == "apply_merge")
    with pytest.raises(RuntimeError):
        run_playlist_delete(store, action.id, {iid: client}, 2.0)
    action = store.actions.get_action(action.id)
    undo = json.loads(action.undo_json)
    prev = next(e["prev"] for e in undo["restored"] if e["ytm"] == "PLA")
    assert set(prev) == {"v1", "v2"}            # A's pre-merge contents captured for undo
    assert action.status in ("delete_pending", "delete_failed")
    assert undo["deletions"][0]["phase"] in ("uncertain", "failed")


def test_undo_apply_merge_restores(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    from yt_playlist.library.executor import apply_result
    from yt_playlist.library.playlist_deletion import run_playlist_delete
    from yt_playlist.library.playlist_undo import undo_action
    from tests.conftest import FakeClient, _track
    iid = store.accounts.upsert_account("main", None, True)
    client = FakeClient(tracks={"PLA": [_track("v1", "One", "X"), _track("v2", "Two", "X")],
                                "PLB": [_track("v1", "One", "X"), _track("v3", "Three", "X")]},
                        catalog={v: _track(v, v, "X") for v in ("v1", "v2", "v3")})
    playlists = []
    for remote, title in (("PLA", "A"), ("PLB", "B")):
        videos = [track['videoId'] for track in client._tracks[remote]]
        tids = [store.tracks.upsert_track(video, video, "X", None, 200) for video in videos]
        playlists.append(store.playlists.publish_playlist_snapshot(
            iid, remote, title, tids, 1.0, expected_revision=0,
            remote_items=[{'video_id': video, 'handle': None} for video in videos]))
    a, b = playlists
    apply_result(store, {iid: client}, [a, b], ["v1", "v3"], a, now=1.0)   # keep A=v1,v3 ; delete B
    aid = store.actions.get_actions()[0].id
    assert store.actions.get_action(aid).kind == "apply_merge"
    run_playlist_delete(store, aid, {iid: client}, 1.5)
    assert client.deleted == ["PLB"]
    client.created = []  # reset to observe undo
    undo_action(store, aid, {iid: client}, now=2.0)
    assert client.created                                  # B recreated from backup
    assert [e["primary_video_id"] for e in store.playlists.device_playlist(a)["entries"]] == ["v1", "v2"]
    assert store.actions.get_action(aid).status == "undone"

def test_undo_delete_empty_recreates(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    from yt_playlist.library.executor import delete_empty_playlist
    from yt_playlist.library.playlist_undo import undo_action
    from tests.conftest import FakeClient
    iid = store.accounts.upsert_account("main", None, True)
    p = store.playlists.upsert_playlist(iid, "PLe", "empty", 0, "h", 1.0)
    client = FakeClient()
    delete_empty_playlist(store, p, client, now=1.0)
    assert client.deleted == ["PLe"]
    aid = store.actions.get_actions()[0].id
    undo_action(store, aid, {iid: client}, now=2.0)
    assert client.created and store.actions.get_action(aid).status == "undone"
