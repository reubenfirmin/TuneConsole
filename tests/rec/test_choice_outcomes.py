from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from tests.playback_feedback_support import paused_recording
from yt_playlist.composition import playback_feedback
from tests import player_event_support as player_events
from yt_playlist.composition.choice_composition import playback
from yt_playlist.rec import choice_evidence as choices


def drain(store):
    while playback_feedback.drain(store, limit=128):
        pass


def menu(store, oid='menu', now=100, size=4):
    result = choices.issue(store, 'albums', [{'id': 'record', 'tracks': [
        {'video_id': f'video-{i}'} for i in range(size)]}], now, context={}, opportunity_id=oid)
    drain(store)
    return result


def test_player_ingest_attributes_only_confirmed_exact_account_queue_and_track(store):
    iid = store.accounts.upsert_account('main', None, True)
    oid = menu(store)
    playback(store).bind(iid, 'OLAK-record', 'video-0', oid, 'record', 101)
    assert not playback(store).observe(iid + 1, 'OLAK-record', 'video-0', 'track_exit', 180, 200, 1, 102)
    assert not playback(store).observe(iid, 'other', 'video-0', 'track_exit', 180, 200, 2, 102)
    assert not playback(store).observe(iid, 'OLAK-record', 'other', 'track_exit', 180, 200, 3, 102)
    assert player_events.handle_player_event(SimpleNamespace(store=store), {
        'kind': 'track_exit', 'playlist': 'OLAK-record', 'videoId': 'video-0',
        'position': 180, 'duration': 200}, 103)
    drain(store)
    event = store.rec_ledger.evidence().records('response')[0]
    assert event['details']['kind'] == 'track_exit'
    assert not playback(store, synchronous=True).observe(iid, 'OLAK-record', 'video-0', 'track_exit', 180, 200,
                                       event['details']['player_event_id'], 104)
    assert not playback(store).observe(iid, 'OLAK-record', 'video-0', 'track_exit', 180, 200, 4, 22000)


@pytest.mark.parametrize('size', [6, 24])
def test_episode_counts_and_track_coverage_are_normalized_and_missing_endings_stay_unknown(store, size):
    oid = menu(store, size=size)
    choices.respond(store, oid, 'choice', 101, option_id='record')
    choices.respond(store, oid, 'start', 102, option_id='record', details={'video_id': 'video-0'})
    for index in range(size // 2):
        choices.respond(store, oid, 'experience', 103 + index, option_id='record',
            action_id=f'track-{index}', details={'video_id': f'video-{index}'})
    drain(store)
    row = choices.compile_report(store, 200)['formats']['albums']
    assert row['mean_track_coverage'] == .5
    assert row['observed_exit_episodes'] == row['completion_episodes'] == 0
    assert row['unknown_ending_episodes'] == 1
    for index in range(size // 2):
        choices.respond(store, oid, 'experience', 210 + index, option_id='record',
            action_id=f'exit-{index}', details={'video_id': f'video-{index}', 'kind': 'track_exit',
                                               'position': 190, 'duration': 200})
    drain(store)
    row = choices.compile_report(store, 300)['formats']['albums']
    assert row['observed_exit_episodes'] == row['completion_episodes'] == 1
    assert row['unknown_ending_episodes'] == 0


def test_fresh_choice_on_another_day_is_a_return_but_continuation_and_tab_close_are_not(store):
    first = menu(store)
    choices.respond(store, first, 'choice', 101, option_id='record')
    choices.respond(store, first, 'start', 102, option_id='record')
    choices.respond(store, first, 'start', 86500, option_id='record', action_id='autoplay-next-day')
    drain(store)
    assert choices.compile_report(store, 86501)['formats']['albums']['returns'] == 0
    second = menu(store, oid='revisit', now=86600)
    choices.respond(store, second, 'choice', 86601, option_id='record')
    choices.respond(store, second, 'start', 86602, option_id='record')
    choices.respond(store, second, 'experience', 86603, option_id='record', details={
        'video_id': 'video-0', 'kind': 'bye', 'position': 20, 'duration': 200})
    drain(store)
    row = choices.compile_report(store, 86700)['formats']['albums']
    assert row['returns'] == 1
    assert row['early_exit_episodes'] == 0
    choices.respond(store, second, 'withdraw', 86701, details={'action_id': 'revisit:choice:record'})
    drain(store)
    assert choices.compile_report(store, 86702)['formats']['albums']['returns'] == 0


def test_automatic_continuation_extends_experience_without_a_new_choice_or_start(store):
    iid = store.accounts.upsert_account('main', None, True)
    oid = choices.issue(store, 'radio', [{'id': 'direction', 'tracks': []}], 100,
                        context={}, opportunity_id='direction-menu', episode_id='session')
    choices.respond(store, oid, 'choice', 101, option_id='direction')
    choices.respond(store, oid, 'start', 102, option_id='direction')
    playback(store).bind(iid, 'radio-queue', 'one', oid, 'direction', 102)
    playback(store).continue_playback(iid, 'radio-queue', 'two', 200)
    assert playback(store).observe(iid, 'radio-queue', 'two', 'track_exit', 180, 200, 5, 400)
    drain(store)
    row = choices.compile_report(store, 401)['formats']['radio']
    assert row['choices'] == row['starts'] == row['independent_episodes'] == 1
    assert row['completion_episodes'] == 1 and row['returns'] == 0


@pytest.fixture
def app_playback_choice(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', 'other', False)
    source = store.tracks.upsert_track('video-0', 'Song', 'Artist', None, 200)
    recording = store.tracks.track_detail('video-0')['recording_id']
    playlist = store.playlists.create_device_playlist('Chosen mix', [(source, recording, str(recording))],
        generated=True, account_id=account, now=100)
    scope = store.playlists.get_playlist(playlist).playlist_scope_id
    unrelated = store.playlists.create_device_playlist('Another mix', [(source, recording, str(recording))],
        generated=True, account_id=account, now=100)
    other_scope = store.playlists.get_playlist(unrelated).playlist_scope_id
    with store.conn.atomic():
        store.conn.execute('UPDATE playlist_scopes SET provider_playlist_id=? WHERE id=?', ('PLplaying', scope))
    return SimpleNamespace(store=store, account=account, other=other, scope=scope, other_scope=other_scope,
        opportunity=menu(store))


@pytest.mark.parametrize('kind,position', [('track_exit', 5), ('ended', 200), ('bye', 30)])
@pytest.mark.parametrize('defer', [False, True])
def test_app_playlist_outcome_keeps_the_observed_account_and_context(app_playback_choice, kind, position, defer, caplog):
    case = app_playback_choice
    store = case.store
    # The onset can arrive with the native mirror ID; exits carry the app's
    # playlist context. Both identify the same chosen playlist and account.
    choices.respond(store, case.opportunity, 'experience', 101, option_id='record', action_id='onset',
        details={'account_id': case.account, 'playlist': 'PLplaying', 'video_id': 'video-0'}, synchronous=True)
    frame = {'kind': kind, 'videoId': 'video-0', 'playlist': 'PLplaying', 'playlistContext': case.scope,
        'position': position, 'duration': 200}
    with paused_recording(store) if defer else nullcontext():
        assert player_events.handle_player_event(SimpleNamespace(store=store), frame, 103)
    if defer:
        assert playback_feedback.drain(store) == 1
        assert not store.playback_feedback.pending()
    else:
        drain(store)
    event, = store.player_events.player_events_since(103, kind)
    assert (event['account_id'], event['playlist_ytm_id']) == (case.account, 'PLplaying')
    outcome, = [row for row in store.rec_ledger.evidence().records('response')
        if row['kind'] == 'experience' and row['details'].get('kind')]
    assert (outcome['opportunity_id'], outcome['option_id']) == (case.opportunity, 'record')
    assert outcome['details'] == {'player_event_id': store.player_events.latest_id(), 'video_id': 'video-0',
        'playlist': 'PLplaying', 'account_id': case.account, 'kind': kind, 'position': position,
        'duration': 200, 'start_at': 101}
    assert 'Listening outcome attribution failed' not in caplog.text


@pytest.mark.parametrize('reference', ['app', 'mirror'])
def test_app_binding_handoff_preserves_account_playlist_and_video_boundaries(app_playback_choice, reference):
    from yt_playlist.repos import playback_bindings, playlist_scopes, worker_settings

    case = app_playback_choice
    store = case.store
    playlist = case.scope if reference == 'app' else 'PLplaying'
    store.rec_ledger.bind_choice_playback(case.account, playlist, 'video-0', case.opportunity, 'record',
        101, 3600, response_id='onset')
    assert worker_settings.read(store.conn, playback_bindings.KEY) is not None
    for account, context, video in [(case.other, case.scope, 'video-0'),
            (case.account, case.other_scope, 'video-0'), (case.account, case.scope, 'another-video')]:
        assert store.rec_ledger.choice_playback(account, context, video, 102, 3600) is None
    assert store.rec_ledger.choice_playback(case.account, case.scope, 'video-0', 102, 3600)['opportunity_id'] == case.opportunity
    for now in (100, 3702):
        assert store.rec_ledger.choice_playback(case.account, case.scope, 'video-0', now, 3600) is None
    choices.respond(store, case.opportunity, 'experience', 101, option_id='record', action_id='onset',
        details={'account_id': case.account, 'playlist': case.scope, 'video_id': 'video-0'}, synchronous=True)
    assert worker_settings.read(store.conn, playback_bindings.KEY) is None
    binding = store.rec_ledger.choice_playback(case.account, playlist, 'video-0', 102, 3600)
    assert (binding['opportunity_id'], binding['option_id']) == (case.opportunity, 'record')
    for account, context, video in [(case.other, case.scope, 'video-0'),
            (case.account, case.other_scope, 'video-0'), (case.account, case.scope, 'another-video')]:
        assert store.rec_ledger.choice_playback(account, context, video, 102, 3600) is None
    for now in (100, 3702):
        assert store.rec_ledger.choice_playback(case.account, case.scope, 'video-0', now, 3600) is None
    # Attribution accepts an account observation of an app playlist. The
    # general playlist resolver still rejects account-qualified app references.
    with pytest.raises(ValueError, match='Unknown app playlist reference'):
        playlist_scopes.resolve(store.conn, case.scope, case.account)
    with pytest.raises(ValueError, match='Unknown app playlist reference'):
        store.rec_ledger.choice_playback(case.account, '@playlist:missing', 'video-0', 102, 3600)


@pytest.mark.parametrize('defer', [False, True])
@pytest.mark.parametrize('boundary', ['account', 'playlist', 'video', 'expired'])
def test_app_event_does_not_borrow_another_listening_choice(app_playback_choice, boundary, defer, caplog):
    from yt_playlist.composition.choice_composition import playback

    case = app_playback_choice
    store = case.store
    choices.respond(store, case.opportunity, 'experience', 101, option_id='record', action_id='onset',
        details={'account_id': case.account, 'playlist': case.scope, 'video_id': 'video-0'}, synchronous=True)
    frame = {'kind': 'track_exit', 'videoId': 'video-0', 'playlist': 'PLplaying',
        'playlistContext': case.scope, 'position': 5, 'duration': 200}
    now = 103
    if boundary == 'account':
        frame.update(brandId='other', brandKnown=True)
    elif boundary == 'playlist':
        frame['playlistContext'] = case.other_scope
    elif boundary == 'video':
        store.tracks.upsert_track('other-video', 'Another song', 'Artist', None, 200)
        frame['videoId'] = 'other-video'
    else:
        now = 102 + playback(store).horizon()
    with paused_recording(store) if defer else nullcontext():
        assert player_events.handle_player_event(SimpleNamespace(store=store), frame, now)
    if defer:
        assert playback_feedback.drain(store) == 1
    else:
        drain(store)
    event, = store.player_events.player_events_since(now, 'track_exit')
    expected_playlist = (case.other_scope if boundary == 'playlist'
                         else None if boundary == 'video' else 'PLplaying')
    assert (event['account_id'], event['playlist_ytm_id'], event['video_id']) == (
        case.other if boundary == 'account' else case.account, expected_playlist, frame['videoId'])
    assert not [row for row in store.rec_ledger.evidence().records('response')
        if row['kind'] == 'experience' and row['details'].get('kind')]
    assert 'Listening outcome attribution failed' not in caplog.text
