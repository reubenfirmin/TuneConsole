"""Targeted regressions for #2275 (On Air stream switch / mirror starvation) and #2276 (desync / empty decks)."""
from copy import deepcopy
from threading import RLock
from types import SimpleNamespace

from yt_playlist.core.activity import Activity
from yt_playlist.core.worker_coordinator import Again
from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.web.background_jobs import BackgroundJobs
from yt_playlist.web.radio_direction_jobs import RadioDirectionJobs
from yt_playlist.web.radio_listening import RadioListening
from tests.test_playlist_mirroring import MirrorClient, _video, settle_mirror
from tests.test_radio_direction_jobs import session as direction_session


def test_mirror_priority_wake_and_dirty_only_prevent_on_air_starvation(store):
    account = store.accounts.upsert_account('main', None, True)
    remote = MirrorClient()
    clean_ids = []
    for i in range(10):
        pid = store.playlists.create_device_playlist(
            f'Clean {i}', [_video(store, f'clean-{i}')], account_id=account, generated=False)
        assert settle_mirror(store.playlists, pid, {account: remote}) == 'confirmed'
        clean_ids.append(pid)

    on_air = store.playlists.create_device_playlist(
        'On Air', [_video(store, 'oa-0'), _video(store, 'oa-1')], account_id=account, generated=True)
    assert on_air > max(clean_ids)
    # Clean playlists are excluded from dirty_only; the unmirrored On Air playlist is included.
    assert store.playlists.repository.mirror_batch(0, 50, dirty_only=True) == [on_air]

    reconciled = []
    orig_reconcile = store.playlists.reconcile_mirror

    def tracked(pid, clients, **kwargs):
        reconciled.append(pid)
        return orig_reconcile(pid, clients, **kwargs)

    store.playlists.reconcile_mirror = tracked
    work = Activity()
    try:
        ctx = SimpleNamespace(store=store, work=work, clients=lambda: {account: remote},
                              now_fn=lambda: 1000.0, setup=None, bridge=SimpleNamespace(connected=True, connection_id=1))
        jobs = BackgroundJobs(ctx)
        # Explicit wake for the high-ID On Air playlist must run immediately on turn 1,
        # without resetting to playlist 1 and scanning clean playlists first.
        jobs.wake('playlist mirror', playlist_id=on_air)
        result = jobs._mirror()
        assert isinstance(result, Again)
        assert reconciled == [on_air]
    finally:
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_empty_alternative_deck_is_treated_as_stale_and_requeued():
    s, listening = direction_session()
    s.directions.slots[0]['tracks'] = []
    slots = s.directions.work_slots(list(s.heard), s.transition)
    assert 0 in slots


def test_publish_direction_preserves_valid_deck_and_requests_repair_when_new_exclusions_empty_plan():
    s, listening = direction_session()
    prior = deepcopy(s.directions.slots[3])
    result = listening.prepare_direction(s, 3, force=True, cancelled=lambda: False)
    assert result.planned.slots[3]['tracks']
    # Simulate all planned songs becoming retired/blocked while the reader was running.
    s.directions.blocked.update(track['key'] for track in result.planned.slots[3]['tracks'])
    published = listening.publish_direction(s, result)
    assert published == (None, 3)
    assert s.directions.slots[3] == prior


def test_update_widens_fallback_before_leaving_alternative_deck_blank():
    s, _listening = direction_session()
    orig_anchor = s.candidates.direction_anchor
    calls = []

    def strict_then_wide(history, other_anchors, *, excluded=(), feedback=None, mix_position=None, **kwargs):
        calls.append((len(other_anchors), mix_position))
        if other_anchors:
            return None
        return orig_anchor(history, [], excluded=excluded, feedback=feedback, mix_position=mix_position, **kwargs)

    s.candidates.direction_anchor = strict_then_wide
    s.directions.slots[3] = None
    s.directions.update_slot(3, list(s.heard), [], s.transition, force=True)
    assert s.directions.slots[3] is not None
    assert s.directions.slots[3]['tracks']
    assert any(anchors == 0 and mix_pos is None for anchors, mix_pos in calls)


def test_native_queue_request_includes_video_id_groups_for_multi_source_recordings(store):
    from tests.test_playlist_mirroring import _video
    from yt_playlist.repos import track_sources
    from yt_playlist.web.native_queue import native_queue_request
    from yt_playlist.web.radio_playback import RadioPlayback

    account = store.accounts.upsert_account('main', None, True)
    e0 = _video(store, 'BpzJgFM78us')
    e1 = _video(store, 'lnHEm3zSGrE')
    store.tracks.upsert_track('Xn37eZ3rTfs', 'Track 1', 'Artist 1', duration_s=180, available=True)
    rec1 = store.tracks.recording_for_source('lnHEm3zSGrE')
    with store.conn:
        track_sources.reassign(store.conn, 'Xn37eZ3rTfs', rec1)

    pid = store.playlists.create_device_playlist(
        'On Air Aliases', [e0, e1], account_id=account, generated=True)
    store.playlists.repository.set_mirror_attempt(pid, store.playlists.device_playlist(pid)['content_hash'],
                                                  {'kind': 'create', 'marker': 'm1'})
    store.playlists.repository.link_mirror(pid, account, 'PL_ALIAS_1', 'm1')

    ctx = SimpleNamespace(store=store, local_music=None)
    req = native_queue_request(ctx, pid)
    assert req is not None
    assert req.video_ids == ('BpzJgFM78us', 'lnHEm3zSGrE')
    assert len(req.video_id_groups) == 2
    assert set(req.video_id_groups[1]) == {'lnHEm3zSGrE', 'Xn37eZ3rTfs'}
    payload = RadioPlayback._payload(req)
    assert 'videoIdGroups' in payload
    assert set(payload['videoIdGroups'][1]) == {'lnHEm3zSGrE', 'Xn37eZ3rTfs'}


def test_mirror_requeues_changed_and_contended_publish_wakes_mirror(store):
    account = store.accounts.upsert_account('main', None, True)
    remote = MirrorClient()
    pid = store.playlists.create_device_playlist(
        'On Air Race', [_video(store, 'r0'), _video(store, 'r1')], account_id=account, generated=True)
    store.playlists.create_first_mirror(pid, {account: remote})

    outcomes = iter(['changed', 'confirmed'])
    orig_reconcile = store.playlists.reconcile_mirror

    def scripted(playlist_id, clients, **kwargs):
        result = next(outcomes)
        if result == 'confirmed':
            while (res := orig_reconcile(playlist_id, clients, **kwargs)) == 'pending_update':
                pass
            return res
        return result

    store.playlists.reconcile_mirror = scripted
    work = Activity()
    try:
        ctx = SimpleNamespace(store=store, work=work, clients=lambda: {account: remote},
                              now_fn=lambda: 1000.0, setup=None, bridge=SimpleNamespace(connected=True, connection_id=1))
        jobs = BackgroundJobs(ctx)
        assert jobs._mirror() == Again(0)
        assert list(jobs._mirror_priority) == [pid]
        assert jobs._dirty_mirror_cursor == 0
        assert jobs._mirror() == Again(0)
        assert list(jobs._mirror_priority) == []
    finally:
        work.coordinator.shutdown()
        assert work.coordinator.join(5)

    woken = []
    store.playlists.wake = woken.append
    store.playlists._mirroring.add(pid)
    try:
        assert store.playlists.publish_membership(pid, {account: remote})
    finally:
        store.playlists._mirroring.remove(pid)
    assert woken == [pid]


