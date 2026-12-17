"""Regression tests for #2684: idle overnight worker churn across feedback, radio, mirror, and bundles."""
import logging
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from tests.test_browser_listening_duration import durations, measurement, setup_listen
from tests.test_radio_queue_rotation import _start, queue_radio, rotation_library, silent_extension  # noqa: F401
from yt_playlist.composition import playback_feedback
from yt_playlist.core.activity import Activity
from yt_playlist.core.worker_coordinator import Again, WorkerCoordinator
from yt_playlist.rec import recording_ranking
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.repos.music_api import MusicAPIRepo
from yt_playlist.web.background_jobs import BackgroundJobs, CLEAN_MIRROR_SCAN_INTERVAL_S, MIRROR_RETRY_COOLDOWN_S


def test_2684_paused_extension_does_not_repeat_identical_listening_frames():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js required for sensor test')
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
let now = 0;
const handlers = new Map(), messages = [];
const video = {paused:false, ended:false, seeking:false, muted:false, volume:1,
  readyState:4, currentTime:0, playbackRate:1, duration:400,
  addEventListener:(name, fn) => handlers.set(name, fn), removeEventListener:() => {}};
const player = {getVideoData:() => ({video_id:'vid-1'}), getPlaylistId:() => 'PL',
  getCurrentTime:() => video.currentTime};
const window = {postMessage:m => messages.push(m), addEventListener:() => {}, removeEventListener:() => {},
  ytcfg:{get:key => key === 'LOGGED_IN' ? true : 'brand'}};
let poll;
const context = {window, navigator:{}, URL, performance:{now:() => now}, Date:{now:() => now},
  document:{querySelector:s => s === 'video' ? video : s === '#movie_player' ? player : null},
  setInterval:fn => {poll=fn;return 1;}, clearInterval:() => {}};
vm.runInNewContext(fs.readFileSync('extension/nowplaying_main.js', 'utf8'), context);
now += 2000; video.currentTime += 2; poll();
video.paused = true; handlers.get('pause')({isTrusted:true});
const countAfterPause = messages.filter(m => m.__tcPlayer?.kind === 'listening').length;
for (let i = 0; i < 5; i++) { now += 24000; poll(); }
assert.equal(messages.filter(m => m.__tcPlayer?.kind === 'listening').length, countAfterPause);
"""
    res = subprocess.run([node, '-e', script], text=True, capture_output=True, check=False)
    assert res.returncode == 0, res.stderr


def test_2684_duplicate_browser_duration_does_not_write_play_events(store):
    setup_listen(store, 'listen-1', at=1000)
    assert measurement(store, 4.0, listen_id='listen-1', at=1004)
    assert playback_feedback.drain(store) == 2
    assert durations(store) == [4.0]
    changes_before = store.conn.total_changes
    assert store.history.record_browser_duration(1, 'video', 'listen-1', 4.0, audible=True) is False
    assert store.history.record_browser_duration(1, 'video', 'listen-1', 2.0, audible=True) is False
    assert store.conn.total_changes == changes_before


def test_2684_idle_radio_ignores_unrelated_writes_and_avoids_member_sources(queue_radio, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr('yt_playlist.web.radio_monitor.time.monotonic', lambda: clock[0])
    h = queue_radio
    _start(h)
    s = h.radio.session
    s.seen_menus.add('visible')
    s.candidates_checked_at = float('inf')

    # First pass warms state and verifies feedback uses mirror_header (no member_sources query).
    member_source_calls = []
    orig_member_sources = MusicAPIRepo.member_sources

    def spy_member_sources(self, *args, **kwargs):
        member_source_calls.append(args)
        return orig_member_sources(self, *args, **kwargs)

    monkeypatch.setattr(MusicAPIRepo, 'member_sources', spy_member_sources)

    s.metadata_checked_at = 0
    s.feedback_checked_at = 0
    h.radio._maintain_recordings(s)
    assert member_source_calls == []

    # Unrelated write + advancing wall clock/monotonic without dirty events stays quiet.
    account_id = h.store.accounts.upsert_account('Main', None, True)
    with h.store.conn:
        h.store.conn.execute(
            "INSERT INTO recordings(identity_key,title,artist,last_enriched_at) VALUES ('unrelated|art','Unrelated','Art',100.0)"
        )
        h.store.conn.execute(
            "INSERT INTO playback_feedback_receipts VALUES ('cap-1', ?, 'player', 100.0, 1)",
            (account_id,),
        )

    preparation_calls = []
    orig_fb = h.radio.preparation.feedback
    orig_meta = h.radio.preparation.metadata
    monkeypatch.setattr(h.radio.preparation, 'feedback', lambda *a, **kw: (preparation_calls.append('fb'), orig_fb(*a, **kw))[1])
    monkeypatch.setattr(h.radio.preparation, 'metadata', lambda *a, **kw: (preparation_calls.append('meta'), orig_meta(*a, **kw))[1])

    clock[0] += 10.0
    h.radio.ctx.now_fn = lambda: 1_000_000.0
    assert h.radio._maintain_recordings(s) is False
    assert preparation_calls == []

    # Event-driven dirty signals wake only the targeted refresh path.
    h.radio.notify_feedback()
    clock[0] += 10.0
    h.radio._maintain_recordings(s)
    assert preparation_calls == ['fb']

    preparation_calls.clear()
    h.radio.notify_metadata(['unrelated|art'])
    clock[0] += 10.0
    assert h.radio._maintain_recordings(s) is False
    assert preparation_calls == []

    h.radio.notify_metadata([s.tracks[0]['key']])
    clock[0] += 10.0
    h.radio._maintain_recordings(s)
    assert preparation_calls == ['meta']


def test_2684_dormant_restore_and_idle_or_unrelated_playback_do_not_keep_monitor_live(queue_radio, monkeypatch):
    from yt_playlist.web import radio_monitor
    from yt_playlist.web.radio_session import PlaylistRadio

    clock = [500.0]
    monkeypatch.setattr(radio_monitor.time, 'monotonic', lambda: clock[0])
    h = queue_radio
    _start(h)
    original = h.radio.session
    vid = original.tracks[0]['video_id']
    h.radio._persist(original)
    h.radio.work.command(h.radio.stop_workers)

    restored = PlaylistRadio(h.radio.ctx)
    h.radio.ctx.radio = restored
    state = restored.join()
    assert state['active'] is True
    assert restored.session.monitoring is False

    # Past pause grace with no bridge playback, monitor exits immediately before maintenance.
    maintain_calls = []
    monkeypatch.setattr(restored, '_maintain_recordings', lambda s: maintain_calls.append(s) or False)
    gen = restored._monitor_recordings(restored.session)
    assert next(gen) == 2
    with pytest.raises(StopIteration):
        next(gen)
    assert maintain_calls == []

    # Cold restore with unrelated playback on bridge is non-live immediately (last_active_at == 0.0).
    seen = clock[0]
    h.bridge.observe_player({'video_id': 'completely-unrelated', 'paused': False, 'ended': False}, seen_at=seen)
    try:
        assert radio_monitor.is_playback_live(restored, restored.session, now=clock[0]) is False
    finally:
        assert h.bridge.expire_now_playing(seen)

    # Resuming a session video wakes monitoring; sustained unrelated playback expires grace.
    restored.note_live_playback({'videoId': vid, 'paused': False})
    assert restored.session.monitoring is True
    restored.work.command(restored.stop_workers)
    seen = clock[0]
    h.bridge.observe_player({'video_id': 'completely-unrelated', 'paused': False, 'ended': False}, seen_at=seen)
    try:
        clock[0] += radio_monitor.IDLE_MONITOR_GRACE_S + 1.0
        assert radio_monitor.is_playback_live(restored, restored.session, now=clock[0]) is False
    finally:
        assert h.bridge.expire_now_playing(seen)


def test_2684_playlist_mirror_backs_off_exponentially_on_repeated_conflict(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr('yt_playlist.web.background_jobs.time.monotonic', lambda: clock[0])
    ctx = SimpleNamespace(
        store=SimpleNamespace(youtube=SimpleNamespace(
            mirror_batch=lambda after, limit, dirty_only=False: [1] if dirty_only and after < 1 else [],
            reconcile_mirror=lambda pid, _c, defer_uncertain=True: 'conflict',
        )),
        clients=lambda: {},
        now_fn=lambda: clock[0],
        work=SimpleNamespace(
            schedule=lambda *a, **kw: None,
            run_worker=lambda _name, fn: fn(),
            accepting=True,
            coordinator=SimpleNamespace(writer=object()),
        ),
    )
    jobs = BackgroundJobs(ctx)

    assert jobs._mirror() == Again(0)
    assert jobs._mirror_retry_at[1] == clock[0] + MIRROR_RETRY_COOLDOWN_S

    clock[0] += MIRROR_RETRY_COOLDOWN_S
    jobs._dirty_mirror_cursor = 0
    assert jobs._mirror() == Again(0)
    assert jobs._mirror_retry_at[1] == clock[0] + MIRROR_RETRY_COOLDOWN_S * 2

    clock[0] += MIRROR_RETRY_COOLDOWN_S * 2
    jobs._dirty_mirror_cursor = 0
    assert jobs._mirror() == Again(0)
    assert jobs._mirror_retry_at[1] == min(
        clock[0] + CLEAN_MIRROR_SCAN_INTERVAL_S,
        clock[0] + MIRROR_RETRY_COOLDOWN_S * 4,
    )

    # Explicit wake resets the exponential backoff.
    jobs.wake('playlist mirror', playlist_id=1)
    assert 1 not in jobs._mirror_non_progress_runs
    assert 1 not in jobs._mirror_retry_at


def test_2684_rank_recordings_skips_bundles_batch_without_sweep_or_first_pass(file_backed_store, monkeypatch):
    store = file_backed_store
    activity = Activity()
    activity.coordinator.shutdown()
    assert activity.coordinator.join(5)
    activity.coordinator = WorkerCoordinator(writer=store)
    ctx = SimpleNamespace(store=store, now_fn=lambda: 1000.0, logger=logging.getLogger('test'), work=activity)
    worker = RecWorker(ctx, enabled=False)
    monkeypatch.setattr(worker, '_accepting', lambda: True)
    batch_calls = []
    monkeypatch.setattr(recording_ranking, 'run_batch', lambda *a, **kw: (batch_calls.append(True), False)[1])
    monkeypatch.setattr(worker._group_rankings, 'run', lambda *a, **kw: False)
    monkeypatch.setattr(worker._vibe_readiness, 'run', lambda *a, **kw: False)

    try:
        # First pass runs run_batch once.
        assert activity.coordinator.submit(worker._rank_recordings, key='rec: recording rankings').result(5) == Again(60)
        assert len(batch_calls) == 1

        # Simulate unrelated table write bumping db_epoch without touching rank/group/readiness deps.
        account_id = store.accounts.upsert_account('Main', None, True)
        with store.conn:
            store.conn.execute(
                "INSERT INTO playback_feedback_receipts VALUES ('unrelated', ?, 'player', 1.0, 1)",
                (account_id,),
            )
        worker._rank_db_epoch = None
        assert activity.coordinator.submit(worker._rank_recordings, key='rec: recording rankings').result(5) == Again(300)
        assert len(batch_calls) == 1
    finally:
        activity.coordinator.shutdown()
        assert activity.coordinator.join(5)
