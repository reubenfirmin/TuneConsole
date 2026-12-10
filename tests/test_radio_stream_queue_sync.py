"""A stream change must reach the native queue and retain any audio already heard."""
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tests.home_fixture_support import returning_listener
from tests.radio_session_support import wait_for_preparation
from tests.test_playlist_mirroring import MirrorClient, settle_mirror
from yt_playlist.web.app import create_app
from yt_playlist.web.context import Ctx
from yt_playlist.web.radio_persistence import encode, restore


def wait_for(condition):
    deadline = time.monotonic() + 5
    while not condition() and time.monotonic() < deadline:
        time.sleep(.01)
    assert condition(), 'The independent queue worker did not publish its desired state'


@pytest.fixture
def switched_radio(store, monkeypatch):
    returning_listener(store, 'radio')
    account = store.accounts.upsert_account('main', None, True)
    for index in range(8):
        store.tracks.upsert_track(f'switch-{index}', f'Song {index}', f'Artist {index}',
                                  duration_s=180, available=True)
    remote = MirrorClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        radio = ctx.radio
        synchronize = radio._sync_recording_queue
        # Install the publication hold before any reader is admitted. Replacing
        # the method after startup cannot stop a turn already inside it.
        monkeypatch.setattr(radio, '_sync_recording_queue', lambda _: None)
        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        following = [rows[f'switch-{index}'] for index in range(1, 8)]

        monkeypatch.setattr(radio.policy, 'next_track', lambda view: next(
            (row for row in following if row['key'] not in {saved['key'] for saved in view.selected}), None))
        started = radio.start(recording_key=rows['switch-0']['key'])
        assert radio.rotate_recording(started['episode_id'], started['entries'][0]['occurrenceId'])['ok']
        wait_for_preparation(radio)
        assert radio.work.start_worker(settle_mirror,
            args=(store.playlists, started['local_id'], {account: remote})).result(10) == 'confirmed'
        # Capture the queue that actually existed before the switch. Future
        # songs are prepared independently; application rotation selects seed.
        initial = radio.recordings.entries(radio.session)
        assert [entry['videoId'] for entry in initial] == ['switch-0', 'switch-1', 'switch-2']
        # The controlled selection now offers songs 3 onward. Repeated reader
        # calculations must see the same choices rather than consume an iterator
        # or put this fixture's deliberately discarded songs back in its tail.
        following[:] = [rows[f'switch-{index}'] for index in range(3, 8)]
        # Keep the candidate choices deterministic; selection and transport use
        # the normal production routes, occurrence storage and mirror writer.
        monkeypatch.setattr(radio.recordings, 'schedule_directions', lambda _: None)
        branch = next(branch for slot, branch in enumerate(radio.session.directions.slots)
                      if branch and slot != radio.session.directions.active)
        branch['tracks'] = [rows[f'switch-{index}'] for index in range(3, 8)]
        playing = dict(video_id='switch-0', playback_id='a' * 32, output_ready=True, paused=False,
                       brand_known=True, brand_id='', playlist_ytm_id='PL_MIRROR_1',
                       queue_item={'index': 0}, position=45)
        # Queue execution is one-way. This fixture never supplies native
        # completion evidence to authorize preparation or a saved edit.
        monkeypatch.setattr(radio.playback, 'observe', lambda request:
                            pytest.fail('On Air must not request native completion'), raising=False)
        selected = client.post('/radio/select', json={
            'proposal_id': branch['id'], 'menu_id': radio.session.directions.menu_id,
        }).json()
        assert selected['ok']
        # These transport checks schedule publication explicitly. Replenish on
        # the normal reader worker after selection has released its lock; the
        # full browser journey exercises the recurring scheduling itself.
        radio.work.start_worker(radio.recordings.fill_forward, args=(radio.session, 0)).result(10)
        assert radio.work.wait(10)
        yield SimpleNamespace(ctx=ctx, radio=radio, client=client, remote=remote,
                              started=started, initial=initial, playing=playing, account=account,
                              synchronize=synchronize)


def test_stream_switch_refreshes_the_loaded_queue_without_replaying_current_song(switched_radio, monkeypatch):
    h = switched_radio
    requests = []

    def dispatch(request, **kwargs):
        requests.append(request)
        return True

    monkeypatch.setattr(h.radio.playback, 'dispatch', dispatch)
    h.synchronize(h.radio.session)
    assert [item['videoId'] for item in h.remote.requirements[-1]] == [
        'switch-0', 'switch-3', 'switch-4']
    assert {'switch-0', 'switch-3', 'switch-4'}.issubset(
        {row['videoId'] for row in h.remote.playlists['PL_MIRROR_1']['tracks']})
    assert requests and requests[-1].refresh
    assert requests[-1].playlist == 'PL_MIRROR_1'
    assert requests[-1].video_ids == ('switch-0', 'switch-3', 'switch-4')
    assert requests[-1].advance_from == ((0, 1), '')
    assert h.playing['video_id'] == 'switch-0' and h.playing['position'] == 45
    assert h.radio.session.position == 0 and h.radio.session.transition == 0
    assert [row['key'] for row in h.radio.session.heard] == [h.initial[0]['recordingKey']]
    assert h.radio.session.edits.recent_states[-1]['ids'] == ['switch-0', 'switch-1', 'switch-2']
    assert h.radio.work.start_worker(settle_mirror,
        args=(h.ctx.store.playlists, h.started['local_id'], {h.account: h.remote})).result(10) == 'confirmed'
    assert [row['videoId'] for row in h.remote.playlists['PL_MIRROR_1']['tracks']] == [
        'switch-0', 'switch-3', 'switch-4']


def test_switching_again_commits_the_new_stream_head_before_background_exploration(switched_radio, monkeypatch):
    from yt_playlist.rec.radio_policy import RadioPolicy

    h = switched_radio
    s = h.radio.session
    before = h.ctx.store.playlists.device_playlist(h.started['local_id'])
    heard = list(s.heard)
    # Use the production picker. An exploration opportunity can otherwise put
    # the discarded stream's song back ahead of the heading the listener chose.
    monkeypatch.setattr(h.radio.policy, 'next_track', RadioPolicy.next_track.__get__(h.radio.policy))
    old_next = s.tracks[1]
    monkeypatch.setattr(s.candidates, 'gap_pick',
                        lambda history, **kwargs: old_next if len(history) == 1 else None)
    slot, branch = next((slot, branch) for slot, branch in enumerate(s.directions.slots)
                        if branch and slot != s.directions.active)
    rows = h.ctx.store.radio_catalog.details(['switch-5', 'switch-6', 'switch-7'])
    branch['tracks'] = [rows[f'switch-{index}'] for index in (5, 6, 7)]
    chosen = h.client.post('/radio/select', json={
        'proposal_id': branch['id'], 'menu_id': s.directions.menu_id,
    }).json()
    assert chosen['ok'] and 'entries' not in chosen
    saved = h.ctx.store.playlists.device_playlist(h.started['local_id'])
    assert saved['entries'][0] == before['entries'][0]
    assert saved['entries'][1]['identity_key'] == rows['switch-5']['key']
    h.radio.work.start_worker(h.radio.recordings.fill_forward, args=(s, 0)).result(10)
    saved = h.ctx.store.playlists.device_playlist(h.started['local_id'])
    assert [row['identity_key'] for row in saved['entries'][1:]] == [
        rows['switch-5']['key'], rows['switch-6']['key']]
    assert chosen['directions'][slot]['active']
    assert chosen['directions'][slot]['tracks'][0]['key'] == rows['switch-5']['key']
    assert s.position == 0 and s.transition == 0 and s.heard == heard


def test_selection_dispatches_the_saved_successor_without_publication_confirmation(switched_radio, monkeypatch):
    h = switched_radio
    s = h.radio.session
    saved = h.ctx.store.playlists.device_playlist(s.local_id)
    heard = list(s.heard)
    requests = []

    def dispatch(request, **kwargs):
        # Every frame describes the current committed selection, even while
        # YouTube still contains the superseded future.
        assert h.ctx.store.playlists.device_playlist(s.local_id)['entries'][0] == saved['entries'][0]
        assert s.heard == heard and s.position == 0
        assert h.playing['video_id'] == 'switch-0' and h.playing['position'] == 45
        assert request.refresh
        requests.append(request)
        return True

    monkeypatch.setattr(h.radio.playback, 'dispatch', dispatch)
    branch = next(branch for slot, branch in enumerate(s.directions.slots)
                  if branch and slot != s.directions.active)
    rows = h.ctx.store.radio_catalog.details(['switch-5', 'switch-6', 'switch-7'])
    branch['tracks'] = [rows[f'switch-{index}'] for index in (5, 6, 7)]
    selected = h.client.post('/radio/select', json={
        'proposal_id': branch['id'], 'menu_id': s.directions.menu_id,
    }).json()
    assert selected['ok']
    wait_for(lambda: bool(requests))
    assert requests[-1].video_ids == ('switch-0', 'switch-5', 'switch-6')
    assert requests[-1].advance_from == ((0, 1), '')
    replacement = h.ctx.store.playlists.device_playlist(s.local_id)
    assert replacement['entries'][0] == saved['entries'][0]
    assert replacement['entries'][1]['identity_key'] == rows['switch-5']['key']
    assert replacement['entries'][2]['identity_key'] == rows['switch-6']['key']
    assert s.heard == heard and s.position == 0


@pytest.mark.parametrize('action', ['stream', 'song', 'tune'])
def test_disconnected_extension_does_not_veto_the_saved_choice(
        switched_radio, monkeypatch, action):
    h, attempts, responses = switched_radio, [], []
    s = h.radio.session
    saved = h.ctx.store.playlists.device_playlist(s.local_id)
    directions = s.directions
    active, heard = directions.active, list(s.heard)
    branch = next(branch for slot, branch in enumerate(directions.slots)
                  if branch and slot != active)
    rows = h.ctx.store.radio_catalog.details(['switch-5', 'switch-6', 'switch-7'])
    branch['tracks'] = [rows[f'switch-{index}'] for index in (5, 6, 7)]
    monkeypatch.setattr('yt_playlist.web.radio_recording_playback.choice_evidence.safe_respond',
                        lambda *args, **kwargs: responses.append((args, kwargs)))

    from yt_playlist.core.bridge import BridgeError

    def unavailable(frame, **kwargs):
        attempts.append(frame)
        raise BridgeError('Controlled disconnected extension')

    monkeypatch.setattr(h.ctx.bridge, 'send_control', unavailable)

    def choose():
        if action == 'tune':
            return h.radio.tune({'comfort': .2, 'theme': .8, 'energy': .5})
        return h.client.post('/radio/select', json={
            'proposal_id': branch['id'], 'menu_id': s.directions.menu_id,
            **({'recording_key': rows['switch-6']['key']} if action == 'song' else {}),
        }).json()

    result = choose()
    assert result['ok']
    if action == 'song':
        # A clicked song returns an explicit occurrence for the shared player.
        # Its new Play intent suppresses the prior session's queue projection.
        assert result['entries'][0]['videoId'] == 'switch-6'
    else:
        wait_for(lambda: bool(attempts))
    assert all(frame['type'] == 'radio-session' and 'id' not in frame for frame in attempts)
    assert all('pending' not in frame.get('advanceFrom', {}) for frame in attempts)
    assert s.heard == heard and s.position == 0
    assert h.playing['video_id'] == 'switch-0' and not h.playing['paused']
    replacement = h.ctx.store.playlists.device_playlist(s.local_id)
    assert replacement['entries'][0] == saved['entries'][0]
    if action != 'tune':
        assert replacement['entries'][1]['identity_key'] == rows[
            'switch-6' if action == 'song' else 'switch-5']['key']


def test_native_boundary_does_not_skip_a_local_next_occurrence(switched_radio, tmp_path, monkeypatch):
    from tests.test_local_source_storage import snapshot

    h = switched_radio
    h.ctx.local_music._publish(snapshot(tmp_path))
    source = h.ctx.store.conn.execute(
        "SELECT id,recording_id FROM track_sources WHERE local_id='local-file-0'").fetchone()
    saved = h.ctx.store.playlists.device_playlist(h.started['local_id'])
    assert h.ctx.store.playlists.edit_device_playlist(
        h.started['local_id'], saved['content_hash'], 'insert_after',
        occurrence=saved['entries'][0]['id'],
        added=[(source['id'], source['recording_id'], None, 'local', source['id'])])
    h.radio.recordings.reconcile(h.radio.session)
    local = h.radio.recordings.entries(h.radio.session, position=1, count=1)[0]
    assert local['source'] == 'local'
    requests = []
    monkeypatch.setattr(h.radio.playback, 'dispatch', lambda request, **kwargs: (
        requests.append(request) or True))
    h.synchronize(h.radio.session)
    assert requests and requests[-1].advance_from == ((1,), '')
    assert requests[-1].local_after == (0,)
    assert requests[-1].video_ids == ('switch-0', 'switch-3', 'switch-4')
    continued = h.client.post('/radio/continue', json={
        'episode_id': h.started['episode_id'], 'occurrence_id': saved['entries'][0]['id'],
    }).json()
    assert continued['ok'] and continued['entries'][0]['occurrenceId'] == local['occurrenceId']
    assert continued['entries'][0]['source'] == 'local'


def test_stream_heading_keeps_a_local_head_in_the_same_recording_queue(switched_radio, tmp_path):
    from tests.test_local_source_storage import snapshot

    h = switched_radio
    h.ctx.local_music._publish(snapshot(tmp_path))
    local = next(row for row in h.ctx.store.radio_catalog.starter_library_tracks(600)
                 if row.get('local_id'))
    branch = next(branch for slot, branch in enumerate(h.radio.session.directions.slots)
                  if branch and slot != h.radio.session.directions.active)
    branch['tracks'] = [local, *branch['tracks']]
    heard = list(h.radio.session.heard)
    chosen = h.client.post('/radio/select', json={
        'proposal_id': branch['id'], 'menu_id': h.radio.session.directions.menu_id,
    }).json()
    assert chosen['ok'] and 'entries' not in chosen
    entries = h.radio.recordings.entries(h.radio.session)
    assert entries[0] == h.initial[0]
    assert entries[1]['recordingKey'] == local['key'] and entries[1]['source'] == 'local'
    assert h.radio.session.heard == heard and h.radio.session.position == 0
    continued = h.client.post('/radio/continue', json={
        'episode_id': h.started['episode_id'], 'occurrence_id': h.initial[0]['occurrenceId'],
    }).json()
    assert continued['ok'] and continued['entries'] == [entries[1]]


def test_stream_successor_is_dispatched_before_provider_publication(switched_radio, monkeypatch):
    h = switched_radio
    requests, queued_requirements = [], []
    monkeypatch.setattr(h.radio.playback, 'dispatch', lambda request, **kwargs: (
        requests.append(request) or True))
    ensure = h.remote.ensure_playlist_items
    monkeypatch.setattr(h.remote, 'ensure_playlist_items',
                        lambda identity, items, *, exact=False: queued_requirements.append((identity, list(items), exact)))
    h.synchronize(h.radio.session)
    assert len(queued_requirements) == 1
    assert queued_requirements[0][2] is True
    assert [item['videoId'] for item in queued_requirements[0][1]] == ['switch-0', 'switch-3', 'switch-4']
    assert len(requests) == 1
    assert requests[-1].refresh
    assert requests[-1].video_ids == ('switch-0', 'switch-3', 'switch-4')
    assert requests[-1].advance_from == ((0, 1), '')
    assert h.radio.session.edits.recent_states
    assert h.playing['position'] == 45 and not h.playing['paused']
    # Provider publication can finish later, even after media ends, without
    # delaying dispatch or mutating the session slot.
    h.playing.update(paused=True, ended=True, output_ready=False)
    ensure(queued_requirements[0][0], queued_requirements[0][1], exact=queued_requirements[0][2])
    assert [row['videoId'] for row in h.remote.playlists['PL_MIRROR_1']['tracks']] == [
        'switch-0', 'switch-3', 'switch-4']
    assert h.radio.session.transition == 0 and h.radio.session.position == 0


def test_unconfirmed_publication_keeps_the_desired_successor_available(switched_radio, monkeypatch):
    h = switched_radio
    requests = []
    monkeypatch.setattr(h.radio.playback, 'dispatch', lambda request, **kwargs: (
        requests.append(request) or True))
    append = h.remote.add_playlist_items
    read = h.remote.get_playlist
    additions = []

    def disconnected(*args, **kwargs):
        raise OSError('Controlled disconnected provider readback')

    def lose_reply(identity, videos, *, duplicates=False):
        append(identity, videos, duplicates=duplicates)
        additions.append((identity, list(videos)))
        monkeypatch.setattr(h.remote, 'get_playlist', disconnected)
        h.playing.update(paused=True, ended=True, output_ready=False)
        raise TimeoutError('Controlled lost append response')

    monkeypatch.setattr(h.remote, 'add_playlist_items', lose_reply)
    # One-way queue synchronization neither reads YouTube back nor fails when
    # provider readback is disconnected; the desired queue still dispatches.
    h.synchronize(h.radio.session)
    assert requests and all(request.video_ids == ('switch-0', 'switch-3', 'switch-4') for request in requests)
    assert h.radio.session.edits.recent_states
    monkeypatch.setattr(h.remote, 'add_playlist_items', append)
    monkeypatch.setattr(h.remote, 'get_playlist', read)
    assert h.radio.work.start_worker(settle_mirror,
        args=(h.ctx.store.playlists, h.started['local_id'], {h.account: h.remote})).result(10) == 'confirmed'
    assert additions == [('PL_MIRROR_1', ['switch-3', 'switch-4'])]
    assert [row['videoId'] for row in h.remote.playlists['PL_MIRROR_1']['tracks']] == [
        'switch-0', 'switch-3', 'switch-4']


@pytest.mark.parametrize('delivery', ['status', 'now-playing-event'])
def test_retired_native_output_updates_presentation_without_mutating_the_selected_stream(switched_radio, delivery):
    h = switched_radio
    h.radio._sync_recording_queue(h.radio.session)
    before = h.ctx.store.playlists.device_playlist(h.started['local_id'])
    heard = list(h.radio.session.heard)
    h.playing.update(video_id='switch-1', position=3, queue_item={'index': 1})
    commands = Ctx.playback_commands(h.ctx)
    old = commands.native_radio_entry(h.playing)
    assert old is not None and old['occurrenceId'] == h.initial[1]['occurrenceId']
    if delivery == 'now-playing-event':
        from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN
        with h.client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
            for _ in range(2):
                ws.send_json(dict(type='now-heartbeat', videoId='switch-1', title='Song 1',
                    artist='Artist 1', playlist='PL_MIRROR_1', brandKnown=True, brandId='',
                    videoVerified=True, metadataVerified=True, outputReady=True, paused=False,
                    position=3, queueItem={'videoId': 'switch-1', 'playlist': 'PL_MIRROR_1', 'index': 1}))
            wait_for(lambda: (h.ctx.bridge.now_playing or {}).get('video_id') == 'switch-1')
            actual = h.client.get('/bridge/status').json()['now_playing']
    else:
        h.ctx.bridge.now_playing = dict(h.playing)
        h.ctx.bridge.now_playing_seen_at = time.monotonic()
        actual = h.client.get('/bridge/status').json()['now_playing']
    assert actual['video_id'] == 'switch-1'
    assert actual['queue_entry']['occurrenceId'] == old['occurrenceId']
    assert h.ctx.store.playlists.device_playlist(h.started['local_id']) == before
    assert h.radio.session.heard == heard
    assert h.radio.session.position == 0 and h.radio.session.transition == 0
    # App rotation accepts concrete saved membership, not a retired provider
    # observation. The selected successor remains the application queue's next.
    assert not h.radio.rotate_recording(h.started['episode_id'], old['occurrenceId'])['ok']
    following = h.client.post('/radio/continue', json={
        'episode_id': h.started['episode_id'], 'occurrence_id': h.initial[0]['occurrenceId'],
    }).json()
    assert following['ok'] and following['entries'][0]['videoId'] == 'switch-3'


def test_retired_queue_does_not_confuse_account_playlist_or_occurrence(switched_radio):
    h = switched_radio
    h.playing.update(video_id='switch-1', queue_item={'index': 1})
    for invalid in (
        {'brand_id': 'another-account'}, {'brand_known': False}, {'playlist_ytm_id': 'OTHER'},
        {'queue_item': {'index': 0}},
        {'video_id': 'unrelated'}, {'paused': True}, {'output_ready': False},
    ):
        assert Ctx.playback_commands(h.ctx).native_radio_entry({**h.playing, **invalid}) is None
    assert h.radio.session.position == 0 and h.radio.session.transition == 0


def test_retired_native_occurrence_survives_checkpoint_restore(switched_radio):
    import json

    h = switched_radio
    original = h.radio.session
    saved = json.loads(encode(original))
    h.radio.session = restore(saved, original.candidates)
    h.radio.recordings.reconcile(h.radio.session)
    h.playing.update(video_id='switch-1', queue_item={'index': 1})
    entry = Ctx.playback_commands(h.ctx).native_radio_entry(h.playing)
    assert entry and entry['occurrenceId'] == h.initial[1]['occurrenceId']
    assert not h.radio.rotate_recording(h.started['episode_id'], entry['occurrenceId'])['ok']
    assert [track['key'] for track in h.radio.session.heard] == [h.initial[0]['recordingKey']]


@pytest.mark.parametrize('video,index', [('switch-2', 2), ('switch-5', 1), ('surprise999', 1)],
                         ids=['missed-retired-predecessor', 'unplanned-catalog-song', 'new-provider-song'])
def test_observed_unexpected_song_only_changes_presentation(
        switched_radio, monkeypatch, video, index):
    from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN

    h = switched_radio
    before = h.ctx.store.playlists.device_playlist(h.started['local_id'])['entries']
    body = {'type': 'now-heartbeat', 'videoId': video, 'title': 'Actual provider title',
        'artist': 'Actual provider artist', 'playlist': 'PL_MIRROR_1', 'brandKnown': True, 'brandId': '',
        'videoVerified': True, 'metadataVerified': True, 'outputReady': True,
        'playbackId': 'a' * 32, 'paused': False, 'position': 5,
        'queueItem': {'videoId': video, 'playlist': 'PL_MIRROR_1', 'index': index}}
    with h.client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
        ws.send_json(body)
        wait_for(lambda: (h.ctx.bridge.now_playing or {}).get('video_id') == video)
        assert h.radio.work.wait(5)
        assert h.radio.session.position == 0 and len(h.radio.session.heard) == 1
        assert h.ctx.store.playlists.device_playlist(h.started['local_id'])['entries'] == before
        for _ in range(3):
            ws.send_json(body)
        current = h.client.get('/bridge/status').json()['now_playing']
        assert current['video_id'] == video and current['title'] == 'Actual provider title'
        if video == 'switch-2':
            assert current['queue_entry']['occurrenceId'] == h.initial[2]['occurrenceId']
        else:
            assert 'queue_entry' not in current
        assert h.radio.session.transition == 0 and len(h.radio.session.heard) == 1
        assert h.ctx.store.playlists.device_playlist(h.started['local_id'])['entries'] == before


def test_background_checkpoint_cannot_deadlock_a_frontend_progress_save(switched_radio, monkeypatch):
    from threading import Event

    h = switched_radio
    coordinator = h.radio.work.coordinator
    occupied, release, finalizing = Event(), Event(), Event()
    reading, checkpoint_ready = Event(), Event()
    finalize = coordinator.finalize

    def waiting_finalizer(target, *args, **kwargs):
        finalizing.set()
        return finalize(target, *args, **kwargs)

    def hold_writer():
        occupied.set()
        assert release.wait(5)

    def checkpoint():
        reading.set()
        assert checkpoint_ready.wait(5)
        h.radio._persist(h.radio.session)

    monkeypatch.setattr(coordinator, 'finalize', waiting_finalizer)
    background = coordinator.submit(checkpoint)
    assert reading.wait(2)
    held = h.radio.work.submit(hold_writer)
    assert occupied.wait(2)
    try:
        # Queue the foreground save first. The reader then requests its
        # finalizer; it must not retain the checkpoint lock while waiting.
        foreground = h.radio.work.submit(h.radio._persist, h.radio.session)
        checkpoint_ready.set()
        assert finalizing.wait(2)
    finally:
        checkpoint_ready.set()
        release.set()
    held.result(3)
    foreground.result(3)
    background.result(3)
    assert h.radio.persistence.load()['position'] == h.radio.session.position


def test_queue_refresh_failure_keeps_the_late_native_occurrence(switched_radio, monkeypatch):
    h = switched_radio

    def unavailable(_, **kwargs):
        return False

    monkeypatch.setattr(h.radio.playback, 'dispatch', unavailable)
    h.synchronize(h.radio.session)
    h.playing.update(video_id='switch-1', queue_item={'index': 1})
    entry = Ctx.playback_commands(h.ctx).native_radio_entry(h.playing)
    assert entry and entry['occurrenceId'] == h.initial[1]['occurrenceId']


def test_retuning_also_refreshes_the_native_tail_and_preserves_current_playback(switched_radio, monkeypatch):
    h = switched_radio
    requests = []
    rows = h.ctx.store.radio_catalog.details(['switch-5', 'switch-6'])
    ordered = [rows['switch-5'], rows['switch-6']]
    monkeypatch.setattr(h.radio.policy, 'next_track', lambda view: next(
        (row for row in ordered if row['key'] not in {track['key'] for track in view.selected}), None))
    monkeypatch.setattr(h.radio.playback, 'dispatch', lambda request, **kwargs: (
        requests.append(request) or True))
    assert h.radio.tune({'comfort': .2, 'theme': .8, 'energy': .5})['ok']
    wait_for(lambda: [track.get('video_id') for track in h.radio.session.tracks] == [
        'switch-0', 'switch-5', 'switch-6'])
    h.synchronize(h.radio.session)
    assert requests and requests[-1].video_ids == ('switch-0', 'switch-5', 'switch-6')
    assert requests[-1].advance_from == ((0, 1), '')
    assert h.radio.session.position == 0 and h.radio.session.transition == 0
    assert h.playing['position'] == 45 and h.playing['video_id'] == 'switch-0'


def test_playback_ended_over_bridge_ws_dispatches_enforced_next_radio_session(switched_radio):
    from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN

    h = switched_radio
    # Replace current YouTube video IDs with valid 11-char IDs so /bridge/ws accepts playback_ended.
    vids = ['7PQRWVqrST8', 'NextSong002', 'NextSong003']
    current_vids = [track['video_id'] for track in h.radio.session.tracks[:3]]
    for idx, (old_vid, vid) in enumerate(zip(current_vids, vids)):
        h.ctx.store.conn.execute(
            "UPDATE track_sources SET video_id=? WHERE video_id=?", (vid, old_vid))
        h.radio.session.tracks[idx]['video_id'] = vid
    h.ctx.store.conn.commit()
    mirror = h.ctx.store.playlists.mirror_state(h.radio.session.local_id)
    provider_playlist = mirror['provider_playlist_id']

    with h.client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
        # 1) Wrong playlist is ignored.
        ws.send_json({
            'type': 'playback_ended', 'videoId': vids[0], 'playlist': 'PL_OTHER',
            'brandId': '', 'brandKnown': True, 'outputEnded': True,
        })
        # 2) Unknown brand is ignored.
        ws.send_json({
            'type': 'playback_ended', 'videoId': vids[0], 'playlist': provider_playlist,
            'brandId': '', 'brandKnown': False, 'outputEnded': True,
        })
        # 3) Matching song 1 end triggers a NEW radio-session frame with enforceNext for song 2.
        ws.send_json({
            'type': 'playback_ended', 'videoId': vids[0], 'playlist': provider_playlist,
            'brandId': '', 'brandKnown': True, 'outputEnded': True,
        })
        enforced = ws.receive_json()
        assert enforced['type'] == 'radio-session'
        assert enforced['playlist'] == provider_playlist
        assert enforced['videoIds'] == vids
        assert enforced['refresh'] is True
        assert enforced['enforceNext'] == {
            'videoId': vids[1], 'index': 1, 'endedVideoId': vids[0],
        }
        # 4) Stopped session ignores playback_ended.
        assert h.radio.stop()['ok']
        assert h.radio.handle_playback_ended(
            video_id=vids[1], playlist=provider_playlist, brand_id='', brand_known=True) is False
