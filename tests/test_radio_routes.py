"""Radio routes use ordinary saved occurrences and app-owned launch receipts."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from yt_playlist.controllers.recommendation_jobs import CollectionCommands
from yt_playlist.rec import choice_evidence, recurring_choice_fit, recurring_choices
from yt_playlist.web.radio_session import PlaylistRadio
from yt_playlist.web.routes import radio_session as radio_routes
from tests.radio_session_support import (
    uncontended_poc, completed_radio_schema, completed_radio_store,
    completed_poc as poc, play, wait_for_preparation,
)


@pytest.fixture
def route_poc(uncontended_poc):
    # These route consumers model a user with earned On Air access. Starter
    # and locked-access behavior have their own onboarding fixtures.
    radio = uncontended_poc[0]
    radio.ctx.store.onboarding_progress.record(1000, usable=(
        'first', 'foundation', 'albums', 'discover', 'listening', 'radio', 'tv'))
    return uncontended_poc


def app_for(controller):
    controller.ctx.radio = controller
    app = FastAPI()
    app.include_router(radio_routes.build(controller.ctx))
    return app


def source_playlist(controller, videos, *, provider='PLSOURCE'):
    store = controller.ctx.store
    account = store.accounts.get_master_account().id
    playlist = store.playlists.upsert_playlist(account, provider, 'My mix', len(videos), '', 1)
    sources = store.tracks.track_ids_for_videos(videos)
    store.playlists.set_playlist_tracks(playlist, [sources[video] for video in videos])
    return playlist


def saved_videos(controller):
    return [track.get('video_id') for track in controller.session.tracks]


def saved_sessions(controller):
    return [row for row in controller.ctx.store.playlists.get_playlists()
            if row.title.startswith('Radio Session · ')]


def no_audio_replay(frames):
    assert not any(frame['type'] == 'navigate' for frame in frames)


@pytest.mark.parametrize('values', [{}, {'comfort': 2, 'theme': .5, 'energy': .5},
                                   {'comfort': True, 'theme': .5, 'energy': .5}, []])
def test_tune_route_rejects_invalid_controls_without_changing_session(poc, values):
    controller, *_ = poc
    assert controller.start()['ok']
    wait_for_preparation(controller)
    before = deepcopy(controller.session.tracks)
    with TestClient(app_for(controller)) as client:
        assert client.post('/radio/tune', json=values).json() == {
            'ok': False, 'tune_reason': 'invalid_controls'}
    assert controller.session.tracks == before


def test_routes_use_independent_playlist_session(route_poc):
    controller, _, frames, *_ = route_poc
    store = controller.ctx.store
    store.settings.set_setting('onboard_listening_format', 'radio')
    offer = controller.seeds()
    with TestClient(app_for(controller)) as client:
        assert not client.get('/radio/status').json()['active']
        assert client.get('/radio/seeds').json()['menu_id'] == offer['menu_id']
        started = client.post('/radio/start', json={
            'video_id': offer['tracks'][0]['video_id'], 'menu_id': offer['menu_id']}).json()
        assert started['ok'] and started['used_seed_menu'] == offer['menu_id']
        assert controller.session.position == -1 and controller.session.heard == []
        wait_for_preparation(controller)
        assert saved_videos(controller) == ['v1', 'v2', 'v3']
        play(controller, 'v1')
        play(controller, 'v3')
        assert client.get('/radio/status').json()['ahead'] >= 2
        assert not client.post('/radio/stop').json()['active']
        assert controller.bootstrap()['seeds'] == []
        fresh = client.get('/radio/seeds').json()
        assert fresh['tracks'] and fresh['menu_id'] != offer['menu_id']
        assert client.get('/radio/seeds').json()['menu_id'] == fresh['menu_id']
        rejected = controller.start(offer['tracks'][0]['video_id'], menu_id=offer['menu_id'])
        assert not rejected['ok'] and rejected['refresh_seeds']
    assert len(saved_sessions(controller)) == 1
    assert saved_videos(controller) == ['v1', 'v2', 'v3', 'v4', 'v5']
    no_audio_replay(frames)


@pytest.mark.parametrize('previous_release', [False, True])
def test_radio_starter_choices_keep_separate_offers_across_restart(route_poc, monkeypatch, previous_release):
    from yt_playlist.composition.playback_feedback import drain

    controller, _, frames, _, pool = route_poc
    ctx, store = controller.ctx, controller.ctx.store
    store.settings.set_setting('onboard_listening_format', 'radio')
    now = ctx.now_fn()
    monkeypatch.setattr(ctx, 'now_fn', lambda: now)

    def starter_tracks(reader, at):
        captured = recurring_choices.context(at, 'UTC', started_at=1230.)
        recurring = recurring_choices.snapshot('radio_seed', captured, {
            track['video_id']: {'cues': {track['video_id']: 1.}} for track in pool[:16]}, None)
        return pool[:16], {}, recurring

    monkeypatch.setattr('yt_playlist.rec.radio_startup.starter_tracks', starter_tracks)

    def click(client, current, offer, position, launch_id):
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
        assert result['entries'][0]['videoId'] == request['video_id']
        wait_for_preparation(current)
        assert current.work.wait(5)
        for _ in range(16):
            current.work.command(drain, store, limit=128)
            assert current.work.wait(5)
            if not store.playback_feedback.pending():
                break
        assert not store.playback_feedback.pending()
        return request, current.session.episode_id

    with TestClient(app_for(controller)) as first:
        original = first.get('/radio/seeds').json()
        assert controller.work.wait(5)
    unused_restart = PlaylistRadio(ctx)
    with TestClient(app_for(unused_restart)) as first:
        assert first.get('/radio/seeds').json()['menu_id'] == original['menu_id']
        first_request, first_episode = click(first, unused_restart, original, 7, 'first-radio-click')
        if previous_release:
            store.settings.delete_setting('radio_used_seed_menu')
    unused_restart.work.command(unused_restart.stop_workers)

    restarted = PlaylistRadio(ctx)
    with TestClient(app_for(restarted)) as second:
        assert restarted.bootstrap()['seeds'] == []
        assert restarted.bootstrap()['state']['used_seed_menu'] == original['menu_id']
        offer = second.get('/radio/seeds').json()
        assert restarted.work.wait(5)
        assert offer['menu_id'] != original['menu_id']
        assert second.post('/radio/start', json={**first_request, 'launch_id': 'stale-tab'}).json() == {
            'ok': False, 'refresh_seeds': True}
        assert len(saved_sessions(restarted)) == 1
        second_request, second_episode = click(second, restarted, offer, 1, 'second-radio-click')
        assert second_episode != first_episode
        intent = ctx.bridge.current_playback_intent()
        assert second.post('/radio/start', json=second_request).json()['joined']
        assert second.post('/radio/start', json={**first_request, 'launch_id': 'other-stale-tab'}).json() == {
            'ok': False, 'refresh_seeds': True}
        assert ctx.bridge.current_playback_intent() == intent
        assert len(saved_sessions(restarted)) == 2
    restarted.work.command(restarted.stop_workers)

    ledger = store.rec_ledger.evidence()
    menu_ids = [original['menu_id'], offer['menu_id']]
    events = [row for row in ledger.records('response') if row['opportunity_id'] in menu_ids]
    choices = [row for row in events if row['kind'] == 'choice']
    assert {(row['opportunity_id'], row['option_id'], row['details']['episode_id']) for row in choices} == {
        (original['menu_id'], first_request['video_id'], first_episode),
        (offer['menu_id'], second_request['video_id'], second_episode)}
    assert len(choices) == 2
    offers = [ledger.get('opportunity', menu_id) for menu_id in menu_ids]
    rows = recurring_choice_fit.observations(offers, events, now, attribution=3600,
                                            since=1234.)['radio_seed']
    assert [(row.episode, row.options[row.selected][0], len(row.options)) for row in rows] == [
        (first_episode, 7, 16), (second_episode, 1, 16)]
    no_audio_replay(frames)


def test_cleanup_keeps_active_radio_before_first_listen_and_radio_continues(route_poc, monkeypatch):
    from tests.test_generated_playlists import _seed_generated_at

    controller, remote, *_ = route_poc
    ctx = controller.ctx
    assert controller.start()['ok']
    wait_for_preparation(controller)
    session = controller.session
    assert session.local_id not in ctx.store.charts.get_playlist_playback_stats()
    mirror = ctx.store.youtube.mirror_state(session.local_id)
    assert controller.collection_protected_playlist() == mirror['provider_playlist_id']
    account = ctx.store.accounts.get_master_account().id
    idle_id, idle_playlist, _ = _seed_generated_at(ctx.store, account, ctx.now_fn() - 8 * 86400, n=2)
    remote.playlists[idle_playlist] = {'title': 'Old generated mix',
        'description': 'Generated by TuneConsole', 'tracks': [remote._track(f'{idle_playlist}{i}') for i in range(2)]}
    now = ctx.now_fn()
    monkeypatch.setattr(ctx, 'now_fn', lambda: now + 19)
    CollectionCommands.for_context(ctx, controller.work).generated(full=True)
    assert ctx.store.playlists.get_playlist(idle_id) is None
    assert idle_playlist not in remote.playlists
    assert ctx.store.playlists.get_playlist(session.local_id) is not None
    initial = saved_videos(controller)
    for video in initial:
        play(controller, video)
    assert saved_videos(controller)[:len(initial)] == initial
    assert len(saved_videos(controller)) > len(initial)
    assert controller.status()['ahead'] >= 2


@pytest.mark.parametrize('restored', [False, True])
def test_status_polls_project_saved_session_without_loading_seed_menu(route_poc, monkeypatch, restored):
    controller, _, frames, *_ = route_poc
    assert controller.start()['ok']
    play(controller, 'v1')
    before = controller.status()
    controller.work.command(controller.stop_workers)
    if restored:
        controller = PlaylistRadio(controller.ctx)

    def no_seed_work(*args, **kwargs):
        pytest.fail('Status performed starter-menu work')

    monkeypatch.setattr(controller, 'bootstrap', no_seed_work)
    monkeypatch.setattr(controller, '_eligible_seeds', no_seed_work)
    prepared = []
    with monkeypatch.context() as status_only:
        if restored:
            # /radio/status schedules background warm-up via prepare(); pause it
            # during the polls so the assertion checks status() projection itself
            # rather than racing the background join() thread.
            status_only.setattr(controller, 'prepare', lambda: prepared.append(True))
        with TestClient(app_for(controller)) as client:
            for _ in range(2):
                state = client.get('/radio/status').json()
                assert state['episode_id'] == before['episode_id']
                assert [row['key'] for row in state['history']] == [row['key'] for row in before['history']]
                assert state['title'] == before['title']
        if restored:
            assert prepared and controller.session is None
    if restored:
        # Also verify the real background prepare() restores the saved session
        # without loading starter-menu seeds or replaying audio.
        controller.prepare()
        assert controller.work.wait(5)
        controller.work.command(controller.stop_workers)
    no_audio_replay(frames)


def test_playlist_seed_preserves_source_order_and_continues_in_a_separate_playlist(poc):
    controller, _, frames, *_ = poc
    videos = ['v8', 'v5', 'v11', 'v16']
    playlist = source_playlist(controller, videos)
    original = controller.ctx.store.playlists.get_playlist_track_ids(playlist)
    result = controller.start(playlist_id=playlist)
    assert result['ok'] and [row['videoId'] for row in result['entries']] == videos
    assert controller.session.local_id != playlist
    assert saved_videos(controller) == videos
    play(controller, 'v16')
    assert saved_videos(controller)[:4] == videos and len(saved_videos(controller)) == 6
    assert controller.ctx.store.playlists.get_playlist_track_ids(playlist) == original
    no_audio_replay(frames)


def test_explicit_playlist_launch_validates_before_replacing_current_session(route_poc):
    controller, *_ = route_poc
    assert controller.start()['ok']
    play(controller, 'v1')
    old = controller.session
    with TestClient(app_for(controller)) as client:
        for playlist in (999, source_playlist(controller, [])):
            assert not client.post('/radio/start', json={'playlist_id': playlist}).json()['ok']
            assert controller.session is old and not old.stop.is_set()
    playlist = source_playlist(controller, ['v8'])
    assert controller.start(playlist_id=playlist)['ok']
    assert old.stop.is_set() and controller.session is not old
    assert controller.session.tracks[0]['video_id'] == 'v8'


def test_playlist_launch_preserves_unavailable_slots_and_accepts_recordings_outside_prepared_pool(poc):
    controller, *_ = poc
    store = controller.ctx.store
    store.tracks.upsert_track('v8', 'Song 8', 'Artist 8', '', None, available=0)
    store.tracks.upsert_track('v40', 'Outside pool', 'New artist', '', 200)
    playlist = source_playlist(controller, ['v8', 'v40'])
    original = store.playlists.device_playlist(playlist)['entries']
    result = controller.start(playlist_id=playlist)
    assert result['ok']
    entries = result['entries']
    assert [row['recordingId'] for row in entries[:2]] == [row['recording_id'] for row in original]
    assert entries[0]['title'] == 'Song 8'
    assert entries[0]['recordingId'] and 'source' not in entries[0]
    assert entries[1]['videoId'] == 'v40'
    # Generic continuation preserves saved occurrence order while skipping
    # a concrete media failure, independently of output confirmation.
    continued = controller.recording_transition(result['episode_id'], entries[0]['occurrenceId'],
        advance=True, unplayed=True, unplayed_reason='Radio occurrence has no playable source')
    assert continued['ok'] and continued['entries'][0]['videoId'] == 'v40'


def test_partial_provider_creation_cannot_truncate_saved_seed_order(poc, monkeypatch):
    controller, remote, frames, *_ = poc
    videos = ['v8', 'v5', 'v11', 'v16']
    playlist = source_playlist(controller, videos)
    create = remote.create_playlist

    def omit_first(title, description, *, video_ids=None):
        return create(title, description, video_ids=list(video_ids or [])[1:])

    monkeypatch.setattr(remote, 'create_playlist', omit_first)
    result = controller.start(playlist_id=playlist)
    assert result['ok'] and [row['videoId'] for row in result['entries']] == videos
    wait_for_preparation(controller)
    assert saved_videos(controller) == videos
    assert controller.session.directions.seed['video_id'] == 'v8'
    no_audio_replay(frames)


@pytest.mark.parametrize('playlist_id', [True, False, -1, 0, 1.5, '1', [], {}, 2**63])
def test_playlist_seed_route_rejects_invalid_ids(poc, playlist_id):
    controller, remote, frames, *_ = poc
    with TestClient(app_for(controller)) as client:
        assert not client.post('/radio/start', json={'playlist_id': playlist_id}).json()['ok']
    assert not remote.playlists and not frames and not saved_sessions(controller)


def test_playlist_seed_route_uses_playlist_and_rejects_conflicting_seed(route_poc):
    controller, *_ = route_poc
    playlist = source_playlist(controller, ['v8'])
    with TestClient(app_for(controller)) as client:
        assert not client.post('/radio/start', json={'playlist_id': playlist, 'video_id': 'v1'}).json()['ok']
        assert client.post('/radio/start', json={'playlist_id': playlist}).json()['ok']
    wait_for_preparation(controller)
    assert saved_videos(controller) == ['v8', 'v1', 'v2']


@pytest.fixture
def playlist_start(route_poc):
    controller, *_ = route_poc
    return {'playlist_id': source_playlist(controller, ['v8']), 'launch_id': 'playlist-launch'}


def test_retry_of_playlist_radio_launch_reuses_session_and_keeps_newer_launch(route_poc, playlist_start):
    controller, _, frames, *_ = route_poc
    with TestClient(app_for(controller)) as client:
        first = client.post('/radio/start', json=playlist_start).json()
        assert first['ok'], first
        session = controller.session
        assert client.post('/radio/start', json=playlist_start).json()['joined']
        assert controller.session is session and len(saved_sessions(controller)) == 1
        newest_request = {**playlist_start, 'launch_id': 'new-playlist-launch'}
        assert client.post('/radio/start', json=newest_request).json()['ok']
        newest, serial = controller.session, controller.tuning_serial
        replay = client.post('/radio/start', json=playlist_start).json()
        assert replay['launch_id'] == playlist_start['launch_id']
        assert controller.session is newest and controller.tuning_serial == serial
    assert controller.session is not session and len(saved_sessions(controller)) == 2
    no_audio_replay(frames)


@pytest.mark.parametrize('older_first', [False, True])
def test_retry_after_reopen_keeps_saved_episode_and_newer_receipt(route_poc, playlist_start, older_first):
    controller, _, frames, *_ = route_poc
    newest = {**playlist_start, 'launch_id': 'later-launch'} if older_first else playlist_start
    with TestClient(app_for(controller)) as client:
        assert client.post('/radio/start', json=playlist_start).json()['ok']
        if older_first:
            assert client.post('/radio/start', json=newest).json()['ok']
    wait_for_preparation(controller)
    saved = controller.persistence.load()
    controller.work.command(controller.stop_workers)
    restored = PlaylistRadio(controller.ctx)
    intent = controller.ctx.bridge.current_playback_intent()
    with TestClient(app_for(restored)) as client:
        if older_first:
            client.post('/radio/start', json=playlist_start).raise_for_status()
        replay = client.post('/radio/start', json=newest).json()
    assert replay['ok'] and replay['joined'], replay
    assert restored.persistence.load()['episode_id'] == saved['episode_id']
    assert restored.tuning_serial == 0
    assert controller.ctx.bridge.current_playback_intent() == intent
    assert len(saved_sessions(restored)) == (2 if older_first else 1)
    no_audio_replay(frames)


def test_radio_start_retry_preserves_later_song_choice(route_poc, playlist_start):
    controller, _, frames, *_ = route_poc
    with TestClient(app_for(controller)) as client:
        assert client.post('/radio/start', json=playlist_start).json()['ok']
        session = controller.session
        play(controller, 'v8')
        state = client.get('/radio/status').json()
        branch = next(direction for direction in state['directions'] if direction['active'])
        target = branch['tracks'][2]
        selection = {'proposal_id': branch['id'], 'menu_id': state['menu_id'], 'video_id': target['video_id']}
        selected = client.post('/radio/select', json=selection).json()
        assert selected['ok'] and selected['entries'][0]['recordingKey'] == target['key']
        wait_for_preparation(controller)
        before = deepcopy(session.tracks)
        serial = controller.tuning_serial
        assert client.post('/radio/start', json=playlist_start).json()['joined']
        assert controller.session is session and controller.tuning_serial == serial
        assert session.tracks == before and len(saved_sessions(controller)) == 1
    no_audio_replay(frames)


@pytest.mark.parametrize('failure', ['create_missing', 'create_reply_lost', 'read_failed', 'disconnected'])
def test_provider_failure_does_not_gate_launch_or_replay_audio(route_poc, playlist_start, monkeypatch, failure):
    controller, remote, frames, *_ = route_poc

    def unavailable(*args, **kwargs):
        raise OSError('Provider temporarily unavailable')

    if failure == 'create_reply_lost':
        remote.fail_after_create = True
    elif failure == 'create_missing':
        monkeypatch.setattr(remote, 'create_playlist', unavailable)
    elif failure == 'read_failed':
        monkeypatch.setattr(remote, 'get_playlist', unavailable)
    else:
        monkeypatch.setattr(controller.ctx, 'client_provider', dict)
    with TestClient(app_for(controller)) as client:
        first = client.post('/radio/start', json=playlist_start).json()
        assert first['ok'] and first['entries'][0]['videoId'] == 'v8', first
        wait_for_preparation(controller)
        episode, playlist = controller.session.episode_id, controller.session.local_id
        replay = client.post('/radio/start', json=playlist_start).json()
        assert replay['ok'] and replay['joined']
        assert controller.session.episode_id == episode and controller.session.local_id == playlist
        assert len(saved_sessions(controller)) == 1
    no_audio_replay(frames)


@pytest.mark.parametrize('player', ['missing', 'wrong_song', 'wrong_playlist', 'stale', 'paused'])
def test_seeded_restart_uses_app_receipt_without_playback_report(route_poc, player):
    controller, _, frames, *_ = route_poc
    ctx = controller.ctx
    ctx.store.settings.set_setting('onboard_listening_format', 'radio')
    offer = controller.seeds()
    request = {'launch_id': 'seeded-before-exit', 'video_id': offer['tracks'][0]['video_id'],
               'menu_id': offer['menu_id'], 'seed_playback_id': 'app-knows-this-dispatch'}
    with TestClient(app_for(controller)) as client:
        started = client.post('/radio/start', json=request).json()
        assert started['ok'], started
    wait_for_preparation(controller)
    controller.work.command(controller.stop_workers)
    saved = controller.persistence.load()
    exact = {'video_id': request['video_id'], 'playlist_ytm_id': 'PL_UNUSED', 'paused': False}
    ctx.bridge.now_playing = {'missing': None, 'wrong_song': {**exact, 'video_id': 'unrelated'},
        'wrong_playlist': {**exact, 'playlist_ytm_id': 'OTHER'}, 'stale': exact,
        'paused': {**exact, 'paused': True}}[player]
    ctx.bridge.now_playing_seen_at = 0
    restored = PlaylistRadio(ctx)
    newer_intent = ctx.bridge.begin_playback_intent()
    with TestClient(app_for(restored)) as client:
        for _ in range(2):
            replay = client.post('/radio/start', json=request).json()
            assert replay['ok'] and replay['joined'], replay
        assert client.get('/radio/launch/seeded-before-exit').json()['ok']
    assert restored.persistence.load()['episode_id'] == saved['episode_id']
    assert ctx.bridge.playback_intent_current(newer_intent)
    assert len(saved_sessions(restored)) == 1
    no_audio_replay(frames)


def test_radio_page_is_registered_and_assets_are_served(store, monkeypatch):
    from yt_playlist.web import app as webapp
    from tests.onboarding_support import publish_personal_mix

    monkeypatch.setattr(webapp, 'preload_home_templates', lambda env: None)
    store.settings.set_setting('last_sync_at', '1000')
    store.settings.set_setting('onboard_dismissed', '1')
    store.rec_proposals.put_proposals('listening_choices', {'home_format': {
        'episodes': {'radio': 1}}}, 1000)
    publish_personal_mix(store)
    store.onboarding_progress.record(1000, usable=(
        'first', 'foundation', 'albums', 'discover', 'listening', 'radio', 'tv'))
    with TestClient(webapp.create_app(store, dict, now_fn=lambda: 1000, background_work=False),
                    base_url='http://127.0.0.1', backend_options={'use_uvloop': True}) as client:
        response = client.get('/?panel=radio')
        assert response.status_code == 200
        assert 'data-home-panel="radio"' in response.text
        fragment = client.get('/?panel=radio&fragment=1')
        assert fragment.status_code == 200 and 'class="radio-home"' in fragment.text
        assert response.text.index('/static/radio-artwork.js?v=') < response.text.index('/static/radio.js?v=')
        for path in ('radio.js', 'radio-artwork.js', 'app-styles.css'):
            assert f'/static/{path}?v=' in response.text
            assert client.get(f'/static/{path}').status_code == 200
        assert not client.get('/radio/status').json()['active']


def test_active_radio_bootstrap_and_history_skip_seed_offer_and_catalog_requeries(poc, monkeypatch):
    from yt_playlist.web import app as webapp

    controller, *_ = poc
    store = controller.ctx.store
    assert controller.start()['ok']
    wait_for_preparation(controller)
    session = controller.session
    assert session is not None
    session.tracks[0].update(duration=180, rating_status='LIKE', liked=True)
    session.heard.append(session.tracks[0])
    session.position = session.furthest = 0
    first_title = session.tracks[0]['title']

    seed_offer_calls = []
    monkeypatch.setattr(controller, '_seed_offer', lambda *args, **kwargs: seed_offer_calls.append(1) or (None, ()))
    catalog_calls = []
    monkeypatch.setattr(store.radio_catalog, 'recording_details',
                        lambda keys: catalog_calls.append(keys) or {})
    duration_calls = []
    monkeypatch.setattr(store.tracks, 'durations_for_videos',
                        lambda videos: duration_calls.append(videos) or {})

    assert controller.is_active() is True
    boot = controller.bootstrap()
    assert boot['state']['active'] is True
    assert boot['seeds'] == []
    assert seed_offer_calls == []

    tracks = controller.history_tracks(boot['state'])
    assert len(tracks) == 1 and tracks[0]['title'] == first_title
    assert tracks[0]['rating_status'] == 'LIKE' and tracks[0]['liked'] is True
    assert catalog_calls == []
    assert duration_calls == []

    controller.record_rating(session.tracks[0]['recording_id'], 'INDIFFERENT', controller.ctx.now_fn() + 1)
    updated = controller.history_tracks(boot['state'])
    assert updated[0]['rating_status'] == 'INDIFFERENT' and updated[0]['liked'] is False

    # Full Home ?panel=radio renders inline when radio is active.
    store.settings.set_setting('last_sync_at', '1000')
    store.settings.set_setting('onboard_dismissed', '1')
    store.onboarding_progress.record(1000, usable=(
        'first', 'foundation', 'albums', 'discover', 'listening', 'radio', 'tv'))
    monkeypatch.setattr(webapp, 'preload_home_templates', lambda env: None)
    app = webapp.create_app(store, dict, now_fn=lambda: 1000, background_work=False)
    app.state.ctx.radio = controller
    with TestClient(app, base_url='http://127.0.0.1') as client:
        direct = client.get('/?panel=radio')
        assert direct.status_code == 200
        assert direct.context['home_panel_deferred'] is False
        assert first_title in direct.text
        assert 'data-home-skeleton' not in direct.text
        assert seed_offer_calls == []
        assert catalog_calls == []
        assert duration_calls == []
