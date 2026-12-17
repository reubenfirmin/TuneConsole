"""Regression checks for #2172 scheduled mirror handling of uncertain remote actions."""
import logging
from types import SimpleNamespace
import pytest

from tests.conftest import FakeClient
from yt_playlist.controllers.actions import UncertainRemoteOutcomeError
from yt_playlist.core.worker_coordinator import Again
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('edited', [True, False], ids=['pending-edits', 'ordinary-scan'])
def test_metadata_only_playlist_does_not_block_later_mirrors(
        file_backed_store, monkeypatch, caplog, edited):
    from tests.test_playlist_mirroring import MirrorClient, _video, settle_mirror
    from yt_playlist.integrations.youtube_music_errors import PlaylistBrowseShell
    from yt_playlist.util.retry import with_retry
    from yt_playlist.web import background_jobs

    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    client = MirrorClient()
    clients = {account: client}
    playlists = []
    for title in ('First', 'Second'):
        pid = store.playlists.create_device_playlist(title, [_video(store, 'one')], account_id=account)
        assert settle_mirror(store.youtube, pid, clients) == 'confirmed'
        if edited:
            saved = store.playlists.device_playlist(pid)
            store.playlists.edit_device_playlist(pid, saved['content_hash'], 'append',
                                                 added=[_video(store, 'two')])
        playlists.append(pid)

    first, second = playlists
    first_remote, second_remote = client.playlists
    jobs = create_app(store, lambda: clients, background_work=False).state.ctx.background_jobs
    clock = [1000.]
    monkeypatch.setattr(background_jobs, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setitem(with_retry.__kwdefaults__, 'sleep', lambda _: None)
    read = client.get_playlist
    reads = []

    def read_playlist(remote, limit=None):
        reads.append(remote)
        if remote == first_remote:
            raise PlaylistBrowseShell('playlist', 'browse returned only page metadata', {}, 1)
        return read(remote, limit=limit)

    def videos(remote):
        return [t['videoId'] for t in client.playlists[remote]['tracks']]

    monkeypatch.setattr(client, 'get_playlist', read_playlist)
    baseline = store.youtube.mirror_state(first)['mirror_baseline']
    assert jobs._mirror() == Again(0 if edited else 1)
    assert reads == [first_remote] * 3
    assert any(f'playlist={first}' in r.message and f'account={account}' in r.message
               and first_remote in r.message and 'First' in r.message for r in caplog.records)
    assert jobs._mirror() == Again(0 if edited else 1)
    assert second_remote in reads
    assert videos(second_remote) == (['one', 'two'] if edited else ['one'])
    assert videos(first_remote) == ['one']
    assert store.youtube.mirror_state(first)['mirror_baseline'] == baseline
    assert jobs._mirror() is None
    assert reads.count(first_remote) == 3

    monkeypatch.setattr(client, 'get_playlist', read)
    if edited:
        clock[0] += background_jobs.MIRROR_RETRY_COOLDOWN_S
        assert jobs._mirror() == Again(0)
        assert videos(first_remote) == videos(second_remote) == ['one', 'two']
        assert client.writes == 4
    else:
        jobs.wake('playlist mirror', playlist_id=first)
        assert jobs._mirror() == Again(0)
        assert first not in jobs._mirror_retry_at
    assert client.creations == 2


def _make_uncertain_playlist(store, account, remote_id, title):
    store.tracks.upsert_track('vid1', 'Song One', 'Artist', duration_s=180)
    detail = store.tracks.track_detail('vid1')
    pid = store.playlists.create_device_playlist(
        title, [(detail['id'], detail['recording_id'], detail['identity_key'])], account_id=account
    )
    store.conn.execute(
        "UPDATE playlist_scopes SET provider_playlist_id=? "
        "WHERE id=(SELECT playlist_scope_id FROM playlists WHERE id=?)",
        (remote_id, pid),
    )
    store.conn.execute(
        "UPDATE playlists SET local_revision=local_revision+1 WHERE id=?",
        (pid,),
    )
    store.conn.commit()
    return pid


def test_scheduled_mirror_defers_uncertain_playlist_and_continues_to_next(file_backed_store, caplog):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    blocked_pid = _make_uncertain_playlist(store, account, 'PL_BLOCKED', 'Blocked Playlist')
    healthy_pid = _make_uncertain_playlist(store, account, 'PL_HEALTHY', 'Healthy Playlist')

    # Record an uncertain prior remote action on PL_BLOCKED.
    original_guard = store.youtube.require_known_remote

    def guard(acc, remote):
        if remote == 'PL_BLOCKED':
            raise UncertainRemoteOutcomeError(
                'The prior remote outcome is unknown; reconcile it before another write',
                account=acc, remote=remote, action_id=42,
            )
        return original_guard(acc, remote)

    store.youtube.require_known_remote = guard

    seen = []

    class MirrorClient(FakeClient):
        def get_playlist(self, pid, limit=None):
            seen.append(pid)
            return {
                'id': pid, 'title': 'Healthy Playlist', 'trackCount': 1,
                'tracks': [{'videoId': 'vid1', 'setVideoId': 'sv1', 'title': 'Song One',
                            'artists': [{'name': 'Artist'}], 'duration_seconds': 180}],
            }

    client = MirrorClient()

    # Direct call without defer_uncertain still raises ValueError and touches nothing.
    with pytest.raises(UncertainRemoteOutcomeError):
        store.youtube.reconcile_mirror(blocked_pid, {account: client})
    assert seen == []

    app = create_app(store, lambda: {account: client}, background_work=False)
    jobs = app.state.ctx.background_jobs
    jobs._dirty_mirror_cursor = 0
    jobs._mirror_cursor = 0

    with caplog.at_level(logging.INFO, logger='yt_playlist.controllers.youtube'):
        # First scheduled turn hits blocked_pid: defers cleanly and logs context.
        first = jobs._mirror()
        assert isinstance(first, Again)
        assert jobs._dirty_mirror_cursor == blocked_pid
        assert 'PL_BLOCKED' not in seen
        assert any('playlist=' + str(blocked_pid) in r.message and 'action=42' in r.message
                   for r in caplog.records)

        # Next scheduled turn advances to healthy_pid and mirrors it normally.
        second = jobs._mirror()
        assert isinstance(second, Again)
        assert jobs._dirty_mirror_cursor == healthy_pid
        assert 'PL_HEALTHY' in seen
        assert 'PL_BLOCKED' not in seen


def test_scheduled_mirror_defers_youtube_unavailable_without_advancing_cursor_or_traceback(file_backed_store, caplog):
    from yt_playlist.integrations.youtube_music import YouTubeMusicUnavailable

    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    pid = _make_uncertain_playlist(store, account, 'PL_OUTAGE', 'Outage Playlist')

    now = [1000.0]

    class OutageClient(FakeClient):
        def get_playlist(self, remote_id, limit=None):
            raise YouTubeMusicUnavailable('YouTube Music HTTP 503', retry_at=now[0] + 45.0)

    app = create_app(store, lambda: {account: OutageClient()}, now_fn=lambda: now[0], background_work=False)
    jobs = app.state.ctx.background_jobs
    jobs._dirty_mirror_cursor = 0
    jobs._mirror_cursor = 0

    with caplog.at_level(logging.INFO, logger='yt_playlist.web.background_jobs'):
        result = jobs._mirror()

    assert isinstance(result, Again)
    assert result.after == pytest.approx(45.0)
    # Cursor stays before pid so the same playlist is retried once YouTube recovers.
    assert jobs._dirty_mirror_cursor == 0
    assert jobs._mirror_cursor == 0
    records = [r for r in caplog.records if 'Playlist mirror deferred' in r.getMessage()]
    assert len(records) == 1
    assert records[0].exc_info is None
    executions = [r for r in app.state.ctx.work.executions.records() if r['job'] == 'playlist_mirror']
    assert executions and executions[-1]['status'] == 'deferred'
