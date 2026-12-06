import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import pytest
from yt_playlist.core.bridge import Bridge, BridgeError, PreparedNavigation, playback_playlists
from yt_playlist.core.activity import WorkClosing, cancellable_work
from yt_playlist.integrations.youtube_music import YouTubeMusicIAO
from yt_playlist.core.worker_coordinator import URGENT, WorkerCoordinator
from yt_playlist.core.domain_lock import DomainLock


def _run_loop(loop):
    asyncio.set_event_loop(loop)
    loop.run_forever()


@pytest.fixture
def loop():
    lp = asyncio.new_event_loop()
    t = threading.Thread(target=_run_loop, args=(lp,), daemon=True)
    t.start()
    try:
        yield lp
    finally:
        lp.call_soon_threadsafe(lp.stop)
        t.join(timeout=5)
        assert not t.is_alive(), 'Bridge fixture event loop did not stop'
        lp.close()


def test_execute_round_trips_via_sender(loop):
    bridge = Bridge()
    sent = []

    async def send(frame):
        sent.append(frame)
        # Simulate the extension replying on the loop thread.
        bridge.resolve(frame["id"], 200, '{"ok": true}')

    bridge.connect(send, loop)
    status, text = bridge.execute("POST", "https://music.youtube.com/youtubei/v1/browse", {"browseId": "X"})
    assert status == 200
    assert text == '{"ok": true}'
    assert sent[0]["method"] == "POST"
    assert sent[0]["url"].endswith("/browse")
    assert sent[0]["body"] == {"browseId": "X"}


def test_execute_raises_when_not_connected():
    bridge = Bridge()
    with pytest.raises(BridgeError):
        bridge.execute("POST", "https://music.youtube.com/youtubei/v1/browse", {})


@pytest.mark.parametrize('operation', ['read', 'mutation', 'control'])
def test_worker_wait_services_urgent_command_and_consumes_original_reply(loop, store, operation):
    bridge, frames = Bridge(), []
    sent = threading.Event()
    coordinator = WorkerCoordinator(store)

    async def send(frame):
        frames.append(frame)
        sent.set()

    bridge.connect(send, loop)
    access = YouTubeMusicIAO(bridge, min_interval=0)

    def background():
        if operation == 'control':
            return bridge.request_control_sync({'type': 'radio-session'})
        endpoint = 'browse' if operation == 'read' else 'browse/edit_playlist'
        return access.request('POST', 'https://music.youtube.com/youtubei/v1/' + endpoint, {}).json()

    waiting = coordinator.submit(background)
    try:
        assert sent.wait(2)

        def urgent():
            assert not waiting.done(), 'remote reply was released before the urgent command'
            store.settings.set_setting('theme', 'test-priority')
            # An urgent playback command can use its own asyncio work: the
            # suspended Radio wait must not leave an event loop on this thread.
            assert asyncio.run(asyncio.sleep(0, result='playback')) == 'playback'
            return threading.get_ident()

        assert coordinator.submit(urgent, priority=URGENT).result(2) == coordinator._thread.ident
        assert store.settings.get_setting('theme') == 'test-priority'
        assert len(frames) == 1 and not waiting.done()
        bridge.resolve(frames[0]['id'], 200, '{"original":true}')
        expected = (200, '{"original":true}') if operation == 'control' else {'original': True}
        assert waiting.result(2) == expected
        assert len(frames) == 1 and not bridge._pending
    finally:
        bridge.disconnect()
        coordinator.shutdown()
        assert coordinator.join(2)


@pytest.mark.parametrize('lock_kind', ['transaction', 'connection', 'domain'])
def test_background_locked_network_request_is_rejected_before_dispatch(loop, store, lock_kind):
    bridge, frames = Bridge(), []
    coordinator = WorkerCoordinator(store)

    async def send(frame):
        frames.append(frame)

    bridge.connect(send, loop)

    def background():
        if lock_kind == 'transaction':
            store.conn.execute('BEGIN')
            try:
                bridge.execute('POST', 'test', {})
            finally:
                store.conn.rollback()
        else:
            lock = store._connection_lock if lock_kind == 'connection' else DomainLock('test state')
            with lock:
                bridge.execute('POST', 'test', {})

    try:
        with pytest.raises(RuntimeError, match=lock_kind):
            coordinator.submit(background).result(2)
        assert not frames and not bridge._pending
    finally:
        coordinator.shutdown()
        assert coordinator.join(2)


def test_admission_pacing_is_also_an_urgent_handoff(loop):
    import time

    bridge, frames = Bridge(), []
    pacing = threading.Event()
    coordinator = WorkerCoordinator()

    async def send(frame):
        frames.append(frame)
        bridge.resolve(frame['id'], 200, '{}')

    def sleep(delay):
        pacing.set()
        time.sleep(delay)

    bridge.connect(send, loop)
    access = YouTubeMusicIAO(bridge, sleep_fn=sleep, min_interval=0)
    access._next_slot = time.monotonic() + .75
    waiting = coordinator.submit(lambda: access.request('POST',
        'https://music.youtube.com/youtubei/v1/browse', {}))
    try:
        assert pacing.wait(2)
        coordinator.submit(lambda: pytest.fail('request already sent') if frames else None,
                           priority=URGENT).result(.5)
        assert waiting.result(2).status_code == 200 and len(frames) == 1
    finally:
        bridge.disconnect()
        coordinator.shutdown()
        assert coordinator.join(2)


@pytest.mark.parametrize('outcome', ['timeout', 'disconnect', 'reply_during_urgent'])
def test_wait_handoff_preserves_timeout_disconnect_and_arriving_reply(loop, outcome):
    import time

    bridge, frames = Bridge(), []
    sent = threading.Event()
    coordinator = WorkerCoordinator()

    async def send(frame):
        frames.append(frame)
        sent.set()

    bridge.connect(send, loop)
    waiting = coordinator.submit(lambda: bridge.execute('POST', 'mutation', {}, timeout=.2))
    try:
        assert sent.wait(2)

        def urgent():
            if outcome == 'disconnect':
                bridge.disconnect()
            elif outcome == 'reply_during_urgent':
                bridge.resolve(frames[0]['id'], 200, 'confirmed')
                time.sleep(.25)  # Reply arrived in time, even though this command took longer.

        coordinator.submit(urgent, priority=URGENT).result(2)
        if outcome == 'reply_during_urgent':
            assert waiting.result(2) == (200, 'confirmed')
        else:
            with pytest.raises(BridgeError, match='disconnected' if outcome == 'disconnect' else 'timed out'):
                waiting.result(2)
        assert len(frames) == 1 and not bridge._pending
    finally:
        bridge.disconnect()
        coordinator.shutdown()
        assert coordinator.join(2)


@pytest.mark.parametrize('interruption', [None, 'newer_play', 'stopped', 'reconnect'])
def test_prepared_navigation_rechecks_ownership_before_queueing(loop, interruption):
    bridge = Bridge()
    entered, release, prepared, cancelled, delivered = (threading.Event() for _ in range(5))
    sent = []

    def prepare():
        entered.set()
        assert release.wait(3)
        prepared.set()
        return True

    async def send(frame):
        sent.append((frame, prepared.is_set()))
        delivered.set()

    bridge.connect(send, loop)
    intent = bridge.begin_playback_intent()
    frame = {'type': 'navigate', 'url': 'starting-radio'}
    with ThreadPoolExecutor(1) as worker:
        handoff = worker.submit(bridge.send_control, PreparedNavigation(frame, prepare, cancelled.is_set), intent=intent)
        try:
            assert entered.wait(3) and not delivered.is_set()
            if interruption == 'newer_play':
                assert bridge.send_control({'type': 'navigate', 'url': 'newer-play'})
                assert delivered.wait(3)
            elif interruption == 'stopped':
                cancelled.set()
            elif interruption == 'reconnect':
                bridge.connect(send, loop)
        finally:
            release.set()
        if interruption == 'reconnect':
            with pytest.raises(BridgeError) as error:
                handoff.result(3)
            assert error.value.outcome == 'not-dispatched'
        else:
            assert handoff.result(3) == (interruption is None)
    if interruption is None:
        assert delivered.wait(3) and sent == [(frame, True)]
        assert type(sent[0][0]) is dict
    elif interruption == 'newer_play':
        assert sent == [({'type': 'navigate', 'url': 'newer-play'}, False)]
    else:
        assert not sent


@pytest.mark.parametrize('kind', ['radio-session', 'playpause', 'next'])
def test_one_way_controls_reject_an_older_explicit_intent_without_waiting(loop, kind):
    bridge, frames, delivered = Bridge(), [], threading.Event()

    async def send(frame):
        frames.append(frame)
        delivered.set()

    bridge.connect(send, loop)
    older = bridge.begin_playback_intent()
    current = bridge.begin_playback_intent()
    frame = dict(type=kind, videoId='song')
    assert bridge.send_control(frame, intent=older) is False
    assert not frames and not bridge._pending
    assert bridge.send_control(frame, intent=current) is True
    assert delivered.wait(2)
    assert frames == [frame] and 'id' not in frames[0] and not bridge._pending
    # Only a new navigate command advances the intent, not a publication or
    # ordinary control belonging to the existing explicit action.
    assert bridge.current_playback_intent() == current


def test_generated_playlist_handoff_expires_and_paused_player_keeps_its_playlist(loop, monkeypatch):
    from yt_playlist.core import bridge as bridge_module

    bridge = Bridge()
    now = 100.0
    monkeypatch.setattr(bridge_module, 'time', SimpleNamespace(monotonic=lambda: now))

    async def send(frame):
        pass

    bridge.connect(send, loop)
    intent = bridge.begin_playback_intent()
    bridge.hold_playlist_handoff('MIX', intent, 30)
    assert playback_playlists(bridge) == {'MIX'}
    assert bridge.send_control({'type': 'navigate', 'url': 'https://music.youtube.com/watch?list=MIX'}, intent=intent)
    now += bridge_module.PLAYBACK_HANDOFF_S + 1
    assert not playback_playlists(bridge)

    bridge.resumable_player = {'paused': True, 'playlist_ytm_id': 'MIX'}
    assert playback_playlists(bridge) == {'MIX'}
    bridge.disconnect()
    assert not playback_playlists(bridge)


def test_new_connection_dispatches_guarded_next_without_a_capability_or_reply(loop):
    bridge, sent, delivered = Bridge(), [], threading.Event()

    async def send(frame):
        sent.append(frame)
        delivered.set()

    bridge.connect(send, loop)
    bridge.connect(send, loop)
    frame = {'type': 'next', 'videoId': 'song', 'brandId': ''}
    assert bridge.send_control(frame)
    assert delivered.wait(2)
    assert sent == [frame] and not bridge._pending


def test_disconnect_fails_pending(loop):
    bridge = Bridge()
    sent = threading.Event()

    async def send(frame):
        sent.set()  # never resolves; we disconnect instead

    bridge.connect(send, loop)

    result = {}

    def call():
        try:
            bridge.execute("POST", "https://music.youtube.com/youtubei/v1/browse", {}, timeout=5)
        except BridgeError as e:
            result["err"] = str(e)

    t = threading.Thread(target=call)
    t.start()
    try:
        assert sent.wait(1), 'Bridge did not send the pending request'
    finally:
        bridge.disconnect()
        t.join(timeout=5)
    assert not t.is_alive()
    assert "err" in result


def test_stale_disconnect_does_not_tear_down_current_connection(loop):
    # C2: an older connection's teardown (e.g. its finally block running late) must not nuke a
    # newer connection that has since taken over.
    bridge = Bridge()

    async def send_a(frame):
        pass

    async def send_b(frame):
        bridge.resolve(frame["id"], 200, '{"ok": true}')

    conn_a = bridge.connect(send_a, loop)
    conn_b = bridge.connect(send_b, loop)
    assert conn_a != conn_b

    bridge.disconnect(conn_a)
    assert bridge.connected

    status, text = bridge.execute(
        "POST", "https://music.youtube.com/youtubei/v1/browse", {}, timeout=5)
    assert status == 200
    assert text == '{"ok": true}'

    bridge.disconnect(conn_b)
    assert not bridge.connected


def test_sender_failure_finishes_without_waiting_for_timeout_or_replaying(loop):
    bridge = Bridge()
    calls = []
    async def send(frame):
        calls.append(frame)
        raise RuntimeError('private transport detail')
    bridge.connect(send, loop)
    with pytest.raises(BridgeError) as caught:
        bridge.execute('POST', 'https://music.youtube.com/youtubei/v1/playlist/create', {}, timeout=2)
    assert caught.value.outcome == 'uncertain'
    assert 'private' not in str(caught.value)
    assert len(calls) == 1 and not bridge._pending


def test_iao_read_cancellation_releases_pending_and_admission_without_auth_failure(loop):
    bridge = Bridge()
    sent, stop = threading.Event(), threading.Event()
    frames, errors = [], []
    async def send(frame):
        frames.append(frame)
        sent.set()
    bridge.connect(send, loop)
    access = YouTubeMusicIAO(bridge, min_interval=0)
    def read():
        try:
            with cancellable_work(stop.is_set):
                access.request('POST', 'https://music.youtube.com/youtubei/v1/next', {})
        except WorkClosing as error:
            errors.append(error)
    thread = threading.Thread(target=read)
    thread.start()
    try:
        assert sent.wait(1)
        stop.set()
        thread.join(timeout=1)
        assert not thread.is_alive() and len(errors) == 1
        assert len(frames) == 1 and not bridge._pending and access._in_flight == 0
        assert not access.availability().error
    finally:
        stop.set()
        bridge.disconnect()
        thread.join(timeout=1)


def test_iao_dispatched_mutation_drains_before_cancellation_is_reported(loop):
    bridge = Bridge()
    stop = threading.Event()
    frames, completed = [], []
    async def send(frame):
        frames.append(frame)
        stop.set()
        bridge.resolve(frame['id'], 200, '{"status":"STATUS_SUCCEEDED"}')
    bridge.connect(send, loop)
    access = YouTubeMusicIAO(bridge, min_interval=0)
    with pytest.raises(WorkClosing):
        with cancellable_work(stop.is_set):
            response = access.request('POST', 'https://music.youtube.com/youtubei/v1/browse/edit_playlist', {})
            # The domain can publish its write journal before the enclosing
            # cancellation scope exits; the access layer does not replay it.
            completed.append(response.json())
    assert completed == [{'status': 'STATUS_SUCCEEDED'}]
    assert len(frames) == 1 and not bridge._pending and access._in_flight == 0


def test_bridge_timeout_is_uncertain_and_does_not_leave_a_pending_request(loop):
    bridge = Bridge()
    frames = []
    async def send(frame):
        frames.append(frame)  # The extension receives it but no reply returns.
    bridge.connect(send, loop)
    with pytest.raises(BridgeError) as caught:
        bridge.execute('POST', 'https://music.youtube.com/youtubei/v1/playlist/create', {}, timeout=.1)
    assert caught.value.outcome == 'uncertain' and 'timed out' in str(caught.value)
    assert len(frames) == 1 and not bridge._pending


@pytest.mark.parametrize('reconnected', [False, True])
def test_tokenless_native_end_requires_the_dispatched_fresh_output(loop, reconnected):
    import time

    bridge = Bridge()
    delivered = threading.Event()

    async def send(frame):
        delivered.set()

    bridge.connect(send, loop)
    bridge.send_control({'type': 'navigate', 'url': 'https://music.youtube.com/watch?v=first-song',
                         'playbackId': 'current-playback'})
    assert delivered.wait(2)
    if reconnected:
        # Losing telemetry does not end the output or discard the queue's intent.
        bridge.disconnect()
        bridge.connect(send, loop)
    bridge.now_playing = {'video_id': 'first-song', 'playback_id': None, 'output_ready': True}
    bridge.now_playing_seen_at = 0
    bridge.track_ended('first-song', None)
    assert bridge.last_track_end is None
    bridge.now_playing_seen_at = time.monotonic()
    bridge.track_ended('another-song', None)
    bridge.track_ended('first-song', 'stale-playback')
    assert bridge.last_track_end is None
    bridge.track_ended('first-song', None)
    assert bridge.last_track_end == {'sequence': 1, 'video_id': 'first-song', 'playback_id': 'current-playback'}
    bridge.track_ended('first-song', 'current-playback')
    assert bridge.last_track_end['sequence'] == 1
    delivered.clear()
    bridge.send_control({'type': 'navigate', 'url': 'https://music.youtube.com/watch?v=first-song',
                         'playbackId': 'next-playback'})
    assert delivered.wait(2)
    bridge.track_ended('first-song', None)
    assert bridge.last_track_end is None
    bridge.now_playing = {'video_id': 'first-song', 'playback_id': 'next-playback', 'output_ready': True}
    bridge.now_playing_seen_at = time.monotonic()
    bridge.track_ended('first-song', None)
    assert bridge.last_track_end is None
    bridge.track_ended('first-song', 'next-playback')
    assert bridge.last_track_end['sequence'] == 2


def test_alternate_video_end_requires_the_current_navigation_token(loop):
    bridge = Bridge()

    async def send(_frame):
        pass

    bridge.connect(send, loop)
    bridge.send_control({'type': 'navigate', 'url': 'https://music.youtube.com/watch?v=requested',
                         'playbackId': 'current'})
    bridge.observe_player({'video_id': 'alternate', 'playback_id': 'current', 'output_ready': True})
    bridge.track_ended('alternate', 'old')
    bridge.track_ended('alternate', None)
    assert bridge.last_track_end is None
    bridge.track_ended('alternate', 'current')
    assert bridge.last_track_end == {'sequence': 1, 'video_id': 'alternate', 'playback_id': 'current'}
    bridge.track_ended('alternate', 'current')
    assert bridge.last_track_end['sequence'] == 1


def test_delayed_tokenless_end_cannot_finish_later_occurrence_of_same_video(loop):
    bridge = Bridge()

    async def send(_frame):
        pass

    bridge.connect(send, loop)
    url = 'https://music.youtube.com/watch?v=repeat-song'
    bridge.send_control({'type': 'navigate', 'url': url, 'playbackId': 'first-occurrence'})
    bridge.now_playing = {'video_id': 'repeat-song', 'playback_id': None, 'output_ready': True}
    bridge.now_playing_seen_at = bridge._mixed_playback_started_at + 1
    bridge.track_ended('repeat-song', None)
    assert bridge.last_track_end['playback_id'] == 'first-occurrence'

    bridge.send_control({'type': 'navigate', 'url': url, 'playbackId': 'second-occurrence'})
    bridge.now_playing = {'video_id': 'repeat-song', 'playback_id': None, 'output_ready': True}
    bridge.now_playing_seen_at = bridge._mixed_playback_started_at + 1
    bridge.track_ended('repeat-song', None)  # Delayed packet from the first occurrence.

    assert bridge.last_track_end is None
    assert bridge.last_uncertain_end['playback_id'] == 'second-occurrence'
    bridge.track_ended('repeat-song', 'second-occurrence')
    assert bridge.last_track_end['playback_id'] == 'second-occurrence'


def test_observed_output_cannot_confirm_a_later_dispatch(loop):
    bridge = Bridge()

    async def send(_frame):
        pass

    bridge.connect(send, loop)
    bridge.send_control({'type': 'navigate', 'url': 'https://music.youtube.com/watch?v=first-song',
                         'playbackId': 'first'})
    bridge.observe_player({'video_id': 'first-song', 'output_ready': True})
    bridge.send_control({'type': 'navigate', 'url': 'https://music.youtube.com/watch?v=other-song',
                         'playbackId': 'second'})
    bridge.track_ended('first-song', None)
    bridge.track_ended('other-song', None)
    assert bridge.last_track_end is None
    bridge.observe_player({'video_id': 'other-song', 'output_ready': True})
    bridge.observe_player({'video_id': 'other-song', 'output_ready': False})
    bridge.track_ended('other-song', None)
    assert bridge.last_track_end['playback_id'] == 'second'
    # A late duplicate of the ended event cannot move the queue twice.
    bridge.track_ended('other-song', None)
    assert bridge.last_track_end['sequence'] == 1


def test_tokenless_end_is_ambiguous_after_returning_to_an_earlier_video(loop):
    bridge = Bridge()

    async def send(_frame):
        pass

    bridge.connect(send, loop)
    for video_id, playback_id in [('first-song', 'first'), ('other-song', 'other'),
                                  ('first-song', 'return')]:
        bridge.send_control({'type': 'navigate',
                             'url': f'https://music.youtube.com/watch?v={video_id}',
                             'playbackId': playback_id})
    bridge.now_playing = {'video_id': 'first-song', 'playback_id': None, 'output_ready': True}
    bridge.now_playing_seen_at = bridge._mixed_playback_started_at + 1
    bridge.track_ended('first-song', None)

    assert bridge.last_track_end is None
    assert bridge.last_uncertain_end['playback_id'] == 'return'
