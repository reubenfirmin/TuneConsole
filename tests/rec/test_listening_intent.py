"""Listener-facing counts distinguish decisions, playback and recording hearts."""
import time

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from yt_playlist.composition import playback_feedback
from yt_playlist.rec import choice_evidence as choices, search_choices
from yt_playlist.web.app import create_app


def project_captured_choices(store):
    # Bare controller fixtures have no application worker. Exercise its real
    # journal projector before inspecting persisted report calculations.
    while store.playback_feedback.pending():
        assert playback_feedback.drain(store) > 0


def wait_for_application_projection(store):
    # HTTP fixtures run the normal worker; requests only capture observations.
    deadline = time.monotonic() + 5
    while store.playback_feedback.pending() and time.monotonic() < deadline:
        time.sleep(.01)
    assert store.playback_feedback.pending() == 0


def test_choices_merge_generation_receipts_and_count_deliberate_repeats(store):
    album = choices.issue(store, 'albums', [{'id': 'a'}], 100, context={})
    choices.respond(store, album, 'open', 101, option_id='a')
    project_captured_choices(store)
    assert choices.compile_report(store, 102)['intent']['rows']['albums'] == dict(
        days=0, sessions=0, songs_played=0, finished=0, skipped=0, liked=0)
    choices.respond(store, album, 'save', 103, option_id='a', action_id='save-album')
    choices.respond(store, album, 'choice', 104, option_id='a', action_id='play-one')
    choices.respond(store, album, 'start', 105, option_id='a', action_id='start-one',
                    details={'choice_action_id': 'play-one'})
    choices.respond(store, album, 'choice', 106, option_id='a', action_id='play-again')
    choices.respond(store, album, 'start', 107, option_id='a', action_id='start-again',
                    details={'choice_action_id': 'play-again'})
    mix = choices.issue(store, 'mixes', [{'id': 'comfort', 'intent': 'comfort', 'genres': ['jazz']}],
                        100, context={})
    choices.respond(store, mix, 'choice', 108, option_id='comfort', action_id='create-mix')
    choices.respond(store, mix, 'save', 108, option_id='comfort', action_id='create-receipt',
                    details={'choice_action_id': 'create-mix'})
    choices.respond(store, mix, 'start', 109, option_id='comfort', action_id='play-mix',
                    details={'choice_action_id': 'create-mix'})
    choices.respond(store, mix, 'start', 110, option_id='comfort', action_id='continue-mix',
                    details={'choice_action_id': 'create-mix', 'continuation': True})
    project_captured_choices(store)
    report = choices.compile_report(store, 111)
    assert report['intent']['rows']['albums'] == dict(
        days=1, sessions=3, songs_played=2, finished=0, skipped=0, liked=0)
    assert report['intent']['rows']['mixes'] == dict(
        days=1, sessions=1, songs_played=1, finished=0, skipped=0, liked=0)
    choices.respond(store, album, 'withdraw', 112, details={'action_id': 'play-one'})
    project_captured_choices(store)
    assert choices.compile_report(store, 113)['intent']['rows']['albums'] == dict(
        days=1, sessions=2, songs_played=1, finished=0, skipped=0, liked=0)


def test_hearts_count_recordings_instead_of_contexts_or_generation_saves(store):
    store.tracks.observe_track('first-video', 'First', 'Artist')
    recording = store.tracks.recording_for_source('first-video')
    store.tracks.observe_track('second-video', 'Second', 'Artist')
    radio = choices.issue(store, 'radio', [{'id': 'stream'}], 100, context={})
    choices.respond(store, radio, 'choice', 101, option_id='stream', action_id='listen')
    for index, video in enumerate(('first-video', 'alternate-video', 'second-video')):
        details = {'choice_action_id': 'listen', 'video_id': video}
        if video == 'alternate-video':
            details['recording_id'] = recording
        choices.respond(store, radio, 'save', 102 + index, option_id='stream',
                        action_id=f'rating:{index}', details=details)
    project_captured_choices(store)
    row = choices.compile_report(store, 110)['intent']['rows']['radio']
    assert row == dict(days=1, sessions=1, songs_played=0, finished=0, skipped=0, liked=2)


def test_search_learns_the_selected_recording_once_without_inventing_playback(store):
    store.tracks.observe_track('searched', 'Searched song', 'Artist')
    recording = store.tracks.recording_for_source('searched')
    offer = search_choices.choose(store, recording, 'same-action', 100)
    search_choices.choose(store, recording, 'same-action', 101)
    assert choices.compile_report(store, 102)['intent']['rows']['search'] == dict(
        days=0, sessions=0, songs_played=0, finished=0, skipped=0, liked=0)
    project_captured_choices(store)
    report = choices.compile_report(store, 102)
    assert report['intent']['rows']['search'] == dict(
        days=1, sessions=1, songs_played=0, finished=0, skipped=0, liked=0)
    entry = {'recordingId': recording, 'videoId': 'searched'}
    search_choices.played(store, offer, entry, 103)
    search_choices.played(store, offer, entry, 104)
    search_choices.liked(store, offer, recording + 1000, 105)
    search_choices.liked(store, offer, recording, 106)
    search_choices.liked(store, offer, recording, 107)
    project_captured_choices(store)
    report = choices.compile_report(store, 108)
    assert report['intent']['rows']['search'] == dict(
        days=1, sessions=1, songs_played=1, finished=0, skipped=0, liked=1)
    context, = store.rec_proposals.get_proposals('choice_interests')['contexts']
    assert context['format'] == 'search' and context['option_id'] == str(recording)
    assert context['episodes'] == context['days'] == 1
    assert context['keys'] == [store.tracks.identity_key_for_video('searched')]
    assert not choices.replay(store, 109)['source_ids']
    assert report['intent']['start'] == report['intent']['end']


def test_unattributed_starts_and_automatic_continuation_do_not_become_played_choices(store):
    radio = choices.issue(store, 'radio', [{'id': 'stream'}], 100, context={})
    choices.respond(store, radio, 'start', 101, option_id='stream', action_id='unattributed')
    choices.respond(store, radio, 'choice', 102, option_id='stream', action_id='choice')
    choices.respond(store, radio, 'start', 103, option_id='stream', action_id='continuation',
                    details={'choice_action_id': 'choice', 'continuation': True})
    project_captured_choices(store)
    assert choices.compile_report(store, 104)['intent']['rows']['radio'] == dict(
        days=1, sessions=1, songs_played=0, finished=0, skipped=0, liked=0)


@pytest.mark.parametrize('merge_before_heart', [False, True])
def test_search_heart_context_survives_matching_but_rejects_another_recording(store, merge_before_heart):
    account = store.accounts.upsert_account('Main', None, True)
    for video, title in (('search-original', 'Song'), ('search-copy', 'Song'), ('other-song', 'Other')):
        store.tracks.upsert_track(video, title, 'Artist', duration_s=180, available=True)
    original, copy, other = [store.tracks.recording_for_source(video)
                             for video in ('search-original', 'search-copy', 'other-song')]
    offer = search_choices.choose(store, original, 'first-choice', 100)
    search_choices.choose(store, copy, 'second-choice', 101)

    def merge():
        store.tracks.associate_youtube_item('search-original', copy,
            source='test-confirmed-match', evidence={'same_recording': True}, now=110, same_recording=True)

    if merge_before_heart:
        merge()
    remote = FakeClient()
    app = create_app(store, lambda: {account: remote}, now_fn=lambda: 120, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        response = client.post(f'/track/recording/{other}/rating',
            data={'status': 'LIKE', 'advance': 'false', 'listening_choice': offer})
        assert response.json()['ok']
        assert client.get(f'/track/recording/{other}/rating').json()['status'] == 'LIKE'
        wait_for_application_projection(store)
        assert choices.compile_report(store, 121)['intent']['rows']['search']['liked'] == 0
        response = client.post(f'/track/recording/{original}/rating',
            data={'status': 'LIKE', 'advance': 'false', 'listening_choice': offer})
        assert response.json()['ok']
        if not merge_before_heart:
            merge()
        assert client.get(f'/track/recording/{copy}/rating').json()['status'] == 'LIKE'
        wait_for_application_projection(store)
        assert choices.compile_report(store, 122)['intent']['rows']['search'] == dict(
            days=1, sessions=2, songs_played=0, finished=0, skipped=0, liked=1)
        context, = store.rec_proposals.get_proposals('choice_interests')['contexts']
        assert context['option_id'] == str(copy)
        assert context['keys'] == [store.tracks.identity_key_for_video('search-copy')]
    hearts = [event for event in store.rec_ledger.evidence().records('response')
              if event['id'].startswith('rating:')]
    assert len(hearts) == 1
    assert hearts[0]['option_id'] == str(original)


@pytest.mark.parametrize('format', ['albums', 'mixes', 'radio'])
def test_historical_hearts_use_canonical_recordings_for_each_music_source(store, format):
    for video in ('original', 'copy'):
        store.tracks.upsert_track(video, 'Song', 'Artist', duration_s=180, available=True)
    original, copy = [store.tracks.recording_for_source(video) for video in ('original', 'copy')]
    offer = choices.issue(store, format, [{'id': 'music'}], 100, context={})
    choices.respond(store, offer, 'choice', 101, option_id='music', action_id='chosen')
    # One newer receipt carries an explicit recording; one older receipt only a video.
    for index, details in enumerate(({'recording_id': original}, {'video_id': 'copy'})):
        choices.respond(store, offer, 'save', 102 + index, option_id='music',
            action_id=f'rating:{index}', details={'choice_action_id': 'chosen', **details})
    project_captured_choices(store)
    assert choices.compile_report(store, 104)['intent']['rows'][format]['liked'] == 2
    store.tracks.associate_youtube_item('original', copy, source='test-confirmed-match',
        evidence={'same_recording': True}, now=105, same_recording=True)
    assert choices.compile_report(store, 106)['intent']['rows'][format] == dict(
        days=1, sessions=1, songs_played=0, finished=0, skipped=0, liked=1)


def test_app_owned_mix_and_on_air_attribute_songs_exits_and_likes(file_backed_store):
    import json
    from yt_playlist.composition.choice_composition import playback

    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    tracks = []
    for index in range(1, 5):
        video = f'vid-{index}'
        source = store.tracks.upsert_track(video, f'Song {index}', f'Artist {index}', duration_s=200, available=True)
        recording = store.tracks.recording_for_source(video)
        tracks.append((source, recording, video, store.tracks.identity_key_for_video(video)))

    # 1. App-owned Mix playlist played via its YouTube mirror PL...
    mix_pid = store.playlists.create_device_playlist(
        'App Mix', [(s, r, str(r)) for s, r, _, _ in tracks[:2]], generated=True, account_id=account, now=100)
    mix_scope = store.playlists.get_playlist(mix_pid).playlist_scope_id
    with store.conn.atomic():
        store.conn.execute('UPDATE playlist_scopes SET provider_playlist_id=? WHERE id=?', ('PLmixmirror', mix_scope))
    mix_offer = choices.issue(store, 'mixes', [{'id': 'wheelhouse', 'intent': 'wheelhouse'}], 100, context={})
    store.playlist_recipes.set_recipe(mix_scope, {'opportunity_id': mix_offer, 'option_id': 'wheelhouse'}, now=100)
    choices.respond(store, mix_offer, 'choice', 101, option_id='wheelhouse',
                    action_id=f'generate:playlist:{mix_pid}:choice',
                    details={'playlist_id': mix_pid, 'choice_action_id': f'generate:playlist:{mix_pid}:choice'})
    project_captured_choices(store)

    pb = playback(store)
    assert pb.attributed({'playlist': 'PLmixmirror', 'videoId': 'vid-1'}, 105, account, None)
    pb.record({'playlist': 'PLmixmirror', 'videoId': 'vid-1'}, 105, account_id=account)
    pb.observe(account, 'PLmixmirror', 'vid-1', 'ended', 195, 200, 10, 300)
    pb.save_rating(account, 'PLmixmirror', 'vid-1', 'mix-like', 150, 151)
    pb.record({'playlist': 'PLmixmirror', 'videoId': 'vid-2'}, 305, account_id=account)
    pb.observe(account, 'PLmixmirror', 'vid-2', 'track_exit', 15, 200, 11, 320)
    pb.observe(account, 'PLmixmirror', 'vid-2', 'bye', 15, 200, 12, 325)

    # 2. App-owned On Air session: seed start + continuation + direction switch (not an extra session)
    radio_pid = store.playlists.create_device_playlist(
        'On Air', [(s, r, str(r)) for s, r, _, _ in tracks[1:]], generated=True, account_id=account, now=1000)
    radio_scope = store.playlists.get_playlist(radio_pid).playlist_scope_id
    with store.conn.atomic():
        store.conn.execute('UPDATE playlist_scopes SET provider_playlist_id=? WHERE id=?', ('PLradiomirror', radio_scope))
    seed_offer = choices.issue(store, 'radio', [{'id': 'vid-2', 'intent': 'seed'}], 1000,
                               context={}, episode_id='ep-radio')
    dir_offer = choices.issue(store, 'radio', [{'id': 'branch-1', 'intent': 'direction'}], 1050,
                              context={}, episode_id='ep-radio')
    choices.respond(store, seed_offer, 'choice', 1001, option_id='vid-2', details={'episode_id': 'ep-radio'})
    choices.respond(store, dir_offer, 'choice', 1060, option_id='branch-1',
                    details={'episode_id': 'ep-radio', 'slot': 1})
    checkpoint = {
        'version': 2, 'phase': 'playing',
        'app_owned': True, 'identity': None, 'local_id': radio_pid, 'episode_id': 'ep-radio',
        'tracks': [{'recording_id': r, 'key': k} for _, r, _, k in tracks[1:]],
        'heard': [], 'position': -1, 'furthest': -1, 'transition': 0,
        'choices': {
            tracks[1][3]: {'id': 'seed-choice', 'option_id': 'vid-2', 'menu_id': seed_offer},
            tracks[3][3]: {'id': 'branch-1', 'menu_id': dir_offer},
        },
        'rejected': [], 'stopped': False, 'halted': False, 'exhausted': False,
    }
    store.radio_checkpoints.save(json.dumps(checkpoint), expected=None)
    project_captured_choices(store)

    assert pb.attributed({'playlist': 'PLradiomirror', 'videoId': 'vid-2'}, 1005, account, None)
    pb.record({'playlist': 'PLradiomirror', 'videoId': 'vid-2'}, 1005, account_id=account)
    pb.observe(account, 'PLradiomirror', 'vid-2', 'ended', 198, 200, 20, 1200)
    # Continuation song (not in choices) still attributes song play, exit, and like.
    assert pb.attributed({'playlist': 'PLradiomirror', 'videoId': 'vid-3'}, 1205, account, None)
    pb.record({'playlist': 'PLradiomirror', 'videoId': 'vid-3'}, 1205, account_id=account)
    pb.observe(account, 'PLradiomirror', 'vid-3', 'ended', 190, 200, 21, 1395)
    pb.save_rating(account, 'PLradiomirror', 'vid-3', 'radio-like', 1250, 1251)
    # Direction-chosen song starts a new onset under the direction offer.
    pb.record({'playlist': 'PLradiomirror', 'videoId': 'vid-4'}, 1400, account_id=account)
    pb.observe(account, 'PLradiomirror', 'vid-4', 'track_exit', 10, 200, 22, 1410)
    project_captured_choices(store)

    report = choices.compile_report(store, 2000)
    assert report['intent']['version'] == 3
    assert report['intent']['rows']['mixes'] == dict(
        days=1, sessions=1, songs_played=2, finished=1, skipped=1, liked=1)
    assert report['intent']['rows']['radio'] == dict(
        days=1, sessions=1, songs_played=3, finished=2, skipped=1, liked=1)

    app = create_app(store, lambda: {}, now_fn=lambda: 2000, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        html = client.get('/taste/panels/generated').text
    assert '<th>Music</th><th>Days</th><th>Sessions</th><th>Songs played</th><th>Finished</th><th>Skipped</th><th>Liked</th>' in html
    assert 'Play/save requests' not in html
