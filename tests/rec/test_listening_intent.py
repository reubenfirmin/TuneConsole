"""Listener-facing counts distinguish decisions, playback and recording hearts."""
import time

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from yt_playlist.core import playback_feedback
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
    assert choices.compile_report(store, 102)['intent']['rows']['albums'] == dict(chosen=0, played=0, liked=0)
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
    assert report['intent']['rows']['albums'] == dict(chosen=3, played=2, liked=0)
    assert report['intent']['rows']['mixes'] == dict(chosen=1, played=1, liked=0)
    choices.respond(store, album, 'withdraw', 112, details={'action_id': 'play-one'})
    project_captured_choices(store)
    assert choices.compile_report(store, 113)['intent']['rows']['albums'] == dict(chosen=2, played=1, liked=0)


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
    assert row == dict(chosen=1, played=0, liked=2)


def test_search_is_persisted_without_inventing_playback_or_contextual_learning(store):
    store.tracks.observe_track('searched', 'Searched song', 'Artist')
    recording = store.tracks.recording_for_source('searched')
    offer = search_choices.choose(store, recording, 'same-action', 100)
    search_choices.choose(store, recording, 'same-action', 101)
    assert choices.compile_report(store, 102)['intent']['rows']['search'] == dict(chosen=0, played=0, liked=0)
    project_captured_choices(store)
    report = choices.compile_report(store, 102)
    assert report['intent']['rows']['search'] == dict(chosen=1, played=0, liked=0)
    entry = {'recordingId': recording, 'videoId': 'searched'}
    search_choices.played(store, offer, entry, 103)
    search_choices.played(store, offer, entry, 104)
    search_choices.liked(store, offer, recording + 1000, 105)
    search_choices.liked(store, offer, recording, 106)
    search_choices.liked(store, offer, recording, 107)
    project_captured_choices(store)
    report = choices.compile_report(store, 108)
    assert report['intent']['rows']['search'] == dict(chosen=1, played=1, liked=1)
    assert not store.rec_proposals.get_proposals('choice_interests')['contexts']
    assert not choices.replay(store, 109)['source_ids']
    assert report['intent']['start'] == report['intent']['end']


def test_unattributed_starts_and_automatic_continuation_do_not_become_played_choices(store):
    radio = choices.issue(store, 'radio', [{'id': 'stream'}], 100, context={})
    choices.respond(store, radio, 'start', 101, option_id='stream', action_id='unattributed')
    choices.respond(store, radio, 'choice', 102, option_id='stream', action_id='choice')
    choices.respond(store, radio, 'start', 103, option_id='stream', action_id='continuation',
                    details={'choice_action_id': 'choice', 'continuation': True})
    project_captured_choices(store)
    assert choices.compile_report(store, 104)['intent']['rows']['radio'] == dict(chosen=1, played=0, liked=0)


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
        assert choices.compile_report(store, 122)['intent']['rows']['search'] == dict(chosen=2, played=0, liked=1)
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
    assert choices.compile_report(store, 106)['intent']['rows'][format] == dict(chosen=1, played=0, liked=1)
