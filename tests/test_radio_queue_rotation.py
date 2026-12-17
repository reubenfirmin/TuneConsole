"""App queue slots rotate On Air independently of YouTube observations."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from tests.home_fixture_support import returning_listener
from tests.prepared_fixture_support import prepared_template
from tests.store_fixture_support import consumer_schema
from tests.test_playlist_mirroring import MirrorClient
from tests.test_radio_one_way_launch import _wait_for, silent_extension  # noqa: F401
from yt_playlist.web.app import create_app


def _seed_rotation_library(store):
    returning_listener(store, 'radio')
    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_tracks_batch([
        dict(video_id=f'rotation-{index:03d}', title=f'Rotation song {index}',
             artist=f'Rotation artist {index}', duration_s=180, available=True)
        for index in range(96)
    ])
    return account, store.radio_catalog.starter_library_tracks(600)


@pytest.fixture(scope='session')
def rotation_library(tmp_path_factory):
    database = tmp_path_factory.mktemp('rotation-library') / 'library.db'
    with consumer_schema() as schema, prepared_template(schema, _seed_rotation_library, database=database) as template:
        yield template


@pytest.fixture
def queue_radio(store, monkeypatch, silent_extension, rotation_library):
    account, pool = rotation_library.restore(store)
    provider = MirrorClient()
    bridge, frames = silent_extension
    app = create_app(store, lambda: {account: provider}, bridge=bridge, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        acknowledgements = Mock()
        monkeypatch.setattr(bridge, 'request_control', acknowledgements)
        monkeypatch.setattr(bridge, 'request_control_sync', acknowledgements)
        harness = SimpleNamespace(client=client, radio=radio, bridge=bridge, frames=frames,
            store=store, pool=pool, acknowledgements=acknowledgements)
        yield harness
        acknowledgements.assert_not_called()
        assert bridge.now_playing is None and bridge.now_playing_seen_at is None
        assert bridge._pending == {}
        assert store.history.play_events_since(0) == []


def _start(h, *, seed=0, launch='rotation-launch'):
    response = h.client.post('/radio/start', json={
        'recording_key': h.pool[seed]['key'], 'seed_playback_id': 'b' * 32,
        'launch_id': launch})
    assert response.status_code == 200
    result = response.json()
    assert result['ok'], result
    _settled(h, position=-1)
    return result


def _saved(h):
    return h.store.playlists.device_playlist(h.radio.session.local_id)


def _settled(h, *, position):
    def ready():
        s = h.radio.session
        if s.position != position or len(_saved(h)['entries']) != max(0, position) + 3:
            return False
        if (s.directions.pending or s.directions_worker_active
                or any(branch is None or len(branch['tracks']) != 6 for branch in s.directions.slots)):
            return False
        expected = [track['video_id'] for track in s.tracks]
        return any(frame.get('type') == 'radio-session' and frame.get('videoIds') == expected
                   for frame in h.frames)

    _wait_for(ready, f'App slot {position} did not settle its queue and four streams', timeout=15)
    assert h.radio.work.wait(5)
    asyncio.run_coroutine_threadsafe(asyncio.sleep(0), h.bridge._loop).result(3)


def _slot(h, position):
    return {'episode_id': h.radio.session.episode_id,
            'occurrence_id': _saved(h)['entries'][position]['id']}


def _rotate(h, position):
    response = h.client.post('/radio/rotate', json=_slot(h, position))
    assert response.status_code == 200
    assert response.json()['ok'], response.json()
    return response


def test_passive_earlier_slots_cannot_rewind_but_deliberate_replay_can(queue_radio):
    h = queue_radio
    _start(h)
    for position in range(11):
        _rotate(h, position)
        _settled(h, position=position)
    s = h.radio.session
    heard = deepcopy(s.heard)
    for position in range(1, 9):
        result = h.client.post('/radio/rotate', json={**_slot(h, position), 'forward_only': True})
        assert result.json() == {'ok': True, 'changed': False}
    assert s.position == 10 and s.heard == heard
    replay = h.client.post('/radio/resume', json={
        'playlist_id': s.local_id, 'episode_id': s.episode_id, 'position': 1}).json()
    assert replay['ok'] and replay['entries'][0]['radio']['position'] == 1
    _rotate(h, 1)
    assert s.position == 1


def test_app_slot_rotations_append_and_refill_with_staggered_expiry(queue_radio, monkeypatch):
    h, prepared = queue_radio, []
    prepare = h.radio.listening.prepare_direction

    def capture(session, slot, **kwargs):
        transition = session.transition
        result = prepare(session, slot, **kwargs)
        prepared.append((transition, slot))
        return result

    monkeypatch.setattr(h.radio.listening, 'prepare_direction', capture)
    _start(h)
    s = h.radio.session
    active = s.directions.active
    source_id = s.directions.slots[active]['id']
    _rotate(h, 0)
    _settled(h, position=0)
    initial_deadlines = dict(s.directions.decay)
    assert sorted(initial_deadlines.values()) == [3, 4, 5]
    prefix = deepcopy(_saved(h)['entries'])

    for position in range(1, 6):
        before = [branch['id'] for branch in s.directions.slots]
        _rotate(h, position)
        _settled(h, position=position)
        saved = _saved(h)
        assert saved['entries'][:len(prefix)] == prefix
        prefix = deepcopy(saved['entries'])
        assert len(saved['entries']) == position + 3
        assert s.transition == position and s.furthest == position
        assert s.directions.active == active
        assert s.directions.slots[active]['id'] == source_id
        assert (position, active) in prepared
        # Saved successors belong at the front of the replenished source;
        # consumed recordings must not reappear as tentative future songs.
        assert [track['key'] for track in s.directions.slots[active]['tracks'][:2]] == [
            track['key'] for track in s.tracks[position + 1:position + 3]]
        assert not {track['key'] for track in s.tracks[:position + 1]}.intersection(
            track['key'] for track in s.directions.slots[active]['tracks'])
        assert s.directions.decay == {
            slot: deadline + 3 if deadline <= position else deadline
            for slot, deadline in initial_deadlines.items()}
        expired = [slot for slot, deadline in initial_deadlines.items() if deadline == position]
        for slot in expired:
            assert s.directions.slots[slot]['id'] != before[slot]
            assert (position, slot) in prepared
        assert h.bridge.now_playing is None


def test_duplicate_wrong_and_replaced_session_slots_do_not_rotate(queue_radio, monkeypatch):
    h = queue_radio
    _start(h)
    old = _slot(h, 0)
    _rotate(h, 0)
    _settled(h, position=0)
    prepare = Mock(wraps=h.radio.listening.prepare_direction)
    monkeypatch.setattr(h.radio.listening, 'prepare_direction', prepare)
    saved, transition = deepcopy(_saved(h)), h.radio.session.transition
    source = deepcopy(h.radio.session.directions.slots)
    for body in (old, {**old, 'episode_id': 'unrelated-episode'},
                 {**old, 'occurrence_id': 2**62}):
        assert h.client.post('/radio/rotate', json=body).status_code == 200
    assert h.radio.work.wait(5)
    assert _saved(h) == saved and h.radio.session.transition == transition
    assert h.radio.session.directions.slots == source
    prepare.assert_not_called()

    _start(h, seed=1, launch='replacement-rotation-launch')
    current = h.radio.session
    saved = deepcopy(_saved(h))
    assert current.episode_id != old['episode_id']
    assert h.client.post('/radio/rotate', json=old).status_code == 200
    assert h.radio.work.wait(5)
    assert h.radio.session is current and current.position == -1
    assert _saved(h) == saved


def test_rotation_and_saved_successors_progress_while_source_planner_is_held(queue_radio, monkeypatch):
    h = queue_radio
    _start(h)
    entered, release = Event(), Event()
    prepare = h.radio.listening.prepare_direction
    held_once = False

    def held(session, slot, **kwargs):
        nonlocal held_once
        result = prepare(session, slot, **kwargs)
        if slot == session.directions.active and not held_once:
            held_once = True
            entered.set()
            assert release.wait(10), 'Test did not release the source planner'
        return result

    monkeypatch.setattr(h.radio.listening, 'prepare_direction', held)
    try:
        _rotate(h, 0)
        assert entered.wait(5)
        with ThreadPoolExecutor(1) as pool:
            rotation = pool.submit(_rotate, h, 1)
            assert rotation.result(2).json()['ok']
        assert not release.is_set()
        assert h.radio.session.position == 1 and h.radio.session.transition == 1
        _wait_for(lambda: len(_saved(h)['entries']) == 4,
                  'A held preview calculation blocked independent saved queue growth')
        assert h.bridge.now_playing is None
    finally:
        release.set()
    _settled(h, position=1)


@pytest.mark.parametrize('initial', range(4))
def test_initial_launch_fills_and_publishes_between_stream_one_and_stream_two(queue_radio, monkeypatch, initial):
    """Save the active queue before the alternatives in every starting position."""
    h = queue_radio
    draw = Mock(return_value=initial)
    monkeypatch.setattr('yt_playlist.web.radio_recording_playback.randrange', draw)
    events = []
    prepare = h.radio.listening.prepare_direction
    sync_queue = h.radio.playback.sync

    def tracked_prepare(session, slot, **kwargs):
        if slot != session.directions.active:
            events.append(('alt_start', slot, len(_saved(h)['entries'])))
        result = prepare(session, slot, **kwargs)
        if slot == session.directions.active and not any(e[0] == 'stream1_done' for e in events):
            events.append(('stream1_done', slot, len(_saved(h)['entries'])))
        return result

    def tracked_sync(session):
        events.append(('publish', len(_saved(h)['entries'])))
        return sync_queue(session)

    monkeypatch.setattr(h.radio.listening, 'prepare_direction', tracked_prepare)
    monkeypatch.setattr(h.radio.playback, 'sync', tracked_sync)

    _start(h)

    draw.assert_called_once_with(4)
    assert h.radio.status()['active_slot'] == initial
    assert h.radio.persistence.load()['directions']['active'] == initial
    stream1_idx = next(i for i, e in enumerate(events) if e[0] == 'stream1_done')
    assert events[stream1_idx][1] == initial
    alt_starts = [(i, e) for i, e in enumerate(events) if e[0] == 'alt_start']
    assert alt_starts, events
    first_alt_idx, first_alt = alt_starts[0]
    assert stream1_idx < first_alt_idx, events
    # By the time Stream 2 starts preparing, all 3 initial tracks are already saved.
    assert first_alt[2] == 3, events
    # YouTube publish ran with the filled queue (not starved behind all 4 streams).
    assert any(e == ('publish', 3) for e in events), events
    first_full_publish = next(i for i, e in enumerate(events) if e == ('publish', 3))
    # Publish is scheduled ahead of Streams 2-4 (runs concurrently or before Stream 2).
    assert stream1_idx < first_full_publish, events
