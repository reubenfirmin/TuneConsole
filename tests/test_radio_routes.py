"""Radio routes, playlist launch validation and served assets."""
import json
import logging
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from yt_playlist.core.bridge import BridgeError
from yt_playlist.library import generated_acquisition
from yt_playlist.library.worker_composition import collection_commands
from yt_playlist.rec import choice_evidence, recurring_choice_fit, recurring_choices
from yt_playlist.web.radio_session import PlaylistRadio
from yt_playlist.web.routes import radio_session as radio_routes
from tests.radio_session_support import (
    uncontended_poc as route_poc, completed_radio_schema, completed_radio_store,
    completed_poc as poc, play,
)

@pytest.mark.parametrize("values", [{}, {"comfort": 2, "theme": .5, "energy": .5},
                                   {"comfort": True, "theme": .5, "energy": .5}, []])
def test_tune_route_rejects_invalid_controls_without_changing_session(poc, values):
    c, remote, *_ = poc
    c.start()
    app = FastAPI()
    app.include_router(radio_routes.build(c.ctx))
    with TestClient(app) as client:
        assert client.post("/radio/tune", json=values).json() == {"ok": False, "tune_reason": "invalid_controls"}
    assert remote.ids == ["v1", "v2", "v3"]


def test_routes_use_independent_playlist_session(route_poc):
    c, remote, *_ = route_poc
    c.ctx.store.settings.set_setting('onboard_listening_format', 'radio')
    offer = c.seeds()
    c.ctx.templates = Jinja2Templates(directory="src/yt_playlist/web/templates")
    app = FastAPI()
    app.include_router(radio_routes.build(c.ctx))
    with TestClient(app) as client:
        assert client.get("/radio/status").json()["active"] is False
        assert client.get('/radio/seeds').json()['menu_id'] == offer['menu_id']
        started = client.post("/radio/start", json={
            'video_id': offer['tracks'][0]['video_id'], 'menu_id': offer['menu_id']}).json()
        assert started['ok'] and started['used_seed_menu'] == offer['menu_id']
        assert remote.ids == ["v1"]
        play(c, "v1")
        play(c, "v3")
        assert client.get("/radio/status").json()["ahead"] == 1
        assert client.post("/radio/stop").json()["active"] is False
        assert c.bootstrap()['seeds'] == []
        fresh = client.get('/radio/seeds').json()
        assert fresh['tracks'] and fresh['menu_id'] != offer['menu_id']
        assert client.get('/radio/seeds').json()['menu_id'] == fresh['menu_id']
        rejected = c.start(offer['tracks'][0]['video_id'], menu_id=offer['menu_id'])
        assert not rejected['ok'] and rejected['refresh_seeds']
        assert len(remote.creations) == 1
    assert not c.ctx.radio.active
    assert remote.ids == ["v1", "v2", "v3", "v4"]


@pytest.mark.parametrize('previous_release', [False, True])
def test_radio_starter_choices_keep_separate_offers_across_restart(route_poc, monkeypatch, previous_release):
    from yt_playlist.core.activity import Activity
    from yt_playlist.core.playback_feedback import drain

    controller, provider, frames, _, pool = route_poc
    ctx, store = controller.ctx, controller.ctx.store
    held_worker = controller.work.start_worker

    def admit_saved_offer(target, **kwargs):
        if kwargs.get('name') == 'radio-seed-save':
            return Activity.start_worker(controller.work, target, **kwargs)
        return held_worker(target, **kwargs)

    monkeypatch.setattr(controller.work, 'start_worker', admit_saved_offer)
    store.settings.set_setting('onboard_listening_format', 'radio')
    now = ctx.now_fn()
    monkeypatch.setattr(ctx, 'now_fn', lambda: now)

    def starter_tracks(reader, at):
        captured = recurring_choices.context(at, 'UTC', started_at=1230.)
        recurring = recurring_choices.snapshot('radio_seed', captured, {
            track['video_id']: {'cues': {track['video_id']: 1.}} for track in pool[:16]}, None)
        return pool[:16], {}, recurring

    monkeypatch.setattr('yt_playlist.rec.radio_startup.starter_tracks', starter_tracks)

    def app_for(radio):
        ctx.radio = radio
        app = FastAPI()
        app.include_router(radio_routes.build(ctx))
        return app

    def click(client, offer, position, launch_id):
        nonlocal now
        ids = [track['video_id'] for track in offer['tracks']]
        now += 1
        for video in ids:
            assert choice_evidence.respond(store, offer['menu_id'], 'visible', now,
                                            option_id=video, visible=[video])
        now += 1
        request = {'launch_id': launch_id, 'menu_id': offer['menu_id'], 'video_id': ids[position - 1]}
        result = client.post('/radio/start', json=request).json()
        assert result['ok'] and result['used_seed_menu'] == offer['menu_id'], result
        assert provider.ids == [request['video_id']]
        assert frames[-1]['url'].endswith(f"v={request['video_id']}&list=PLSESSION")
        # This router-only fixture has no app lifespan to schedule its journal.
        controller.work.command(drain, store, limit=128)
        return request, ctx.radio.session.episode_id

    with TestClient(app_for(controller)) as first:
        original = first.get('/radio/seeds').json()
        assert controller.work.wait(5), 'Saved offer did not drain before restart'
    unused_restart = PlaylistRadio(ctx)
    try:
        with TestClient(app_for(unused_restart)) as first:
            assert first.get('/radio/seeds').json()['menu_id'] == original['menu_id']
            first_request, first_episode = click(first, original, 7, 'first-radio-restart-click')
            if previous_release:
                store.settings.delete_setting('radio_used_seed_menu')
    finally:
        unused_restart.suspend()

    restarted = PlaylistRadio(ctx)
    try:
        with TestClient(app_for(restarted)) as second:
            bootstrap = restarted.bootstrap()
            assert bootstrap['seeds'] == []
            assert bootstrap['state']['used_seed_menu'] == original['menu_id']
            offer = second.get('/radio/seeds').json()
            assert offer['menu_id'] != original['menu_id']
            stale = second.post('/radio/start', json={**first_request, 'launch_id': 'stale-tab-click'})
            assert stale.json() == {'ok': False, 'refresh_seeds': True}
            assert len(provider.creations) == 1 and len(frames) == 1
            second_request, second_episode = click(second, offer, 1, 'second-radio-restart-click')
            assert second_episode != first_episode
            intent = ctx.bridge.current_playback_intent()
            assert second.post('/radio/start', json=second_request).json()['joined']
            stale = second.post('/radio/start', json={**first_request, 'launch_id': 'other-stale-tab-click'})
            assert stale.json() == {'ok': False, 'refresh_seeds': True}
            assert ctx.bridge.current_playback_intent() == intent
            assert len(provider.creations) == 2 and len(frames) == 2
    finally:
        restarted.suspend()

    ledger = store.rec_ledger.evidence()
    menu_ids = [original['menu_id'], offer['menu_id']]
    events = [row for row in ledger.records('response') if row['opportunity_id'] in menu_ids]
    choices = [row for row in events if row['kind'] == 'choice']
    assert {(row['opportunity_id'], row['option_id'], row['details']['episode_id']) for row in choices} == {
        (original['menu_id'], first_request['video_id'], first_episode),
        (offer['menu_id'], second_request['video_id'], second_episode),
    }
    assert len(choices) == 2
    offers = [ledger.get('opportunity', menu_id) for menu_id in menu_ids]
    rows = recurring_choice_fit.observations(offers, events, now, attribution=3600,
                                             since=1234.)['radio_seed']
    assert [(row.episode, row.options[row.selected][0], len(row.options)) for row in rows] == [
        (first_episode, 7, 16), (second_episode, 1, 16)]


def test_cleanup_keeps_active_radio_before_first_listen_and_radio_continues(route_poc, monkeypatch, tmp_path):
    from tests.test_generated_playlists import _seed_generated_at

    controller, remote, *_ = route_poc
    ctx = controller.ctx
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    ctx.logger = logging.getLogger(__name__)
    ctx.store.settings.set_setting('onboard_listening_format', 'radio')
    offer = controller.seeds()
    seed = offer['tracks'][0]['video_id']
    app = FastAPI()
    app.include_router(radio_routes.build(ctx))

    with TestClient(app) as client:
        response = client.post('/radio/start', json={
            'launch_id': 'cleanup-while-playing', 'menu_id': offer['menu_id'], 'video_id': seed,
        })
        assert response.json()['ok'], response.text
        session = controller.session
        assert controller.collection_protected_playlist() == session.playlist
        for _ in range(3):
            play(controller, seed, position=3)
        assert session.playback_confirmed and session.local_id is not None
        assert session.local_id not in ctx.store.charts.get_playlist_playback_stats()

        idle_id, idle_playlist, _ = _seed_generated_at(
            ctx.store, session.identity, ctx.now_fn() - 8 * 86400, n=2)
        deleted = []
        read_radio = remote.get_playlist

        def get_playlist(playlist, limit=None):
            if playlist in deleted:
                return {'error': {'code': 404}}
            if playlist == idle_playlist:
                return {'tracks': [{'videoId': f'{playlist}{i}', 'setVideoId': f'set-{i}'}
                                   for i in range(2)], 'trackCount': 2}
            return read_radio(playlist, limit)

        def delete(playlist):
            deleted.append(playlist)
            return {'status': 'STATUS_SUCCEEDED'}

        monkeypatch.setattr(remote, 'get_playlist', get_playlist)
        monkeypatch.setattr(remote, 'get_library_playlists',
                            lambda limit=None: [{'playlistId': playlist} for playlist in
                                                (session.playlist, idle_playlist) if playlist not in deleted],
                            raising=False)
        monkeypatch.setattr(remote, 'delete_playlist', delete, raising=False)
        now = ctx.now_fn()
        ctx.now_fn = lambda: now + 19
        collection_commands(SimpleNamespace(ctx=ctx, work=controller.work)).generated(full=True)

        assert deleted == [idle_playlist]
        assert ctx.store.playlists.get_playlist(idle_id) is None
        assert ctx.store.playlists.get_playlist(session.local_id) is not None
        initial = list(remote.ids)
        assert len(initial) >= 3
        for song in initial[1:]:
            play(controller, song, position=3)
        assert remote.ids[:len(initial)] == initial
        assert len(remote.ids) > len(initial)
        status = client.get('/radio/status').json()
        assert status['playlist_id'] == session.playlist and status['ahead'] > 0


@pytest.mark.parametrize("restored", [False, True])
def test_status_polls_project_session_without_loading_seed_menu(monkeypatch, restored):
    from yt_playlist.controllers.playlists import Playlists
    from yt_playlist.controllers.radio_checkpoints import RadioCheckpoints
    from yt_playlist.controllers.settings import Settings
    from yt_playlist.rec import radio_tuning
    from yt_playlist.repos.playlists import PlaylistRepo
    from yt_playlist.repos.radio_checkpoints import RadioCheckpointRepo
    from yt_playlist.repos.settings import SettingsRepo
    from yt_playlist.web.radio_persistence import encode
    from yt_playlist.web.radio_session import PlaylistRadio
    from yt_playlist.web.radio_state import Phase, Session
    from yt_playlist.web.routes.bridge import build as build_bridge_route

    tracks = [{"key": f"song{i}|artist", "recording_id": i, "video_id": f"v{i}",
               "title": f"Song {i}", "artist": "Artist"} for i in range(1, 4)]
    session = Session(None, SimpleNamespace(tuning=radio_tuning.DEFAULTS),
                      1, "Radio Session", phase=Phase.PLAYING, playlist="PLSESSION", local_id=1,
                      tracks=tracks, heard=tracks[:1], position=0, furthest=0, monitoring=True)
    encoded = encode(session)
    checkpoints = Mock(spec_set=RadioCheckpointRepo)
    checkpoints.checkpoint_facts.return_value = {
        'header': {'id': session.episode_id, 'revision': 1,
            'account_id': 1, 'status': 'playing', 'recovery_filename': 'session.json',
            'recovery_digest': 'stored-digest', 'recovery_bytes': len(encoded.encode()), 'operation_json': None},
        'queue': [{'position': i, 'recording_id': track['recording_id'], 'video_id': track['video_id'],
                   'identity_key': track['key'], 'state': 'current'} for i, track in enumerate(tracks)]}
    checkpoints.launch_receipts.return_value = {}
    checkpoints.pending_seeded_launch.return_value = None
    files = SimpleNamespace(retained=nullcontext, read=Mock(side_effect=lambda *a, **kw: json.loads(encoded)))
    settings = Mock(spec_set=SettingsRepo)
    settings.get_setting.return_value = None
    store = SimpleNamespace(settings=Settings(settings, files, files), tracks=None, activity_paused=False,
        playlists=Playlists(Mock(spec_set=PlaylistRepo), None, None, nullcontext),
        radio_checkpoints=RadioCheckpoints(checkpoints, None, files, nullcontext))
    store.read_view = lambda: nullcontext(store)
    bridge = SimpleNamespace(connected=True, resumable_player=None,
        now_playing={"video_id": "v1", "playlist_ytm_id": "PLSESSION", "paused": False},
        now_playing_seen_at=time.monotonic())
    ctx = SimpleNamespace(store=store, bridge=bridge, now_fn=lambda: 1234.)
    c = ctx.radio = PlaylistRadio(ctx)
    settings.get_setting.reset_mock()
    # Scheduling is checked separately; these polls must project an existing
    # live session or a committed checkpoint without preparing recommendations.
    monkeypatch.setattr(c, '_start_monitor', Mock())
    if not restored:
        c.session = session
        c.offer = []
    expected = {"active": True, "playlist_id": "PLSESSION", "title": "Radio Session",
                "history": [{**tracks[0], "radio_position": 0}]}

    def no_seed_work(*args, **kwargs):
        pytest.fail("Session status performed seed-menu work")

    settings.get_setting.side_effect = no_seed_work
    monkeypatch.setattr(c, "bootstrap", no_seed_work)
    monkeypatch.setattr(c, "_eligible_seeds", no_seed_work)
    checkpoints.reset_mock()
    c.ctx.bridge.resumable_player = None
    app = FastAPI()
    app.include_router(radio_routes.build(c.ctx))
    app.include_router(build_bridge_route(c.ctx))
    with TestClient(app) as client:
        response = client.get("/radio/status")
        assert response.status_code == 200
        state = response.json()
        for key in ("active", "playlist_id", "title", "history"):
            assert state[key] == expected[key]
        bridge = client.get("/bridge/status")
        assert bridge.status_code == 200
        assert bridge.json()["radio"] == expected["active"]
        assert bridge.json()["now_playing"]["source"]["kind"] == "radio"
    assert checkpoints.checkpoint_facts.call_count == (2 if restored else 0)
    settings.get_setting.assert_not_called()


def test_playlist_seed_preserves_source_order_and_continues_in_a_separate_playlist(poc):
    c, remote, frames, _, _ = poc
    store = c.ctx.store
    iid = store.accounts.get_master_account().id
    pid = store.playlists.upsert_playlist(iid, "PLSOURCE", "My mix", 4, "", 1)
    videos = ["v8", "v5", "v11", "v16"]
    by_video = store.tracks.track_ids_for_videos(videos)
    ids = [by_video[v] for v in videos]
    store.playlists.set_playlist_tracks(pid, ids)
    assert c.start(playlist_id=pid)["ok"]
    assert remote.ids == ["v8", "v5", "v11", "v16"]
    assert c.session.local_id != pid
    assert frames[0]["url"].endswith("v=v8&list=PLSESSION")
    play(c, "v16")
    assert len(remote.ids) == 5
    assert store.playlists.get_playlist_track_ids(pid) == ids
    assert not remote.removes


def test_explicit_playlist_launch_replaces_active_radio_and_validates_before_stopping(poc):
    c, remote, *_ = poc
    c.start()
    play(c, "v1")
    old = c.session
    assert not c.start(playlist_id=999)["ok"]
    assert c.session is old and not old.stop.is_set()
    store = c.ctx.store
    iid = store.accounts.get_master_account().id
    pid = store.playlists.upsert_playlist(iid, "PLSOURCE", "My mix", 1, "", 1)
    assert not c.start(playlist_id=pid)["ok"]
    assert c.session is old and not old.stop.is_set()
    store.playlists.set_playlist_tracks(pid, [store.tracks.track_ids_for_videos(["v8"])["v8"]])
    assert c.start(playlist_id=pid)["ok"]
    assert old.stop.is_set()
    assert c.session is not old
    assert remote.ids[0] == "v8"


def test_playlist_launch_accepts_tracks_outside_prepared_pools_and_skips_unavailable(poc):
    c, remote, *_ = poc
    store = c.ctx.store
    iid = store.accounts.get_master_account().id
    pid = store.playlists.upsert_playlist(iid, "PLSOURCE", "My mix", 2, "", 1)
    unavailable = store.tracks.upsert_track("v8", "Song 8", "Artist 8", "", None, available=0)
    outside = store.tracks.upsert_track("v40", "Outside pool", "New artist", "", 200)
    store.playlists.set_playlist_tracks(pid, [unavailable, outside])
    assert c.start(playlist_id=pid)["ok"]
    assert remote.ids == ["v40", "v1", "v2"]


def test_playlist_launch_waits_for_accepted_tracks_when_writer_omits_a_song(poc, monkeypatch):
    c, remote, *_ = poc
    store = c.ctx.store
    iid = store.accounts.get_master_account().id
    pid = store.playlists.upsert_playlist(iid, "PLSOURCE", "My mix", 4, "", 1)
    videos = ["v8", "v5", "v11", "v16"]
    by_video = store.tracks.track_ids_for_videos(videos)
    store.playlists.set_playlist_tracks(pid, [by_video[v] for v in videos])
    create = generated_acquisition.create_generated_playlist
    monkeypatch.setattr(generated_acquisition, "create_generated_playlist", lambda store, title, tracks, *args, **kwargs:
                        create(store, title, tracks[1:], *args, **kwargs))
    assert c.start(playlist_id=pid)["ok"]
    assert remote.ids == ["v5", "v11", "v16"]
    assert c.session.initial_tracks == []
    assert c.session.directions.seed["video_id"] == "v5"
    assert set(c.session.choices) == {"v5"}


@pytest.mark.parametrize("playlist_id", [True, False, -1, 0, 1.5, "1", [], {}, 2**63])
def test_playlist_seed_route_rejects_invalid_ids(poc, playlist_id):
    c, remote, frames, *_ = poc
    app = FastAPI()
    app.include_router(radio_routes.build(c.ctx))
    with TestClient(app) as client:
        assert client.post("/radio/start", json={"playlist_id": playlist_id}).json()["ok"] is False
    assert remote.ids == frames == []


def test_playlist_seed_route_uses_playlist_and_rejects_conflicting_seed(route_poc):
    c, remote, *_ = route_poc
    store = c.ctx.store
    c.seeds()
    store.rec_proposals.put_proposals('listening_choices', {
        'home_format': {'episodes': {'radio': 1}}}, 1000)
    iid = store.accounts.get_master_account().id
    pid = store.playlists.upsert_playlist(iid, "PLSOURCE", "My mix", 1, "", 1)
    store.playlists.set_playlist_tracks(pid, [store.tracks.track_ids_for_videos(["v8"])["v8"]])
    app = FastAPI()
    app.include_router(radio_routes.build(c.ctx))
    with TestClient(app) as client:
        assert not client.post("/radio/start", json={"playlist_id": pid, "video_id": "v1"}).json()["ok"]
        assert client.post("/radio/start", json={"playlist_id": pid}).json()["ok"]
    assert remote.ids == ["v8", "v1", "v2"]


@pytest.fixture
def playlist_start(route_poc):
    controller, *_ = route_poc
    store = controller.ctx.store
    store.rec_proposals.put_proposals('listening_choices', {
        'home_format': {'episodes': {'radio': 1}}}, 1000)
    account = store.accounts.get_master_account().id
    playlist = store.playlists.upsert_playlist(account, 'PLSOURCE', 'My mix', 1, '', 1)
    store.playlists.set_playlist_tracks(playlist, [store.tracks.track_ids_for_videos(['v8'])['v8']])
    return {'playlist_id': playlist, 'launch_id': 'playlist-launch'}


def test_retry_of_playlist_radio_launch_reuses_session(route_poc, playlist_start):
    controller, remote, frames, *_ = route_poc
    app = FastAPI()
    app.include_router(radio_routes.build(controller.ctx))
    request = playlist_start
    with TestClient(app) as client:
        first = client.post('/radio/start', json=request).json()
        assert first['ok'], first
        session = controller.session
        retry = client.post('/radio/start', json=request).json()
        assert retry['ok'], retry
        assert (len(remote.creations), len(frames)) == (1, 1)
        assert controller.session is session
        new_launch = client.post('/radio/start', json={**request, 'launch_id': 'new-playlist-launch'}).json()
        assert new_launch['ok'], new_launch
        newest = controller.session
        serial = controller.tuning_serial
        retry = client.post('/radio/start', json=request).json()
        assert controller.session is newest
        assert retry['launch_id'] == 'new-playlist-launch'
        assert controller.tuning_serial == serial
    assert (len(remote.creations), len(frames)) == (2, 2)
    assert controller.session is not session


def test_retry_of_playlist_radio_launch_after_reopen_reuses_saved_episode(route_poc, playlist_start):
    controller, remote, frames, *_ = route_poc
    request = playlist_start
    app = FastAPI()
    app.include_router(radio_routes.build(controller.ctx))
    with TestClient(app) as client:
        first = client.post('/radio/start', json=request).json()
        assert first['ok'], first
    saved = controller.persistence.load()
    assert saved['launch_id'] == request['launch_id']
    controller.suspend()
    restored = type(controller)(controller.ctx)
    restored.ctx.radio = restored
    reopened_app = FastAPI()
    reopened_app.include_router(radio_routes.build(restored.ctx))
    try:
        with TestClient(reopened_app) as client:
            retry = client.post('/radio/start', json=request).json()
        assert (len(remote.creations), len(frames)) == (1, 1)
        assert retry['ok'] and retry.get('joined') and not retry['active'], retry
        assert retry['can_play_songs'] is True
        assert retry['resume_player']['radio_session_id'] == saved['episode_id']
        assert restored.persistence.load()['episode_id'] == saved['episode_id']
    finally:
        restored.suspend()
        restored.work.coordinator.call(restored.stop_workers)


def test_older_playlist_radio_retry_after_reopen_keeps_newer_checkpoint(route_poc, playlist_start):
    controller, remote, frames, *_ = route_poc
    store = controller.ctx.store
    first = playlist_start
    newest = {**first, 'launch_id': 'later-playlist-launch'}
    app = FastAPI()
    app.include_router(radio_routes.build(controller.ctx))
    with TestClient(app) as client:
        assert client.post('/radio/start', json=first).json()['ok']
        assert client.post('/radio/start', json=newest).json()['ok']
    checkpoint = store.radio_checkpoints.load()
    controller.suspend()
    restored = type(controller)(controller.ctx)
    restored.ctx.radio = restored
    reopened_app = FastAPI()
    reopened_app.include_router(radio_routes.build(restored.ctx))
    with TestClient(reopened_app) as client:
        client.post('/radio/start', json=first).raise_for_status()
        retry = client.post('/radio/start', json=newest).json()
    assert retry['ok'] and retry['joined'], retry
    assert retry['resume_player']['radio_session_id'] == checkpoint[0]['episode_id']
    assert restored.tuning_serial == 0
    assert store.radio_checkpoints.load() == checkpoint
    assert len(remote.creations) == len(frames) == 2


def test_radio_start_retry_preserves_later_song_choice(route_poc, playlist_start):
    controller, remote, frames, *_ = route_poc
    request = playlist_start
    app = FastAPI()
    app.include_router(radio_routes.build(controller.ctx))
    with TestClient(app) as client:
        assert client.post('/radio/start', json=request).json()['ok']
        session = controller.session
        play(controller, 'v8')
        state = client.get('/radio/status').json()
        branch = next(direction for direction in state['directions'] if direction['active'])
        target = branch['tracks'][2]['video_id']
        selection = {'proposal_id': branch['id'], 'menu_id': state['menu_id'], 'video_id': target}
        assert client.post('/radio/select', json=selection).json()['ok']
        serial = controller.tuning_serial
        assert client.post('/radio/start', json=request).json()['joined']
        assert controller.session is session and controller.tuning_serial == serial
        assert len(remote.creations) == len(frames) == 1
        controller.advance(session)
    assert target in remote.ids
    assert len(frames) == 2
    assert frames[-1]['url'].endswith(f'v={target}&list=PLSESSION')


def test_radio_retry_after_lost_create_response_does_not_repeat_provider_write(route_poc, playlist_start, monkeypatch):
    controller, remote, frames, *_ = route_poc
    store = controller.ctx.store
    request = playlist_start
    app = FastAPI()
    app.include_router(radio_routes.build(controller.ctx))
    create = generated_acquisition.create_generated_playlist

    def lose_response(*args, **kwargs):
        create(*args, **kwargs)
        raise TimeoutError('Provider response was lost')

    with monkeypatch.context() as provider:
        provider.setattr(generated_acquisition, 'create_generated_playlist', lose_response)
        with TestClient(app) as client:
            result = client.post('/radio/start', json=request).json()
            assert not result['ok'] and result['reason'] == 'Provider response was lost'
            assert len(remote.creations) == 1 and not frames
    assert store.radio_checkpoints.load()[0] is None
    restored = type(controller)(controller.ctx)
    restored.ctx.radio = restored
    reopened_app = FastAPI()
    reopened_app.include_router(radio_routes.build(restored.ctx))
    with TestClient(reopened_app) as client:
        assert not client.post('/radio/start', json=request).json()['ok']
        assert len(remote.creations) == 1 and not frames
        assert client.post('/radio/start', json={**request, 'launch_id': 'explicit-new'}).json()['ok']
    assert len(remote.creations) == 2 and len(frames) == 1


class CreateInterrupted(BaseException):
    """Simulate process exit before Start can handle the provider response."""


@pytest.mark.parametrize(('failure', 'reopen'), [(TimeoutError, False), (TimeoutError, True),
                                                (CreateInterrupted, True), (None, True)])
def test_seeded_radio_retry_adopts_the_original_provider_playlist(route_poc, monkeypatch, reopen, failure):
    controller, remote, frames, *_ = route_poc
    ctx = controller.ctx
    ctx.store.settings.set_setting('onboard_listening_format', 'radio')
    offer = controller.seeds()
    request = {'launch_id': 'seeded-radio-start', 'video_id': offer['tracks'][0]['video_id'],
               'menu_id': offer['menu_id']}
    saved = {}
    visible = ['PL_DECOY']

    def create(title, description, *, video_ids):
        assert not saved, 'Retry issued another create'
        recovery = ctx.store.radio_checkpoints.pending_seeded_launch()
        receipts = ctx.store.radio_checkpoints.launch_receipts()
        assert recovery['launch_id'] == request['launch_id']
        assert receipts[request['launch_id']] == recovery['episode_id']
        local = [p for p in ctx.store.playlists.get_playlists()
                 if p.playlist_scope_id == f"@playlist:import:radio:{recovery['episode_id']}"]
        assert len(local) == 1 and local[0].provider_playlist_id is None
        assert [row['video_id'] for row in ctx.store.charts.playlist_tracks_detail(local[0].id)] == video_ids
        detail = {'title': title, 'description': description, 'trackCount': 1,
                  'tracks': [{'videoId': video_id} for video_id in video_ids]}
        saved.update(PL_ORIGINAL=detail, PL_DECOY={**detail, 'description': 'Generated by TuneConsole'})
        if failure is not None:
            raise failure('Confirmation lost after creation')
        return 'PL_ORIGINAL'

    def listing(*, limit):
        return [{'playlistId': key, 'title': saved[key]['title']} for key in visible]

    monkeypatch.setattr(remote, 'create_playlist', create)
    monkeypatch.setattr(remote, 'get_library_playlists', listing, raising=False)
    monkeypatch.setattr(remote, 'get_playlist', lambda playlist, limit: saved[playlist])
    app = FastAPI()
    app.include_router(radio_routes.build(ctx))
    if failure is CreateInterrupted:
        with controller.launch_request(request['launch_id']) as launch, pytest.raises(CreateInterrupted):
            controller.start(request['video_id'], menu_id=request['menu_id'], launch=launch)
    else:
        with monkeypatch.context() as first, TestClient(app) as client:
            if failure is None:
                first.setattr(ctx.bridge, 'send_control', Mock(side_effect=
                    BridgeError('Extension disconnected before handoff', outcome='not-dispatched')))
            reply = client.post('/radio/start', json=request).json()
        assert reply['ok'] is False and reply['launch_outcome'] == 'uncertain'
    assert not frames
    if reopen:
        controller = ctx.radio = type(controller)(ctx)
        app = FastAPI()
        app.include_router(radio_routes.build(ctx))
    with TestClient(app) as client:
        if failure is not None:
            reply = client.post('/radio/start', json=request).json()
            assert reply['ok'] is False and reply['launch_outcome'] == 'uncertain'
            assert not frames
            visible.append('PL_ORIGINAL')
        with monkeypatch.context() as bridge:
            def reject_after_preparing(frame, *, intent):
                assert frame.prepare()
                controller.suspend()
                raise BridgeError('no extension connected', outcome='not-dispatched')

            if reopen:
                unavailable = Mock(side_effect=reject_after_preparing)
            else:
                unavailable = Mock(return_value=False)
            bridge.setattr(ctx.bridge, 'send_control', unavailable)
            reply = client.post('/radio/start', json=request).json()
            assert reply['ok'] is False and reply['launch_outcome'] == 'uncertain'
            recovery = ctx.store.radio_checkpoints.pending_seeded_launch()
            assert recovery['launch_id'] == request['launch_id']
            assert recovery['playlist'] == 'PL_ORIGINAL' and not recovery['dispatch_started']
            unavailable.assert_called_once()
        reply = client.post('/radio/start', json=request).json()
        assert reply['ok'] and reply['playlist_id'] == 'PL_ORIGINAL', reply
        assert client.post('/radio/start', json=request).json()['playlist_id'] == 'PL_ORIGINAL'
    assert len(frames) == 1 and frames[0]['url'].endswith('&list=PL_ORIGINAL')
    recovery = ctx.store.radio_checkpoints.pending_seeded_launch()
    assert recovery['playlist'] == 'PL_ORIGINAL' and recovery['dispatch_started']
    assert len([p for p in ctx.store.playlists.get_playlists()
                if p.playlist_scope_id == f"@playlist:import:radio:{recovery['episode_id']}"]) == 1


@pytest.mark.parametrize('player', ['before_queue', 'missing', 'wrong_song', 'wrong_playlist', 'stale', 'stopped'])
def test_seeded_radio_restart_reconciles_dispatch_without_replaying(route_poc, monkeypatch, player):
    controller, remote, frames, *_ = route_poc
    ctx = controller.ctx
    ctx.store.settings.set_setting('onboard_listening_format', 'radio')
    offer = controller.seeds()
    seed = offer['tracks'][0]['video_id']
    request = {'launch_id': 'seeded-before-exit', 'video_id': seed, 'menu_id': offer['menu_id']}
    send_control = ctx.bridge.send_control

    def interrupt(frame, *, intent):
        if player != 'before_queue':
            assert send_control(frame, intent=intent)
        raise CreateInterrupted('Process exited during playback handoff')

    with monkeypatch.context() as bridge:
        bridge.setattr(ctx.bridge, 'send_control', interrupt)
        with controller.launch_request(request['launch_id']) as launch, pytest.raises(CreateInterrupted):
            controller.start(seed, menu_id=request['menu_id'], launch=launch)
    recovery = ctx.store.radio_checkpoints.pending_seeded_launch()
    assert recovery['playlist'] == 'PLSESSION'
    assert bool(recovery['dispatch_started']) == (player != 'before_queue')

    ctx.radio = type(controller)(ctx)
    app = FastAPI()
    app.include_router(radio_routes.build(ctx))
    exact = {'playlist_ytm_id': 'PLSESSION', 'video_id': seed, 'paused': False}
    observed = {
        'wrong_song': {**exact, 'video_id': 'different'},
        'wrong_playlist': {**exact, 'playlist_ytm_id': 'PL_OTHER'},
        'stale': exact,
    }
    ctx.bridge.now_playing = observed.get(player)
    ctx.bridge.now_playing_seen_at = time.monotonic() - (9 if player == 'stale' else 0)
    newer_intent = ctx.bridge.begin_playback_intent()
    with TestClient(app) as client:
        if player != 'before_queue':
            for _ in range(2):
                result = client.post('/radio/start', json=request).json()
                assert not result['ok'] and result['launch_outcome'] == 'uncertain'
            assert ctx.radio.session is None
            assert ctx.bridge.playback_intent_current(newer_intent)
            if player == 'stopped':
                assert client.post('/radio/stop', json={'launch_id': request['launch_id']}).json()['ok']
                assert ctx.store.radio_checkpoints.pending_seeded_launch() is None
            ctx.bridge.now_playing = exact
            ctx.bridge.now_playing_seen_at = time.monotonic()
        result = client.post('/radio/start', json=request).json()
        if player == 'stopped':
            assert not result['ok']
        else:
            assert result['ok'] and result['playlist_id'] == 'PLSESSION', result
            assert ctx.radio.session.episode_id == recovery['episode_id']
            assert client.post('/radio/start', json=request).json()['joined']
        if player != 'before_queue':
            assert ctx.bridge.playback_intent_current(newer_intent)
    assert len(remote.creations) == len(frames) == 1


def test_seeded_radio_restart_prefers_published_checkpoint_over_recovery(route_poc, monkeypatch):
    controller, remote, frames, *_ = route_poc
    ctx = controller.ctx
    checkpoints = ctx.store.radio_checkpoints
    ctx.store.settings.set_setting('onboard_listening_format', 'radio')
    offer = controller.seeds()
    seed = offer['tracks'][0]['video_id']
    request = {'launch_id': 'seeded-with-saved-checkpoint', 'video_id': seed, 'menu_id': offer['menu_id']}
    app = FastAPI()
    app.include_router(radio_routes.build(ctx))
    with TestClient(app) as client:
        assert client.post('/radio/start', json=request).json()['ok']
    with monkeypatch.context() as cleanup:
        cleanup.setattr(checkpoints, 'take_seeded_launch', Mock(return_value=False))
        play(controller, seed)
    recovery = checkpoints.pending_seeded_launch()
    assert recovery['dispatch_started'] and checkpoints.load()[0]['episode_id'] == recovery['episode_id']

    ctx.bridge.now_playing = None
    ctx.radio = type(controller)(ctx)
    reopened = FastAPI()
    reopened.include_router(radio_routes.build(ctx))
    with TestClient(reopened) as client:
        replay = client.post('/radio/start', json=request).json()
    assert replay['ok'] and replay['joined'] and replay['playlist_id'] == 'PLSESSION', replay
    assert len(remote.creations) == len(frames) == 1


def test_radio_page_is_registered_and_assets_are_served(store, monkeypatch):
    from yt_playlist.web import app as webapp
    from tests.onboarding_support import publish_personal_mix

    # This checks the registered routes and their actual served assets.
    # Unrelated Home templates can compile only if a request needs them.
    monkeypatch.setattr(webapp, 'preload_home_templates', lambda env: None)
    store.settings.set_setting("last_sync_at", "1000")
    store.settings.set_setting("onboard_dismissed", "1")
    store.rec_proposals.put_proposals('listening_choices', {'home_format': {
        'episodes': {'radio': 1}}}, 1000)
    publish_personal_mix(store)
    with TestClient(webapp.create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False),
                    base_url="http://127.0.0.1", backend_options={'use_uvloop': True}) as client:
        response = client.get("/?panel=radio")
        assert response.status_code == 200
        assert 'data-dash="radio"' in response.text
        assert 'class="radio-home"' in response.text
        assert response.text.index('/static/radio-artwork.js?v=') < response.text.index('/static/radio.js?v=')
        assert '/static/radio.js?v=' in response.text
        assert '/static/app-styles.css?v=' in response.text
        assert client.get("/static/radio.js").status_code == 200
        assert client.get("/static/radio-artwork.js").status_code == 200
        assert client.get("/static/app-styles.css").status_code == 200
        assert not client.get("/radio/status").json()["active"]
