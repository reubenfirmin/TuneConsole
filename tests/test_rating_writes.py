"""Explicit intents remain ordered through retries and native reconciliation."""
from concurrent.futures import ThreadPoolExecutor
import asyncio
import threading

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.test_rating_capture import eventually
from yt_playlist.core import playback_feedback
from yt_playlist.library import ratings
from yt_playlist.library.ops import PlaylistOps
from yt_playlist.web.app import create_app


@pytest.mark.parametrize("outcome", ["success", "retry", "rejected", "lost_reply"])
def test_operations_instances_order_same_video_and_allow_unrelated_work(store, monkeypatch, outcome):
    main = store.accounts.upsert_account("Main", None, True)
    other = store.accounts.upsert_account("Other", "other", False)
    entered, release, queued = threading.Event(), threading.Event(), threading.Event()
    calls, remote = [], {}
    attempts = 0

    class Client(FakeClient):
        def rate_song(self, video_id, status):
            nonlocal attempts
            calls.append((video_id, status))
            if video_id == "song" and status == "LIKE":
                attempts += 1
                entered.set()
                assert release.wait(5)
                if outcome == "rejected":
                    return {"status": "STATUS_FAILED"}
                remote[video_id] = status
                if outcome == "lost_reply" or (outcome == "retry" and attempts < 3):
                    raise TimeoutError("rating response lost")
            remote[video_id] = status
            return {"status": "STATUS_SUCCEEDED"}

    client = Client()
    original = ratings.with_retry
    monkeypatch.setattr(ratings, "with_retry", lambda fn: original(fn, sleep=lambda _: None))
    ops = lambda: PlaylistOps(store, lambda: {main: client}, lambda: 100)

    def unlike():
        queued.set()
        return ops().set_rating("song", "INDIFFERENT")

    with ThreadPoolExecutor(max_workers=4) as pool:
        first = pool.submit(ops().set_rating, "song", "LIKE")
        try:
            assert entered.wait(5)
            last = pool.submit(unlike)
            assert queued.wait(5)
            pool.submit(ops().set_rating, "different", "LIKE").result(timeout=5)
            pool.submit(ratings.set_rating, store, other, "song", "DISLIKE", FakeClient(), 100).result(timeout=5)
            assert ("song", "INDIFFERENT") not in calls
        finally:
            release.set()
        if outcome in ("rejected", "lost_reply"):
            with pytest.raises((ValueError, TimeoutError)):
                first.result(timeout=5)
        else:
            first.result(timeout=5)
        last.result(timeout=5)
    assert calls[-1] == ("song", "INDIFFERENT")
    assert remote["song"] == "INDIFFERENT"
    playback_feedback.drain(store)
    assert store.tracks.item_rating(main, "song") == {
        "status": "INDIFFERENT", "source": "api", "observed_at": 100}
    assert store.tracks.item_rating(other, "song")["status"] == "DISLIKE"


def test_native_reconciliation_holds_the_turn_and_late_confirmation_clock_cannot_reject_final_intent(store):
    owner = store.accounts.upsert_account("Main", None, True)
    entered, release, second_sent = threading.Event(), threading.Event(), threading.Event()
    client = FakeClient()
    original = client.rate_song

    def rate(video, status):
        if status == "INDIFFERENT":
            second_sent.set()
        return original(video, status)

    client.rate_song = rate

    def native(account_id):
        entered.set()
        assert release.wait(5)
        ratings.record_confirmed(store, account_id, "song", "LIKE", 200)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(ratings.set_rating, store, owner, "song", "LIKE", client, 100,
                            after_confirmed=native)
        try:
            assert entered.wait(5)
            last = pool.submit(ratings.set_rating, store, owner, "song", "INDIFFERENT", client, 110)
            assert not second_sent.wait(.1)
        finally:
            release.set()
        first.result(timeout=5)
        last.result(timeout=5)
    assert client.rated == [("song", "LIKE"), ("song", "INDIFFERENT")]
    playback_feedback.drain(store)
    assert store.tracks.item_rating(owner, "song") == {
        "status": "INDIFFERENT", "source": "api", "observed_at": 200}


def test_failed_player_mirror_cannot_report_a_confirmed_rating_as_rejected(store):
    owner = store.accounts.upsert_account("Main", None, True)
    ops = PlaylistOps(store, lambda: {owner: FakeClient()}, lambda: 100)

    def failed(account_id):
        raise TimeoutError("Native thumb response lost")

    assert ops.set_rating("song", "LIKE", after_confirmed=failed) == {
        "likeStatus": "LIKE", "player_error": "Native thumb response lost"}
    playback_feedback.drain(store)
    assert store.tracks.item_rating(owner, "song")["status"] == "LIKE"


@pytest.mark.parametrize('failed_at', ['provider', 'player'])
def test_rating_http_boundary_keeps_diagnostics_in_logs_and_reports_confirmation(store, monkeypatch, caplog, failed_at):
    owner = store.accounts.upsert_account('Main', None, True)
    diagnostic = 'internal-diagnostic-879: provider/native response lost'
    remote, commands = FakeClient(), []
    if failed_at == 'provider':
        def fail(video, status):
            raise ValueError(diagnostic)
        monkeypatch.setattr(remote, 'rate_song', fail)

    async def control(frame, timeout=10):
        commands.append(frame)
        raise ValueError(diagnostic)

    app = create_app(store, lambda: {owner: remote}, now_fn=lambda: 100, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        bridge = app.state.ctx.bridge
        bridge._send = control
        bridge.now_playing = {'video_id': 'song'}
        bridge.request_control = control
        bridge._loop = client.portal.call(asyncio.get_running_loop)
        response = client.post('/now-playing/rate', json={
            'videoId': 'song', 'action': 'like', 'likeStatus': 'LIKE'})
        assert response.status_code == 200 and response.json() == {'ok': True}
        eventually(lambda: diagnostic in caplog.text)
        eventually(lambda: (store.tracks.item_rating(owner, 'song') or {}).get('status') == 'LIKE')
        assert remote.rated == ([('song', 'LIKE')] if failed_at == 'player' else [])
        assert len(commands) == (1 if failed_at == 'player' else 0)
        assert bool(list(store.choice_capture.file.rows(kind='recording_rating'))) == (failed_at == 'provider')


def test_held_native_control_cannot_block_http_or_newer_local_intent(store):
    owner = store.accounts.upsert_account("Main", None, True)
    remote = FakeClient()

    entered = threading.Event()
    native = []
    app = create_app(store, lambda: {owner: remote}, now_fn=lambda: 100, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        release = client.portal.call(asyncio.Event)

        async def control(payload, timeout):
            native.append(payload)
            if payload['likeStatus'] == 'LIKE':
                entered.set()
                await release.wait()
            return 200, '{"ok":true}'

        bridge = app.state.ctx.bridge
        bridge._send = control
        bridge.now_playing = {'video_id': 'song'}
        bridge.request_control = control
        bridge._loop = client.portal.call(asyncio.get_running_loop)
        payload = {'action': 'like', 'videoId': 'song', 'likeStatus': 'LIKE'}
        try:
            assert client.post('/now-playing/rate', json=payload).json() == {'ok': True}
            assert entered.wait(5)
            assert client.post('/now-playing/rate', json={**payload, 'likeStatus': 'INDIFFERENT'}).json() == {'ok': True}
            eventually(lambda: (store.tracks.item_rating(owner, 'song') or {}).get('status') == 'INDIFFERENT')
            assert remote.rated == [('song', 'LIKE')]
        finally:
            client.portal.call(release.set)
        eventually(lambda: [p['likeStatus'] for p in native] == ['LIKE', 'INDIFFERENT'])
        assert all(p['videoId'] == 'song' and not p['skip'] for p in native)
        assert remote.rated == [('song', 'LIKE'), ('song', 'INDIFFERENT')]
