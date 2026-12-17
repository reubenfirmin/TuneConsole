"""Recovery fills source positions without replacing or deleting destination additions."""
from collections import Counter
import json

import pytest

from tests.conftest import _track
from tests.test_spotify_library_import import SongClient, _playlists_zip
from yt_playlist.library.spotify_library import import_spotify_library


class RecoveringClient(SongClient):
    failed_title = "One"
    lost_response = None
    reject_move = False

    def search(self, query, filter="songs"):
        if query == f"{self.failed_title} Artist":
            raise TimeoutError("lookup unavailable")
        tracks = super().search(query, filter)
        for track in tracks:
            track["setVideoId"] = f"set-{track['videoId']}"
        return tracks

    def add_playlist_items(self, playlist, videos):
        result = super().add_playlist_items(playlist, videos)
        if self.lost_response == "add":
            self.lost_response = None
            raise TimeoutError("add response lost")
        return result

    def edit_playlist(self, playlist, **kwargs):
        if self.reject_move:
            return "STATUS_SUCCEEDED"  # An acknowledgement alone cannot establish order.
        result = super().edit_playlist(playlist, **kwargs)
        if self.lost_response == "move":
            self.lost_response = None
            raise TimeoutError("move response lost")
        return result


@pytest.fixture
def transfer(store, monkeypatch):
    monkeypatch.setattr("yt_playlist.controllers.spotify_library.with_retry", lambda fn: fn())
    identity = store.accounts.upsert_account("Main", None, True)
    raw = _playlists_zip(("Source", ["One", "Two", "Three"]))
    client = RecoveringClient()
    return store, identity, raw, client


def _run(t, now=100):
    store, identity, raw, client = t
    return import_spotify_library(store, raw, client, identity, now)


def _order(t):
    return [track["videoId"] for track in t[3]._tracks[t[3].created[0][0]]]


def _settle(t):
    from tests.test_playlist_mirroring import settle_mirror

    store, identity, _, client = t
    playlist, = store.playlists.get_playlists()
    return settle_mirror(store.youtube, playlist.id, {identity: client})


def _state(t):
    store, identity, _, _ = t
    return next(iter(json.loads(store.settings.get_setting(f"spotify_library_imported_playlists:{identity}")).values()))


def transfer_prepared_playlist(importer, client, account, playlist, fingerprint, now):
    """Seed a local playlist and run the mirror separately for recovery fixtures."""
    from tests.test_playlist_mirroring import settle_mirror
    from yt_playlist.controllers.spotify_library import _save_spotify_playlist

    receipt, resumed = _save_spotify_playlist(importer, account, playlist, fingerprint, now,
                                             importer.settings.spotify_transfer_receipts(account))
    local = receipt['local_playlist_id']
    assert settle_mirror(importer.youtube, local, {account: client}) == 'confirmed'
    return importer.youtube.mirror_state(local)['provider_playlist_id'], receipt['last_run_added'], resumed


@pytest.mark.parametrize("failed_title", ["One", "Two"])
def test_first_or_middle_lookup_recovers_source_order_idempotently(transfer, failed_title):
    t = transfer
    t[3].failed_title = failed_title
    first = _run(t)
    assert first["playlists_failed"] == 1
    assert not _state(t)["complete"]
    assert _settle(t) == 'confirmed'
    additions = len(t[3].added)
    _run(t, 101)  # Still disconnected: retry must not append the existing matches again.
    assert len(t[3].added) == additions
    t[3].failed_title = None
    assert _run(t, 102)["playlists_imported"] == 1
    assert _settle(t) == "confirmed"
    assert _order(t) == ["yt-One", "yt-Two", "yt-Three"]
    assert _state(t)["source_video_ids"] == _order(t)
    assert _state(t)["complete"] and _state(t)["order_verified"]
    additions = len(t[3].added)
    assert _run(t, 103)["playlists_skipped"] == 1
    assert len(t[3].created) == 1 and len(t[3].added) == additions
    assert not t[3].removed and not t[3].deleted


@pytest.mark.parametrize("lost_response", ["add", "move"])
def test_recovery_after_lost_response_reuses_destination_and_does_not_duplicate(transfer, lost_response):
    t = transfer
    _run(t)
    assert _settle(t) == 'confirmed'
    t[3].failed_title = None
    t[3].lost_response = lost_response
    recovered = _run(t, 101)
    assert recovered["playlists_imported"] == 1
    assert _state(t)["complete"] and _state(t)["order_verified"]
    if lost_response == "add":
        with pytest.raises(TimeoutError, match='add response lost'):
            _settle(t)
    assert _settle(t) == "confirmed"
    writes = len(t[3].added), len(t[3].edited)
    assert _run(t, 102)["playlists_skipped"] == 1
    assert (len(t[3].added), len(t[3].edited)) == writes
    assert _order(t) == ["yt-One", "yt-Two", "yt-Three"]
    assert len(t[3].created) == 1
    assert Counter(video for _, batch in t[3].added for video in batch) == {
        "yt-One": 1, "yt-Two": 1, "yt-Three": 1}
    assert _state(t)["complete"]


@pytest.mark.parametrize('change', ['handle', 'alternate', 'persisted'])
def test_resume_recognizes_confirmed_recordings_after_provider_id_changes(transfer, monkeypatch, change):
    store, identity, _, client = transfer
    client.failed_title = 'Two'
    _run(transfer)
    assert _settle(transfer) == 'confirmed'
    playlist = _state(transfer)['local_playlist_id']
    remote = client.created[0][0]
    read = client.get_playlist
    changed = False

    def during_recovery(*args, **kwargs):
        nonlocal changed
        detail = read(*args, **kwargs)
        if not changed and len(store.playlists.device_playlist(playlist)['entries']) == 3:
            changed = True
            if change == 'persisted':
                detail['tracks'].append(_track('someone-else', 'Other', 'Guest', set_video_id='new'))
                detail['trackCount'] += 1
            elif change == 'handle':
                detail['tracks'][0] = {**detail['tracks'][0], 'setVideoId': 'one-read-only'}
            else:
                client._tracks[remote][0] = _track('another-upload', 'One', 'Artist', set_video_id='changed')
                detail = read(*args, **kwargs)
        return detail

    monkeypatch.setattr(client, 'get_playlist', during_recovery)
    client.failed_title = None
    report = _run(transfer, 101)
    assert not changed
    if change == 'persisted':
        assert _settle(transfer) == 'conflict'
        assert store.youtube.mirror_state(playlist)['mirror_attempt']['reason'] == 'concurrent_edits'
        assert _order(transfer) == ['yt-One', 'yt-Three']
        assert _run(transfer, 102)['playlists_skipped'] == 1
    assert report['playlists_imported'] == 1 and not report['tracks_unmatched']
    assert _state(transfer)['complete'] and _state(transfer)['order_verified']
    first = 'another-upload' if change == 'alternate' else 'yt-One'
    assert _settle(transfer) == 'confirmed' and changed
    assert _order(transfer) == [first, 'yt-Two', 'yt-Three']
    assert _settle(transfer) == 'confirmed'
    assert store.tracks.recording_for_source(first) == store.tracks.recording_for_source('yt-One')
    assert _run(transfer, 103)['playlists_skipped'] == 1
    assert len(client.created) == 1 and not client.removed
    assert client.added == [(remote, ['yt-One', 'yt-Three']), (remote, ['yt-Two'])]


@pytest.mark.parametrize('lost_reply', [False, True])
def test_new_upload_at_end_is_recognized_before_reordering(transfer, monkeypatch, lost_reply):
    store, _, _, client = transfer
    client.failed_title = 'Two'
    _run(transfer)
    assert _settle(transfer) == 'confirmed'
    remote = client.created[0][0]
    add = client.add_playlist_items

    def substitute(playlist, videos):
        result = add(playlist, videos)
        client._tracks[playlist][-1] = _track('alternate-two', 'Two', 'Artist', set_video_id='fresh')
        if lost_reply:
            raise TimeoutError('add response lost')
        return result

    monkeypatch.setattr(client, 'add_playlist_items', substitute)
    client.failed_title = None
    report = _run(transfer, 101)
    if lost_reply:
        with pytest.raises(TimeoutError, match='add response lost'):
            _settle(transfer)
        assert report['details']['unmatched_tracks'] == []
        assert _run(transfer, 102)['playlists_skipped'] == 1
    assert report['playlists_imported'] == 1
    assert _settle(transfer) == 'confirmed'
    assert store.tracks.recording_for_source('alternate-two') == store.tracks.recording_for_source('yt-Two')
    assert _order(transfer) == ['yt-One', 'alternate-two', 'yt-Three']
    assert _settle(transfer) == 'confirmed'
    assert client.added == [(remote, ['yt-One', 'yt-Three']), (remote, ['yt-Two'])]
    assert not client.removed


def test_local_report_counts_alternate_upload_after_lost_add_reply(transfer):
    store, _, _, client = transfer
    _run(transfer)
    assert _settle(transfer) == 'confirmed'
    remote = client.created[0][0]
    client._tracks[remote][0] = _track('alternate-two', 'Two', 'Artist', set_video_id='fresh')
    client.failed_title = None
    client.lost_response = 'add'
    report = _run(transfer, 101)
    assert report['playlists_imported'] == report['tracks_imported'] == 1
    with pytest.raises(TimeoutError, match='add response lost'):
        _settle(transfer)
    assert _settle(transfer) == 'confirmed'
    assert store.tracks.recording_for_source('alternate-two') == store.tracks.recording_for_source('yt-Two')
    assert report['details']['unmatched_tracks'] == []
    assert _run(transfer, 102)['playlists_skipped'] == 1
    assert _order(transfer) == ['yt-One', 'alternate-two', 'yt-Three']
    assert len(client.created) == 1 and len(client.added) == 2 and not client.removed


@pytest.mark.parametrize('split_batch', [False, True])
def test_saved_conflict_recovers_two_inner_insertions_without_overwriting_real_edits(transfer, monkeypatch, split_batch):
    from yt_playlist.library.spotify_library import commands

    store, account, _, client = transfer
    tracks = [{'title': f'Song {i}', 'artist': 'Artist', 'uri': ''} for i in range(27)]
    matches = [_track(f'video-{i}', row['title'], row['artist'], set_video_id=f'row-{i}')
               for i, row in enumerate(tracks)]
    client._catalog.update({item['videoId']: item for item in matches})
    pending = {7, 10}
    playlist = {'name': 'Two insertions', 'tracks': tracks, 'resolution': [
        {'status': 'unmatched', 'match': None} if index in pending else {'status': 'matched', 'match': item}
        for index, item in enumerate(matches)]}
    transfer_prepared_playlist(commands(store), client, account, playlist, 'two-insertions', 100)
    local = _state(transfer)['local_playlist_id']
    remote = client.created[0][0]
    assert len(_order(transfer)) == 25
    for index in pending:
        playlist['resolution'][index] = {'status': 'matched', 'match': matches[index]}
    read = client.get_playlist

    def concurrent_edit(*args, **kwargs):
        detail = read(*args, **kwargs)
        if len(store.playlists.device_playlist(local)['entries']) == 27:
            detail['tracks'].reverse()
        return detail

    with monkeypatch.context() as patch:
        patch.setattr(client, 'get_playlist', concurrent_edit)
        from yt_playlist.controllers.spotify_library import _save_spotify_playlist
        saved, resumed = _save_spotify_playlist(commands(store), account, playlist,
            'two-insertions', 101, store.settings.spotify_transfer_receipts(account))
        assert resumed and saved['complete'] and saved['last_run_added'] == 2
        assert [entry['primary_video_id'] for entry in store.playlists.device_playlist(local)['entries']] == [
            item['videoId'] for item in matches]
        for _ in range(2):
            assert _settle(transfer) == 'conflict'
            assert len(client.added) == 1 and not client.edited and not client.removed
    client._tracks[remote][2] = {**client._tracks[remote][2], 'setVideoId': 'new-handle'}
    if split_batch:
        add = client.add_playlist_items

        def accept_first(playlist_id, videos):
            return add(playlist_id, videos[:1])

        monkeypatch.setattr(client, 'add_playlist_items', accept_first)
        assert store.youtube.reconcile_mirror(local, {account: client}) == 'pending_update'
    assert _settle(transfer) == 'confirmed'
    assert _order(transfer) == [item['videoId'] for item in matches]
    assert [video for _, batch in client.added[1:] for video in batch] == ['video-7', 'video-10']
    assert _settle(transfer) == 'confirmed' and len(client.created) == 1 and not client.removed


def test_partial_playlist_retries_count_each_local_addition_once(transfer):
    from unittest.mock import Mock
    from yt_playlist.library.spotify_library import import_selected, load_spotify_library
    from yt_playlist.library.spotify_transfer_policy import ImportProgress

    store, account, raw, client = transfer
    source = load_spotify_library(raw)
    source['playlists'].insert(0, dict(name='Already done', tracks=[]))
    initial = {'details': {'playlists': [dict(name='Already done', status='skipped',
        reason='empty', tracks_added=0, tracks_unmatched=0)]}}

    def attempt(previous):
        progress = ImportProgress(source, previous, Mock(), import_id=42)
        return progress.finish(import_selected(store, progress.selected, client, account, 101, progress=progress))

    partial = attempt(initial)
    assert partial['tracks_imported'] == 2
    # Lose the partial checkpoint and retry while the lookup still fails.
    partial = attempt(initial)
    assert partial['tracks_imported'] == 2
    client.failed_title = None
    assert attempt(partial)['tracks_imported'] == 3
    # Replaying the old checkpoint must not add its two songs to the final three.
    recovered = attempt(partial)
    assert [row['tracks_added'] for row in recovered['details']['playlists']] == [0, 3]
    assert recovered['tracks_imported'] == 3
    assert not client.created


def test_shutdown_after_local_save_counts_only_the_newly_resolved_slot(transfer):
    from unittest.mock import Mock
    from yt_playlist.core.work_budget import WorkClosing
    from yt_playlist.library.spotify_library import import_selected, load_spotify_library
    from yt_playlist.library.spotify_transfer_policy import ImportProgress

    store, account, raw, client = transfer
    assert _run(transfer)['tracks_imported'] == 2
    assert _settle(transfer) == 'confirmed'
    client.failed_title = None
    source = load_spotify_library(raw)
    def stop_at_checkpoint(label, progress, *, force=False):
        if force:
            raise WorkClosing()

    progress = ImportProgress(source, {}, stop_at_checkpoint)
    with pytest.raises(WorkClosing):
        import_selected(store, progress.selected, client, account, 101, progress=progress)
    assert not client.edited and len(client.added) == 1
    resumed = ImportProgress(source, progress.snapshot(), Mock())
    report = resumed.finish(import_selected(store, resumed.selected, client, account, 102, progress=resumed))
    assert report['playlists_imported'] == 1 and report['tracks_imported'] == 1
    assert report['details']['playlists'][0]['tracks_added'] == 1
    assert _settle(transfer) == 'confirmed'
    assert _order(transfer) == ['yt-One', 'yt-Two', 'yt-Three']
    assert len(client.added) == 2 and len(client.created) == 1


def test_destination_additions_and_duplicate_occurrences_keep_their_slots(transfer):
    t = transfer
    _run(t)
    assert _settle(t) == 'confirmed'
    client = t[3]
    remote = client.created[0][0]
    tracks = client._tracks[remote]
    client._tracks[remote] = [_track("user-x", "X", "User", set_video_id="x-first"), tracks[0],
        _track("user-y", "Y", "User", set_video_id="y"), tracks[1],
        _track("user-x", "X", "User", set_video_id="x-second"),
        _track("user-z", "Z", "User", set_video_id="z")]
    assert _settle(t) == 'imported'
    client.failed_title = None
    report = _run(t, 101)
    assert report["playlists_imported"] == 1 and report['tracks_imported'] == 1
    assert _settle(t) == "confirmed"
    assert _order(t) == ["user-x", "yt-One", "user-y", "yt-Two", "user-x", "user-z", "yt-Three"]
    assert not client.removed and not client.deleted
    assert all(kwargs["moveItem"][0].startswith("set-yt-")
               for _, kwargs in client.edited if isinstance(kwargs["moveItem"], tuple))


def test_retry_reuses_previous_recordings_when_their_provider_search_would_fail(transfer):
    t = transfer
    t[3].failed_title = "Two"
    _run(t)
    t[3].failed_title = "One"
    assert _run(t, 101)["playlists_imported"] == 1
    assert _settle(t) == "confirmed"
    assert _order(t) == ["yt-One", "yt-Two", "yt-Three"]
    assert _state(t)["complete"]
    t[3].failed_title = None
    assert _run(t, 102)["playlists_skipped"] == 1
    assert len(t[3].created) == 1


def test_older_completion_marker_is_rechecked_for_order(transfer):
    t = transfer
    _run(t)
    assert _settle(t) == 'confirmed'
    client = t[3]
    client.failed_title = None
    # Older versions appended recovered songs and marked them complete without verifying order.
    client.add_playlist_items(client.created[0][0], [client.search("One Artist")[0]["videoId"]])
    assert _settle(t) == 'imported'
    key = f"spotify_library_imported_playlists:{t[1]}"
    states = json.loads(t[0].settings.get_setting(key))
    old = next(iter(states.values()))
    old["complete"] = True
    old.pop("order_verified")
    old.pop("source_video_ids")
    t[0].settings.set_setting(key, json.dumps(states))
    assert _run(t, 101)["playlists_imported"] == 1
    assert _settle(t) == 'confirmed'
    assert _order(t) == ["yt-One", "yt-Two", "yt-Three"]
    assert len(client.created) == 1


@pytest.mark.parametrize("problem", ["handles", "silent-move", "truncated-read"])
def test_unresolved_remote_order_stays_retryable(transfer, monkeypatch, problem):
    t = transfer
    _run(t)
    assert _settle(t) == 'confirmed'
    client = t[3]
    client.failed_title = None
    read = client.get_playlist

    def broken_read(*args, **kwargs):
        detail = read(*args, **kwargs)
        if problem == "handles":
            return {**detail, "tracks": [{**track, "setVideoId": None} for track in detail["tracks"]]}
        return {**detail, "trackCount": len(detail["tracks"]) + 1}

    if problem == "silent-move":
        client.reject_move = True
        assert _run(t, 101)["playlists_imported"] == 1
        assert _state(t)["complete"]
        store, identity, _, _ = t
        playlist, = store.playlists.get_playlists()
        assert store.youtube.reconcile_mirror(playlist.id, {identity: client}) == "pending_update"
        assert _order(t) != ["yt-One", "yt-Two", "yt-Three"]
        client.reject_move = False
        assert _settle(t) == "confirmed"
        assert _run(t, 102)['playlists_skipped'] == 1
    else:
        monkeypatch.setattr(client, "get_playlist", broken_read)
        assert _run(t, 101)["playlists_imported"] == 1
        assert _state(t)["complete"]
        if problem == "handles":
            assert _settle(t) == "pending_handles"
        else:
            with pytest.raises(ValueError):
                _settle(t)
        monkeypatch.setattr(client, "get_playlist", read)
        assert _run(t, 102)["playlists_skipped"] == 1
        assert _settle(t) == "confirmed"
    assert _order(t) == ["yt-One", "yt-Two", "yt-Three"]
    assert len(client.created) == 1
