"""Playback admission, projection and optional acquisition need no database or ASGI app."""
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import Mock
import json
from threading import Event, RLock

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.controllers.playback_observations import PlaybackObservations, admit, player_projection
from yt_playlist.controllers.playback_commands import PlaybackCommands
from yt_playlist.controllers.playback_choices import PlaybackChoices
from yt_playlist.controllers.tv_commands import playback_message
from yt_playlist.controllers.tv_artwork import TVArtwork, artwork_value
from yt_playlist.controllers.audio_capture import AudioCapture
from yt_playlist.controllers.radio_commands import RadioCommands
from yt_playlist.rec import audio_vibe_prediction

pytestmark = pytest.mark.usefixtures('no_database')


def test_admission_is_exact_account_scoped_and_detaches_mutable_frames():
    accounts = [NS(id=1, brand_account_id='brand'), NS(id=2, brand_account_id='other')]
    body = dict(brandId='brand', brandKnown=True, title='Title', videoId='video')
    observation = admit('live', accounts, body, 20)
    body['title'] = 'Later'
    assert observation.account_id == 1 and observation.body['title'] == 'Title'
    assert admit('live', accounts + [NS(id=3, brand_account_id='brand')], body, 20) is None
    assert admit('live', accounts, {**body, 'muted': True}, 20) is None
    assert admit('player', accounts, dict(kind='rate', brandId='brand', brandKnown=False), 20) is None


@pytest.mark.parametrize('status,kind', [('LIKE', 'save'), ('DISLIKE', 'experience'),
                                         ('INDIFFERENT', 'experience')])
def test_rating_has_a_direction_and_only_a_like_counts_as_a_save(status, kind):
    ledger, respond = Mock(), Mock()
    ledger.choice_playback.return_value = dict(at=80., opportunity_id='menu', option_id='option',
                                               choice_action_id='launch')
    choices = PlaybackChoices(ledger, paused=lambda: False, opportunity=Mock(),
                              respond=respond, horizon=lambda: 600.)
    choices.observe_rating(3, 'playlist', 'video', 7, 100000, 101., status)
    ledger.choice_playback.assert_called_once_with(3, 'playlist', 'video', 100., 600.)
    assert respond.call_args.args == ('menu', kind, 101.)
    details = respond.call_args.kwargs['details']
    assert details['rating_status'] == status
    assert details['start_at'] == 80.
    assert details['choice_action_id'] == 'launch'
    assert details['requested_at'] == 100.


def test_projection_separates_confirmed_ratings_and_exit_evidence():
    body = dict(kind='rate', url='https://music.youtube.com/youtubei/v1/like/like',
        body=json.dumps({'target': {'videoId': 'exact-video'}}), phase='settled', success=True, httpStatus=200)
    assert player_projection(body)['rating'] == 'LIKE'
    assert player_projection({**body, 'success': False})['rating'] is None
    assert player_projection(dict(kind='track_exit', videoId='exact-video', position=11))['exit']


def test_admitted_observation_uses_durable_capture_before_projection():
    ports = [Mock() for _ in range(5)]
    accounts, tracks, history, settings, events = ports
    accounts.get_accounts.return_value = [NS(id=3, brand_account_id='')]
    capture, confirmed, exit = [Mock() for _ in range(3)]
    command = PlaybackObservations(*ports, capture=capture,
        album_context=Mock(), record_playback=Mock(), capture_start=Mock(), observe_exit=exit,
        rating_observations=Mock(), confirmed_rating=confirmed, observe_rating=Mock(),
        reconcile_ratings=Mock())
    frame = dict(kind='ended', brandId='', videoId='video', position=100, duration=100)
    assert command.observe('player', frame, 20)
    capture.assert_called_once_with('player', 3, frame, 20)
    events.record_player_event.assert_not_called()
    command.project(admit('player', accounts.get_accounts(), frame, 20), capture_id='durable')
    assert events.record_player_event.call_args.kwargs == {'capture_id': 'durable'}
    assert exit.call_args.args[0:4] == (3, None, 'video', 'ended')
    confirmed.assert_not_called()


def test_status_joins_captured_player_state_with_explicit_library_ports():
    player = NS(now_playing={'video_id': 'video', 'playlist_ytm_id': 'remote'}, now_playing_seen_at=98,
                connected=True, resumable_player=None)
    tracks = Mock()
    tracks.duration_for_video.return_value = 210
    tracks.thumbnail_for_video.return_value = 'art'
    collection = Mock()
    collection.playback_source.return_value = dict(kind='playlist', id=4, title='Saved')
    playlists = Mock()
    playlists.playback_context_entries.return_value = [{'id': 1, 'video_id': 'video'}]
    command = PlaybackCommands(player, Mock(), tracks, playlists, Mock(), collection,
        radio=None, work=Mock(), now=lambda: 20, ops=Mock(), rating=lambda video: {'status': 'LIKE'},
        identity=Mock(), duration=Mock(), record_next=Mock(), paused=lambda: False,
        measure=Mock(), logger=Mock(), monotonic=lambda: 100)
    state = command.status()
    assert state['now_playing']['duration'] == 210 and state['now_playing']['source']['url'] == '/playlist/4'
    command.monotonic = lambda: 110
    assert command.status()['now_playing'] is None


def test_tv_event_interpretation_and_artwork_acquisition_never_get_a_player_port():
    pl = NS(account_id=7, provider_playlist_id='exact-playlist')
    item = dict(video_id='exact-video', title='Video', artist='Artist', duration=120)
    frame = playback_message(pl, [item], [NS(id=7, brand_account_id='brand')],
        dict(kind='tick', video_id='exact-video', position='12'))
    assert frame['brandId'] == 'brand' and frame['videoId'] == 'exact-video'
    with pytest.raises(ValueError):
        playback_message(pl, [item], [NS(id=7, brand_account_id='brand')],
                         dict(kind='tick', video_id='exact-video', position='nan'))
    proposals, observations = Mock(), Mock()
    proposals.get_proposals.return_value = {}
    observations.publish_artwork.return_value = True
    command = TVArtwork(proposals, observations, images=lambda name: (['local'], {}),
        search=lambda name: ([], True), vendor=lambda name, now: (['remote'], False, 500))
    assert command.prepare(['Artist'], 20) is False
    observations.publish_artwork.assert_called_once_with(
        'artist', artwork_value(['local', 'remote'], 20, True, 500), 20,
        observations.artwork_observation.return_value, name='Artist', complete=False)


def test_audio_feedback_reuses_frozen_prediction_and_rejects_bad_samples_before_write():
    captures, predict = Mock(), Mock(return_value={'model': 'captured'})
    captures.playback.return_value = {'video_id': 'video'}
    captures.samples.return_value = [{'id': 'one', 'video_id': 'video'}]
    captures.feedback.return_value = {'sample_ids': ['one'], 'prediction': {'model': 'frozen'}}
    command = AudioCapture(captures, publication=nullcontext(), enabled=lambda: False, now=lambda: 20, predict=predict)
    command.feedback('run', ['one'], [], audio_vibe_prediction.TAXONOMY_VERSION)
    assert captures.save_feedback.call_args.args[4] == {'model': 'frozen'}
    predict.assert_not_called()
    captures.save_feedback.reset_mock()
    with pytest.raises(ValueError):
        command.feedback('run', ['missing'], [], audio_vibe_prediction.TAXONOMY_VERSION)
    captures.save_feedback.assert_not_called()


def test_radio_capture_keeps_policy_groups_and_candidates_in_one_read_view(monkeypatch):
    from yt_playlist.rec import embedding_vectors, group_viz
    from yt_playlist.repos import live_group_queries
    from yt_playlist.rec.radio_candidate_inputs import prepared_inputs
    reader = Mock()
    reader._published_group_graph = None
    reader.rec_model.recording_state.return_value = NS(generation='generation')
    reader.rec_model.recording_encoder.return_value = 'model'
    group = {'id': 3, 'group_id': 'group-3', 'name': 'Group'}
    head = {'groups': [group]}
    monkeypatch.setattr(group_viz, 'prepared', lambda value, **kwargs: head)
    monkeypatch.setattr(live_group_queries, 'adjacency_map',
                        lambda conn: pytest.fail('Radio input capture must not read the entire graph'))
    active = []
    @contextmanager
    def read_view(**kwargs):
        active.append(reader)
        try:
            yield reader
        finally:
            active.clear()
    store = NS(_read_only=False, _lock=NS(held_by_current_thread=False), read_view=read_view)
    monkeypatch.setattr(embedding_vectors, 'content_space_id', lambda *args, **kwargs: 'space')
    def capture(value):
        assert active == [value]
        return {'blocked'}, {'muted'}
    def capture_prepared(value, modes, blocked, muted, comfort):
        assert active == [value]
        assert modes == {'group-3': {**group, 'label': 'Group'}}
        assert blocked == {'blocked'} and muted == {'muted'} and comfort == .5
        return {'group-3': ['detached']}
    prepared = NS(capture_inputs=capture_prepared)
    result = prepared_inputs(store, prepared=prepared, capture=capture)
    assert not active
    assert result[:3] == ('generation', 'model', 'space')
    assert result[-1] == {'group-3': ['detached'], '_group_head': head}


def test_detached_radio_ranking_honors_feedback_and_eligibility():
    from yt_playlist.rec import radio_ranking
    tuning = dict(theme=.5, comfort=.5, energy=.5)
    track = dict(plays=0, liked=False)
    facts = dict(prior=.5, recent=[.9, .8], target=.9, tuning=tuning, breadth=.5, genre_bonus=0)
    liked = radio_ranking.candidate_score(track, feedback=[(1, .9)], **facts)
    disliked = radio_ranking.candidate_score(track, feedback=[(-1, .9)], **facts)
    assert liked > disliked
    rows = [dict(key='blocked'), dict(key='allowed')]
    decisions = {key: dict(allowed=key == 'allowed', contrast=0, fits=True, artist_gap=7)
                 for key in ('blocked', 'allowed')}
    assert radio_ranking.choice_tier(rows, decisions, breadth=.5) == rows[1:]


def test_radio_catalog_continues_past_rejected_pages_without_replacing_videos():
    from yt_playlist.controllers.radio_inputs import RadioCatalog
    from yt_playlist.rec.radio_catalog import eligible_page
    rows = [dict(id=i, key=key, video_id=video) for i, key, video in
            [(1, 'blocked', 'blocked'), (2, 'blocked', 'other-video'),
             (3, 'one', 'exact-one'), (4, 'two', 'exact-two')]]
    repo = Mock(spec_set=['fallback_tracks'])
    repo.fallback_tracks.side_effect = lambda size, after: [r for r in rows if r['id'] > after][:size]
    allowed = lambda track: track['key'] != 'blocked'
    selected = RadioCatalog(repo).fallback(allowed, limit=2)
    assert [t['video_id'] for t in selected] == ['exact-one', 'exact-two']
    assert [call.kwargs['after'] for call in repo.fallback_tracks.call_args_list] == [0, 2]
    assert eligible_page(rows, (), (), allowed, 0) == []


def test_tv_preparation_preserves_output_when_source_changes_and_retains_refresh_request():
    from yt_playlist.controllers.tv_preparation import TVPoolPreparation
    state = dict(pool={'at': 1, 'items': ['old']}, request=0, current=True)
    publication, recorded = Mock(), Mock()
    guard = NS(store=object(), is_current=lambda: state['current'])
    def publish(write, *, validate_inputs=False):
        if not state['current']:
            return False
        write()
        return True
    guard.publish = publish
    def prepare(reader, client, now, previous, publish):
        state.update(current=False, request=1)
        return not publish({'at': now, 'items': ['stale']})
    command = TVPoolPreparation(snapshot=lambda: nullcontext(guard), cached=lambda: state['pool'],
        requested=lambda: state['request'], publish=publication, record=recorded, prepare=prepare,
        expiry=lambda *args: None, tuning=lambda *args: 0, max_age=lambda: 10, retry_seconds=lambda: 2)
    assert command.step(object(), 2)
    publication.assert_not_called()
    assert state['pool']['items'] == ['old'] and command.due(2)
    state['current'] = True
    def prepare_current(reader, client, now, previous, publish):
        state['request'] += 1
        publish({'at': now, 'items': ['current']})
        return False
    publication.side_effect = lambda payload, now: state.update(pool=payload)
    command.prepare = prepare_current
    assert command.step(object(), 3), 'A request received during preparation must remain due'
    assert state['pool']['items'] == ['current'] and command.due(3)


def test_radio_admits_intent_before_worker_and_cancellation_prevents_start():
    radio = Mock(spec_set=['launch_request', 'active', 'starter_seed', 'bootstrap', 'start', 'seed_menu_is_stale', 'lock'])
    radio.lock = RLock()
    radio.start.return_value = {'ok': True}
    cancelled = Event()
    from yt_playlist.web.radio_state import LaunchAdmission

    launch = LaunchAdmission('request', cancelled=cancelled)
    radio.launch_request.side_effect = lambda launch_id: nullcontext(launch)
    radio.active = False
    radio.starter_seed.return_value = True
    radio.seed_menu_is_stale.return_value = False
    player = Mock(spec_set=['begin_playback_intent'])
    player.begin_playback_intent.return_value = 17
    settings = Mock(spec_set=['get_setting'])
    settings.get_setting.return_value = 'radio'
    require = Mock()
    command = RadioCommands(radio, player, settings, completed=lambda: False,
        require=require, logger=Mock())
    data = dict(video_id='exact-video', menu_id='menu', launch_id='request')
    with command.admit_start(data) as (intent, token):
        assert intent == 17 and token is launch
        player.begin_playback_intent.assert_called_once()
        radio.start.assert_not_called()
        command.start(data, intent, token)
    require.assert_not_called()
    radio.starter_seed.assert_called_once_with('menu', 'exact-video', automatic=True)
    radio.bootstrap.assert_not_called()
    radio.start.assert_called_once_with('exact-video', None, 'menu',
        recording_key=None, playlist_id=None, intent=17, launch=launch, seed_playback_id=None,
        seed_playlist_id=None)
    cancelled.set()
    radio.start.reset_mock()
    player.begin_playback_intent.reset_mock()
    with command.admit_start(data) as (intent, token):
        assert intent is None
        assert not command.start(data, intent, token)['ok']
    player.begin_playback_intent.assert_not_called()
    radio.start.assert_not_called()


@pytest.mark.parametrize('operation', ['seed', 'start'])
@pytest.mark.parametrize('earned,starter,valid_starter,allowed', [
    (True, False, False, True),
    (False, False, False, False),
    (False, True, True, True),
    (False, True, False, False),
])
def test_radio_admission_uses_retained_access_without_panel_preparation(
        tmp_path, operation, earned, starter, valid_starter, allowed):
    from yt_playlist.core.onboarding_progress import OnboardingProgress
    from yt_playlist.rec import access
    from yt_playlist.web.radio_state import LaunchAdmission

    progress = OnboardingProgress(tmp_path, RLock())
    if earned:
        progress.record(10, unlocked=['radio'])
    store = NS(onboarding_progress=progress)
    radio = Mock(active=False)
    radio.lock = RLock()
    radio.start.return_value = {'ok': True}
    radio.recordings.seed_entry.return_value = {'videoId': 'chosen-song'}
    radio.seed_playlist.return_value = {'playlist_id': 1, 'occurrence_id': 2}
    radio.seed_menu_is_stale.return_value = False
    radio.starter_seed.return_value = valid_starter
    settings = Mock()
    settings.get_setting.return_value = 'radio'
    require = Mock(side_effect=lambda area: access.require(store, area, now=20))
    command = RadioCommands(radio, Mock(), settings, completed=lambda: not starter,
                            require=require, logger=Mock())
    data = {'video_id': 'chosen-song', 'menu_id': 'shown-menu'}
    launch = lambda: (command.seed(data) if operation == 'seed' else
                     command.start(data, 17, LaunchAdmission('request')))
    if allowed:
        launch()
        if operation == 'seed':
            radio.recordings.seed_entry.assert_called_once_with(
                None, video_id='chosen-song', menu_id='shown-menu')
        else:
            radio.start.assert_called_once()
    else:
        with pytest.raises(access.AccessDenied):
            launch()
        radio.start.assert_not_called()
        radio.recordings.seed_entry.assert_not_called()
    if starter and valid_starter:
        require.assert_not_called()
    else:
        require.assert_called_once_with('radio')
    radio.bootstrap.assert_not_called()
    if starter:
        radio.starter_seed.assert_called_once_with('shown-menu', 'chosen-song', automatic=True)
    else:
        radio.starter_seed.assert_not_called()


def test_loaded_audio_model_merge_preserves_other_evidence_without_file_access(monkeypatch):
    from tests.test_audio_vibe_cruise import samples
    from yt_playlist.core.audio_embedding import signature
    from yt_playlist.core.audio_model_files import AudioModelFiles
    from yt_playlist.rec.audio_vibe_runtime import apply_loaded
    def forbidden(*args, **kwargs):
        pytest.fail('Scoring supplied model values must not read files or configuration')
    for operation in ('load', 'info', 'configured'):
        monkeypatch.setattr(AudioModelFiles, operation, forbidden)
    rows = samples()
    model = {'header': {'embedding_signature': signature(rows[0])}, 'sha256': 'a' * 64}
    baseline = dict(ranking=[dict(vibe='cruise', score=.2), dict(vibe='release', score=.7)],
        suitability={'release': .9}, individual_models={'release': {'score': .9}})
    before = deepcopy((rows, model, baseline))
    scorer = Mock(return_value={'score': .8, 'source': 'supplied-coefficients'})
    active = apply_loaded(rows, baseline, selected_mode='active', model=model, scorer=scorer, vibe='cruise')
    assert active['suitability'] == {'cruise': .8, 'release': .9}
    assert active['individual_models']['release'] == {'score': .9}
    shadow = apply_loaded(rows, baseline, selected_mode='shadow', model=model, scorer=scorer, vibe='cruise')
    assert shadow['suitability'] == {'release': .9}
    assert shadow['ranking'] == baseline['ranking']
    assert (rows, model, baseline) == before
